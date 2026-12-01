"""tools 层一致性 / 命令分发防御性测试（依赖真实 AstrBot 框架）。

覆盖三块边界：
1. ToolScanner / ChatToolManager 的同名工具优先级与框架 ToolSet.add_tool
   （优先 active，其次后注册者）一致；
2. describe_tool_set 快照与实际下发 schema 同源（描述不漂移）；
   can_execute / filter_tool_set 拦截 DB 禁用与真实不可用的工具；
3. CommandDispatcher 激活条件与框架 WakingCheckStage 对齐，
   无法核实的过滤器一律 fail closed，事件状态执行后恢复。

框架不可用时整文件 skip（不注入全局桩模块，避免污染其他测试）。
全局注册表与 star_map 通过 monkeypatch 替换被测模块内的引用实现隔离。
"""

import functools

import pytest

pytest.importorskip("astrbot.api.event")
pytest.importorskip("astrbot.core.agent.tool")
pytest.importorskip("astrbot.core.i18n")
pytest.importorskip("astrbot.core.message.message_event_result")
pytest.importorskip("astrbot.core.star.filter.command")
pytest.importorskip("astrbot.core.star.filter.permission")
pytest.importorskip("astrbot.core.star.star_handler")
pytest.importorskip("astrbot.core.platform.message_type")

import astrbot_plugin_chat_engine.tools.command_dispatcher as dispatcher_module
import astrbot_plugin_chat_engine.tools.scanner as scanner_module
from astrbot_plugin_chat_engine.tools.command_dispatcher import CommandDispatcher
from astrbot_plugin_chat_engine.tools.manager import ChatToolManager
from astrbot_plugin_chat_engine.tools.scanner import ToolScanner

from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.platform.message_type import MessageType
from astrbot.core.star.filter.command import CommandFilter, GreedyStr
from astrbot.core.star.filter.event_message_type import (
    EventMessageType,
    EventMessageTypeFilter,
)
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
from astrbot.core.star.filter.platform_adapter_type import (
    PlatformAdapterType,
    PlatformAdapterTypeFilter,
)
from astrbot.core.star.filter.regex import RegexFilter
from astrbot.core.star.star_handler import (
    EventType,
    StarHandlerMetadata,
    StarHandlerRegistry,
)

# ---------------------------------------------------------------------------
# 测试基建
# ---------------------------------------------------------------------------


@pytest.fixture
def clean_registry(monkeypatch):
    """隔离注册表与 star_map：替换被测模块内的名字绑定，monkeypatch 自动恢复。"""
    registry = StarHandlerRegistry()
    smap = {}
    monkeypatch.setattr(dispatcher_module, "star_handlers_registry", registry)
    monkeypatch.setattr(dispatcher_module, "star_map", smap)
    monkeypatch.setattr(scanner_module, "star_map", smap)
    return registry, smap


class _PluginMeta:
    def __init__(self, name, activated=True, reserved=False):
        self.name = name
        self.display_name = name
        self.activated = activated
        self.reserved = reserved


class _StarInstance:
    """占位插件实例（框架加载时以 functools.partial 绑定实例，此处对齐）。"""


class FakeEvent:
    """分发器所需的 event 鸭子类型（对齐框架 AstrMessageEvent 的相关方法）。"""

    def __init__(
        self,
        group=False,
        admin=False,
        platform="aiocqhttp",
        message_type=None,
        plugins_name=None,
    ):
        self._extras = {}
        self._result = None
        self._force_stopped = False
        self.call_llm = False
        self.plugins_name = plugins_name
        self._platform = platform
        self._group = group
        self._admin = admin
        self._message_type = (
            message_type
            if message_type is not None
            else (MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE)
        )

    def get_group_id(self):
        return "g1" if self._group else None

    def is_admin(self):
        return self._admin

    def get_extra(self, key=None, default=None):
        if key is None:
            return self._extras
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def set_result(self, result):
        if isinstance(result, str):
            result = MessageEventResult().message(result)
        self._result = result

    def stop_event(self):
        self._force_stopped = True

    def get_platform_name(self):
        return self._platform

    def get_message_type(self):
        return self._message_type

    def get_message_str(self):
        return ""


def register_handler(
    registry,
    smap,
    *,
    module,
    func,
    name="handler",
    desc="",
    filters=None,
    enabled=True,
    priority=0,
    plugin=None,
    event_type=None,
):
    """向隔离注册表写入一个 handler（并挂上插件元数据，暂不绑定实例）。"""
    if plugin is None:
        plugin = _PluginMeta(module.split(".")[0])
    meta = StarHandlerMetadata(
        event_type=event_type or EventType.AdapterMessageEvent,
        handler_full_name=f"{module}_{name}",
        handler_name=name,
        handler_module_path=module,
        handler=func,
        event_filters=list(filters or []),
        desc=desc,
        enabled=enabled,
    )
    meta.extras_configs["priority"] = priority
    registry.append(meta)
    smap[module] = plugin
    return meta


def attach_command(meta, name, alias=None):
    """给 handler 附加 CommandFilter（在绑定期检查裸函数签名，含 self/event）。"""
    cmd_filter = CommandFilter(name, alias=alias, handler_md=meta)
    meta.event_filters.append(cmd_filter)
    return cmd_filter


def bind_handler(meta):
    """绑定实例到 handler（对齐框架 star_manager 加载后的 functools.partial）。"""
    meta.handler = functools.partial(meta.handler, _StarInstance())


def register_command(
    registry,
    smap,
    *,
    module,
    func,
    cmd,
    alias=None,
    permission=None,
    plugin=None,
    priority=0,
    enabled=True,
    desc="",
    event_type=None,
):
    """注册一个可分发命令：写入 handler → 附加 CommandFilter → 绑定实例。"""
    meta = register_handler(
        registry,
        smap,
        module=module,
        func=func,
        desc=desc,
        enabled=enabled,
        priority=priority,
        plugin=plugin,
        event_type=event_type,
    )
    cmd_filter = attach_command(meta, cmd, alias=alias)
    if permission is not None:
        meta.event_filters.append(PermissionTypeFilter(permission))
    bind_handler(meta)
    return meta, cmd_filter


class FakeToolRepo:
    def __init__(self, disabled=()):
        self.disabled = set(disabled)

    async def get_disabled_tools(self):
        return set(self.disabled)

    async def sync_tools(self, infos):
        pass

    async def set_tool_enabled(self, name, enabled):
        if enabled:
            self.disabled.discard(name)
        else:
            self.disabled.add(name)


def make_tool(
    name, description="", active=True, module="ce_tests.mod", parameters=None
):
    return FunctionTool(
        name=name,
        description=description,
        parameters=parameters or {"type": "object", "properties": {}},
        handler_module_path=module,
        active=active,
    )


def make_manager(func_list, disabled=()):
    scanner = ToolScanner(_FakeManager(func_list))
    return ChatToolManager(scanner, FakeToolRepo(disabled))


class _FakeManager:
    def __init__(self, func_list):
        self.func_list = list(func_list)


# ---------------------------------------------------------------------------
# 工具层：同名优先级 / eligible / 快照统一 / 执行守卫
# ---------------------------------------------------------------------------


def test_duplicate_tool_name_last_active_wins(clean_registry):
    old = make_tool("weather", "old", active=False)
    new = make_tool("weather", "new", active=True)
    scanner = ToolScanner(_FakeManager([old, new]))

    tool_set = scanner.build_active_tool_set({"weather"})

    # 框架语义：优先 active；同为 active 时后注册者胜出
    assert tool_set.names() == ["weather"]
    assert tool_set.tools[0] is new


def test_duplicate_tool_name_active_older_beats_inactive_newer(clean_registry):
    old = make_tool("weather", "old", active=True)
    new = make_tool("weather", "new", active=False)
    scanner = ToolScanner(_FakeManager([old, new]))

    tool_set = scanner.build_active_tool_set({"weather"})

    assert tool_set.tools[0] is old


def test_scan_all_tools_dedup_matches_framework_precedence(clean_registry):
    old = make_tool("weather", "old", active=True)
    new = make_tool("weather", "new", active=False)
    other = make_tool("clock", "clock", active=True)
    scanner = ToolScanner(_FakeManager([old, new, other]))

    infos = scanner.scan_all_tools()

    assert [info["name"] for info in infos] == ["weather", "clock"]
    assert {info["name"]: info for info in infos}["weather"]["description"] == "old"


def test_build_active_tool_set_eligible_predicate(clean_registry):
    tool_a = make_tool("ce_tool_a", "a")
    tool_b = make_tool("ce_tool_b", "b")
    scanner = ToolScanner(_FakeManager([tool_a, tool_b]))

    def eligible(tool):
        return tool.name != "ce_tool_b"

    tool_set = scanner.build_active_tool_set(
        {"ce_tool_a", "ce_tool_b"}, eligible=eligible
    )

    assert tool_set.names() == ["ce_tool_a"]


async def test_manager_eligible_passthrough_keeps_text_and_schema_unified(
    clean_registry,
):
    tool_a = make_tool("ce_tool_a", "a")
    tool_b = make_tool("ce_tool_b", "b")
    manager = make_manager([tool_a, tool_b])

    def eligible(tool):
        return tool.name != "ce_tool_b"

    tool_set = await manager.build_active_tool_set(eligible=eligible)
    text = await manager.build_tool_description_text(eligible=eligible)

    assert tool_set.names() == ["ce_tool_a"]
    assert "ce_tool_a" in text
    assert "ce_tool_b" not in text


async def test_describe_tool_set_snapshot_unified_and_isolated(clean_registry):
    params = {
        "type": "object",
        "properties": {"city": {"type": "string", "description": "城市"}},
    }
    tool = make_tool("weather", "查询天气", parameters=params)
    manager = make_manager([tool])

    tool_set = await manager.build_active_tool_set()
    snapshot = manager.describe_tool_set(tool_set)

    # describe_tool_set 返回 list，每项与实际下发 schema 同源
    assert isinstance(snapshot, list)
    assert len(snapshot) == 1
    info = snapshot[0]
    assert info["name"] == "weather"
    assert info["description"] == "查询天气"
    assert info["parameters"] == tool.parameters
    assert info["source"] == "plugin"
    assert info["available"] is True
    assert info["handler_module_path"] == "ce_tests.mod"

    # 快照为深拷贝：修改快照不影响真实工具 schema
    info["parameters"]["properties"]["city"]["type"] = "mutated"
    assert tool.parameters["properties"]["city"]["type"] == "string"


async def test_describe_tool_set_reports_mcp_source_and_layers(clean_registry):
    mcp_tool = make_tool("mcp_search", "搜索")
    mcp_tool.mcp_server_name = "srv"
    mcp_tool.handler_module_path = None
    manager = make_manager([mcp_tool])

    snapshot = manager.describe_tool_set(await manager.build_active_tool_set())

    assert snapshot[0]["source"] == "mcp"
    assert snapshot[0]["plugin_activated"] is None
    assert snapshot[0]["active"] is True


async def test_plugin_deactivated_tool_unavailable(clean_registry):
    registry, smap = clean_registry
    tool = make_tool("weather", "查询天气")
    smap["ce_tests.mod"] = _PluginMeta("ce_tests", activated=False)

    assert ToolScanner.is_tool_available(tool) is False
    manager = make_manager([tool])
    assert "weather" not in await manager.get_enabled_names()
    assert (await manager.build_active_tool_set()).names() == []
    infos = manager.scanner.scan_all_tools()
    assert infos[0]["available"] is False
    assert manager.describe_tool_set(await manager.build_active_tool_set()) == []


async def test_can_execute_guard_blocks_db_disabled_and_unavailable(clean_registry):
    ok_tool = make_tool("good_tool", "ok")
    off_tool = make_tool("off_tool", "off", active=False)
    manager = make_manager([ok_tool, off_tool])
    await manager.disable_tool("blocked_name")

    # hook 注入的同名临时工具也必须被拒（本地禁用按名称生效）
    shadow = make_tool("blocked_name", "hook 重新注入")
    assert await manager.can_execute(shadow) is False
    assert await manager.can_execute(off_tool) is False  # active=False
    assert await manager.can_execute(ok_tool) is True
    assert await manager.can_execute(None) is False


async def test_filter_tool_set_preserves_ephemeral_rejects_disabled(clean_registry):
    listed_ok = make_tool("listed_ok", "ok")
    listed_off = make_tool("listed_off", "off", active=False)
    manager = make_manager([listed_ok, listed_off])
    await manager.disable_tool("blocked_name")

    ephemeral = make_tool("ephemeral_hook", "hook 注入的临时工具")
    shadow = make_tool("blocked_name", "hook 重新注入同名工具")

    tool_set = ToolSet()
    for tool in (listed_ok, listed_off, ephemeral, shadow):
        tool_set.add_tool(tool)

    filtered = await manager.filter_tool_set(tool_set)

    # hook 临时工具保留；DB 禁用名与真实不可用者剔除
    assert filtered.names() == ["listed_ok", "ephemeral_hook"]


async def test_filter_tool_set_eligible_predicate(clean_registry):
    listed_ok = make_tool("listed_ok", "ok")
    feature_off = make_tool("feature_off", "运行期关闭的内置工具")
    manager = make_manager([listed_ok, feature_off])

    ephemeral = make_tool("ephemeral_hook", "hook 注入的临时工具")

    def eligible(tool):
        # 运行期开关：模拟按配置隐藏 Chat Engine 自带工具
        return tool.name != "feature_off"

    tool_set = ToolSet()
    for tool in (listed_ok, feature_off, ephemeral):
        tool_set.add_tool(tool)

    filtered = await manager.filter_tool_set(tool_set, eligible=eligible)

    assert filtered.names() == ["listed_ok", "ephemeral_hook"]


async def test_filter_tool_set_empty_and_none_inputs(clean_registry):
    manager = make_manager([])
    assert (await manager.filter_tool_set(None)).names() == []
    assert (await manager.filter_tool_set(ToolSet())).names() == []


# ---------------------------------------------------------------------------
# 命令分发器：激活条件 / fail closed / 事件恢复
# ---------------------------------------------------------------------------


def make_asyncgen_handler(yields=None):
    calls = []

    async def fn(_self, event):
        calls.append(event)
        for item in yields or []:
            yield item

    fn.calls = calls
    return fn


def make_coro_handler(return_value=None):
    calls = []

    async def fn(_self, event):
        calls.append(event)
        return return_value

    fn.calls = calls
    return fn


def make_typed_handler():
    calls = []

    async def fn(_self, event, num: int, greeting: str = "hi"):
        calls.append({"num": num, "greeting": greeting})
        yield MessageEventResult().message(f"num={num}")

    fn.calls = calls
    return fn


def make_greedy_handler():
    calls = []

    async def fn(_self, event, text: GreedyStr):
        calls.append(text)
        yield MessageEventResult().message(text)

    fn.calls = calls
    return fn


class _MysteryFilter:
    """未知过滤器：分发器无法核实其条件，必须 fail closed。"""

    def filter(self, event, cfg):
        return True


class _CustomGate:
    def __init__(self, ok=True, needs_cfg=False):
        self.ok = ok
        self.needs_cfg = needs_cfg
        self.calls = 0
        self.last_cfg = "unset"

    def filter(self, event, cfg):
        self.calls += 1
        self.last_cfg = cfg
        if self.needs_cfg and cfg is None:
            raise RuntimeError("cfg required")
        return self.ok


async def test_dispatch_executes_and_captures_chains(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler(
        yields=[
            MessageEventResult().message("第一段"),
            MessageEventResult().message("第二段"),
        ]
    )
    meta, _ = register_command(
        registry, smap, module="some_plugin.main", func=handler, cmd="help", alias="h"
    )

    dispatcher = CommandDispatcher()
    result = await dispatcher.dispatch(
        FakeEvent(),
        "/help",
        capture_result=True,
    )

    assert result["success"] is True
    assert result["result"] == "第二段"
    assert len(result["result_chains"]) == 2
    assert len(handler.calls) == 1
    assert meta.enabled is True


async def test_dispatch_typed_args_converted_and_defaults(clean_registry):
    registry, smap = clean_registry
    handler = make_typed_handler()
    register_command(
        registry, smap, module="some_plugin.main", func=handler, cmd="count"
    )

    dispatcher = CommandDispatcher()
    result = await dispatcher.dispatch(FakeEvent(), "count 42")

    assert result["success"] is True
    assert handler.calls == [{"num": 42, "greeting": "hi"}]

    result = await dispatcher.dispatch(FakeEvent(), "count 7 hello")
    assert handler.calls[-1] == {"num": 7, "greeting": "hello"}


async def test_dispatch_missing_required_param_fails_closed(clean_registry):
    registry, smap = clean_registry
    handler = make_typed_handler()
    register_command(
        registry, smap, module="some_plugin.main", func=handler, cmd="count"
    )

    dispatcher = CommandDispatcher()
    result = await dispatcher.dispatch(FakeEvent(), "count")

    # 与框架一致：缺少必填参数抛 ValueError，而不是静默空参调用
    assert result["success"] is False
    assert "参数解析失败" in result["result"]
    assert handler.calls == []


async def test_dispatch_greedy_str_joins_rest(clean_registry):
    registry, smap = clean_registry
    handler = make_greedy_handler()
    register_command(registry, smap, module="some_plugin.main", func=handler, cmd="say")

    dispatcher = CommandDispatcher()
    result = await dispatcher.dispatch(FakeEvent(), "say hello   world")

    assert result["success"] is True
    assert handler.calls == ["hello world"]


async def test_unknown_filter_fails_closed(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler(yields=[MessageEventResult().message("x")])
    meta, _ = register_command(
        registry, smap, module="some_plugin.main", func=handler, cmd="help"
    )
    meta.event_filters.append(_MysteryFilter())

    dispatcher = CommandDispatcher()
    result = await dispatcher.dispatch(FakeEvent(), "help")

    assert result["success"] is False
    assert "无法核实" in result["result"]
    assert handler.calls == []


async def test_regex_filter_fails_closed(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler()
    meta, _ = register_command(
        registry, smap, module="some_plugin.main", func=handler, cmd="help"
    )
    meta.event_filters.append(RegexFilter(r"target"))

    dispatcher = CommandDispatcher()
    result = await dispatcher.dispatch(FakeEvent(), "help")

    assert result["success"] is False
    assert "正则" in result["result"]
    assert handler.calls == []


async def test_event_message_type_filter_enforced(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler(yields=[MessageEventResult().message("x")])
    meta, _ = register_command(
        registry, smap, module="some_plugin.main", func=handler, cmd="help"
    )
    meta.event_filters.append(EventMessageTypeFilter(EventMessageType.GROUP_MESSAGE))

    dispatcher = CommandDispatcher()
    # 私聊触发群聊限定命令 → 拒绝
    private = FakeEvent(group=False)
    assert (await dispatcher.dispatch(private, "help"))["success"] is False
    assert handler.calls == []
    # 群聊触发 → 放行
    group = FakeEvent(group=True)
    assert (await dispatcher.dispatch(group, "help"))["success"] is True
    assert len(handler.calls) == 1


async def test_platform_adapter_filter_enforced(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler(yields=[MessageEventResult().message("x")])
    meta, _ = register_command(
        registry, smap, module="some_plugin.main", func=handler, cmd="help"
    )
    meta.event_filters.append(PlatformAdapterTypeFilter(PlatformAdapterType.AIOCQHTTP))

    dispatcher = CommandDispatcher()
    other = FakeEvent(platform="telegram")
    assert (await dispatcher.dispatch(other, "help"))["success"] is False
    assert handler.calls == []
    ok = FakeEvent(platform="aiocqhttp")
    assert (await dispatcher.dispatch(ok, "help"))["success"] is True


async def test_permission_admin_enforced(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler(yields=[MessageEventResult().message("x")])
    register_command(
        registry,
        smap,
        module="some_plugin.main",
        func=handler,
        cmd="ban",
        permission=PermissionType.ADMIN,
    )

    dispatcher = CommandDispatcher()
    denied = FakeEvent(admin=False)
    result = await dispatcher.dispatch(denied, "ban")
    assert result["success"] is False
    assert "权限不足" in result["result"]
    assert handler.calls == []

    allowed = FakeEvent(admin=True)
    assert (await dispatcher.dispatch(allowed, "ban"))["success"] is True
    assert len(handler.calls) == 1


async def test_group_admin_outside_group_allowed_like_framework(clean_registry):
    # 框架语义：GROUP_ADMIN / SHARED_GROUP_ADMIN 在群外不限制
    registry, smap = clean_registry
    handler = make_asyncgen_handler(yields=[MessageEventResult().message("x")])
    register_command(
        registry,
        smap,
        module="some_plugin.main",
        func=handler,
        cmd="mute",
        permission=PermissionType.GROUP_ADMIN,
    )

    dispatcher = CommandDispatcher()
    private_non_admin = FakeEvent(group=False, admin=False)
    assert (await dispatcher.dispatch(private_non_admin, "mute"))["success"] is True


async def test_shared_group_admin_allows_session_isolated(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler(yields=[MessageEventResult().message("x")])
    register_command(
        registry,
        smap,
        module="some_plugin.main",
        func=handler,
        cmd="kick",
        permission=PermissionType.SHARED_GROUP_ADMIN,
    )

    dispatcher = CommandDispatcher()
    isolated = FakeEvent(group=True, admin=False)
    isolated.set_extra("_session_isolated", True)
    assert (await dispatcher.dispatch(isolated, "kick"))["success"] is True

    shared = FakeEvent(group=True, admin=False)
    result = await dispatcher.dispatch(shared, "kick")
    assert result["success"] is False
    assert "权限不足" in result["result"]


async def test_plugin_scope_session_whitelist_blocks(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler(yields=[MessageEventResult().message("x")])
    plugin = _PluginMeta("some_plugin")
    register_command(
        registry,
        smap,
        module="some_plugin.main",
        func=handler,
        cmd="help",
        plugin=plugin,
    )

    dispatcher = CommandDispatcher()
    blocked = FakeEvent(plugins_name=["other_plugin"])
    result = await dispatcher.dispatch(blocked, "help")
    assert result["success"] is False
    assert "当前会话未启用插件" in result["result"]
    assert handler.calls == []

    # reserved 插件不受会话白名单限制（框架语义）
    plugin.reserved = True
    assert (await dispatcher.dispatch(blocked, "help"))["success"] is True


async def test_stale_cache_invalidated_on_plugin_state_change(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler()
    plugin = _PluginMeta("some_plugin")
    register_command(
        registry,
        smap,
        module="some_plugin.main",
        func=handler,
        cmd="help",
        plugin=plugin,
    )

    dispatcher = CommandDispatcher()
    assert dispatcher.list_plugins() == [{"name": "some_plugin", "command_count": 1}]

    # 插件在扫描后被停用：指纹失效，缓存不得再列出，分发必须拒绝
    plugin.activated = False
    assert dispatcher.list_plugins() == []
    result = await dispatcher.dispatch(FakeEvent(), "help")
    assert result["success"] is False
    assert "未找到匹配的命令" in result["result"]


async def test_stale_cache_invalidated_on_handler_enabled_flip(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler()
    meta, _ = register_command(
        registry, smap, module="some_plugin.main", func=handler, cmd="help"
    )

    dispatcher = CommandDispatcher()
    assert len(dispatcher.scan_commands()) == 1

    meta.enabled = False
    assert dispatcher.scan_commands() == []
    assert (await dispatcher.dispatch(FakeEvent(), "help"))["success"] is False


async def test_non_adapter_event_type_skipped(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler()
    register_command(
        registry,
        smap,
        module="some_plugin.main",
        func=handler,
        cmd="help",
        event_type=EventType.OnLLMRequestEvent,
    )

    dispatcher = CommandDispatcher()
    assert dispatcher.scan_commands() == []
    assert (await dispatcher.dispatch(FakeEvent(), "help"))["success"] is False


async def test_custom_filter_gate_and_config_dependency(clean_registry):
    registry, smap = clean_registry
    handler = make_asyncgen_handler(yields=[MessageEventResult().message("x")])
    meta, cmd_filter = register_command(
        registry, smap, module="some_plugin.main", func=handler, cmd="help"
    )
    gate = _CustomGate(ok=True, needs_cfg=True)
    cmd_filter.custom_filter_list.append(gate)

    # 未提供 config_getter → 条件无法核实 → fail closed
    dispatcher = CommandDispatcher()
    assert (await dispatcher.dispatch(FakeEvent(), "help"))["success"] is False
    assert handler.calls == []

    # 提供会话配置 getter → 照常评估并放行，cfg 透传给过滤器
    sentinel_cfg = {"wake_prefix": ["/"]}
    dispatcher = CommandDispatcher(config_getter=lambda event: sentinel_cfg)
    assert (await dispatcher.dispatch(FakeEvent(), "help"))["success"] is True
    assert gate.last_cfg is sentinel_cfg
    assert len(handler.calls) == 1

    # 过滤器不通过 → 拒绝
    gate.ok = False
    assert (await dispatcher.dispatch(FakeEvent(), "help"))["success"] is False


async def test_event_state_restored_after_success(clean_registry):
    registry, smap = clean_registry
    calls = []

    async def fn(_self, event):
        calls.append(event)
        event.set_result(MessageEventResult().message("handler 设置的结果"))
        event.stop_event()
        event.set_extra("junk", 1)
        event.call_llm = True
        yield MessageEventResult().message("输出")

    register_command(registry, smap, module="some_plugin.main", func=fn, cmd="help")

    dispatcher = CommandDispatcher()
    event = FakeEvent()
    prev_result = MessageEventResult().message("先前结果")
    event._result = prev_result
    event._extras["keep"] = 1

    result = await dispatcher.dispatch(event, "help", capture_result=True)

    assert result["success"] is True
    assert event._result is prev_result
    assert event._force_stopped is False
    assert event.call_llm is False
    assert event._extras == {"keep": 1}
    assert len(result["result_chains"]) == 1
    assert len(calls) == 1


async def test_event_state_restored_after_handler_crash(clean_registry):
    registry, smap = clean_registry

    async def fn(_self, event):
        event.stop_event()
        yield "partial"
        raise RuntimeError("boom")

    register_command(registry, smap, module="some_plugin.main", func=fn, cmd="help")

    dispatcher = CommandDispatcher()
    event = FakeEvent()
    prev_result = MessageEventResult().message("先前结果")
    event._result = prev_result

    result = await dispatcher.dispatch(event, "help")

    assert result["success"] is False
    assert "命令执行失败" in result["result"]
    # 异常路径同样恢复事件状态
    assert event._result is prev_result
    assert event._force_stopped is False


async def test_coro_returning_result_captured(clean_registry):
    registry, smap = clean_registry
    handler = make_coro_handler(return_value=MessageEventResult().message("协程结果"))
    register_command(
        registry, smap, module="some_plugin.main", func=handler, cmd="help"
    )

    dispatcher = CommandDispatcher()
    result = await dispatcher.dispatch(FakeEvent(), "help", capture_result=True)

    assert result["success"] is True
    assert result["result"] == "协程结果"
    assert len(result["result_chains"]) == 1


async def test_duplicate_command_names_highest_priority_wins(clean_registry):
    registry, smap = clean_registry
    loser = make_asyncgen_handler(yields=[MessageEventResult().message("loser")])
    winner = make_asyncgen_handler(yields=[MessageEventResult().message("winner")])
    register_command(
        registry,
        smap,
        module="plugin_a.main",
        func=loser,
        cmd="help",
        priority=0,
    )
    register_command(
        registry,
        smap,
        module="plugin_b.main",
        func=winner,
        cmd="help",
        priority=10,
    )

    dispatcher = CommandDispatcher()
    result = await dispatcher.dispatch(FakeEvent(), "help")

    # 注册表按 priority 降序（框架执行顺序），同名命令取第一个
    assert result["success"] is True
    assert result["result"] == "winner"
    assert len(winner.calls) == 1
    assert loser.calls == []


async def test_alias_matching_longest_complete_name(clean_registry):
    registry, smap = clean_registry
    handler = make_typed_handler()
    register_command(
        registry,
        smap,
        module="some_plugin.main",
        func=handler,
        cmd="count",
        alias="c",
    )

    dispatcher = CommandDispatcher()
    result = await dispatcher.dispatch(FakeEvent(), "c 3")

    assert result["success"] is True
    assert handler.calls == [{"num": 3, "greeting": "hi"}]


# ---------------------------------------------------------------------------
# 工具归属回退：handler_module_path 缺失时回退 handler.__module__
# （框架 spec_to_func 不填该字段，装载生命周期按 handler.__module__ 补写；
# 补写前扫描需能识别插件归属，fail closed）
# ---------------------------------------------------------------------------


async def test_tool_module_fallback_via_handler_dunder_module(clean_registry):
    registry, smap = clean_registry

    async def plugin_tool_handler(event):
        return "ok"

    tool = FunctionTool(
        name="late_tool",
        description="注册早于装载完成的插件工具",
        parameters={"type": "object", "properties": {}},
        handler=plugin_tool_handler,
    )
    assert getattr(tool, "handler_module_path", None) is None

    module = plugin_tool_handler.__module__
    smap[module] = _PluginMeta("some_plugin", activated=True)
    assert ToolScanner.is_tool_available(tool) is True

    manager = make_manager([tool])
    assert await manager.can_execute(tool) is True
    assert "late_tool" in await manager.get_enabled_names()

    # 插件停用后：回退解析同样命中禁用状态
    smap[module].activated = False
    assert ToolScanner.is_tool_available(tool) is False
    assert await manager.can_execute(tool) is False
    assert (await manager.build_active_tool_set()).names() == []

    # describe 报告解析后的归属路径与插件层状态
    tool_set = ToolSet()
    tool_set.add_tool(tool)
    snapshot = manager.describe_tool_set(tool_set)
    assert snapshot[0]["handler_module_path"] == module
    assert snapshot[0]["plugin_activated"] is False


async def test_tool_module_fallback_ignores_non_star_modules(clean_registry):
    registry, smap = clean_registry

    # handler.__module__ 不在 star_map（MCP / 框架模块 / 临时包装）→
    # 不误判为插件工具，保持"无所属插件"语义（仅按 active 判定）
    async def outsider_handler(event):
        return "ok"

    tool = FunctionTool(
        name="mcp_like",
        description="mcp",
        parameters={"type": "object", "properties": {}},
        handler=outsider_handler,
    )
    assert ToolScanner.is_tool_available(tool) is True
    snapshot = ToolScanner(_FakeManager([])).describe_tool(tool)
    assert snapshot["plugin_activated"] is None
    assert snapshot["handler_module_path"] is None

    manager = make_manager([tool])
    assert await manager.can_execute(tool) is True

    # 无 handler 的工具（MCP 形态）同样仅按 active 判定
    bare = FunctionTool(
        name="no_handler",
        description="mcp",
        parameters={"type": "object", "properties": {}},
    )
    assert ToolScanner.is_tool_available(bare) is True
