"""命令分发器 — 扫描并执行其他插件注册的命令。

允许用户通过 LLM 自然语言调用其他插件命令。激活条件与框架
WakingCheckStage（astrbot/core/pipeline/waking_check/stage.py）对齐：

- 权限判定语义与 PermissionTypeFilter.filter 一致（admin / group_admin /
  shared_group_admin / member；群外不限制 group_admin 类命令）；
- 插件作用域读取 event.plugins_name（框架按会话配置档的
  disabled_plugins / plugin_set 计算后写入事件），保留 reserved 豁免；
- 命令自带的 CustomFilter 经 CommandFilter.custom_filter_ok 照常评估
  （框架在 CommandFilter.filter 内执行同样的 AND 判定）；
- 平台 / 消息类型过滤器照常评估；
- 内容型（RegexFilter）、UI 交互（UIActionFilter / ButtonActionFilter）
  以及一切未知过滤器一律 fail closed：拒绝执行，绝不绕过无法核实的条件。

扫描缓存以「handler 集合 + enabled 状态 + 插件激活状态」指纹自动失效；
分发时对插件激活、handler.enabled 与上述全部条件实时复核，
缓存过期不放大任何权限。
"""

import functools
import inspect
import re
from collections.abc import Callable
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import EventType, star_handlers_registry

try:
    from astrbot.core.i18n import get_config_locale
except ImportError:
    # AstrBot 4.29.x has no core localization module.
    get_config_locale = None

_DEFAULT_LOCALE = "zh-CN"


class CommandDispatcher:
    """命令扫描与分发器"""

    def __init__(self, config_getter: Callable[[AstrMessageEvent], Any] | None = None):
        """
        Args:
            config_getter: 可选，返回当前会话生效配置（AstrBotConfig 或兼容
                映射），用于 CustomFilter 评估与参数校验错误本地化。未提供时
                依赖配置的过滤器若抛异常将按 fail closed 拒绝执行。
        """
        self._config_getter = config_getter
        self._commands_cache: list[dict] | None = None
        self._cache_signature: tuple | None = None

    def _resolve_config(self, event: AstrMessageEvent) -> Any | None:
        """获取会话生效配置；失败时返回 None（由调用方 fail closed）。"""
        if self._config_getter is None:
            return None
        try:
            return self._config_getter(event)
        except Exception as e:
            logger.warning(f"[ChatEngine] 获取会话配置失败: {e}")
            return None

    @staticmethod
    def _resolve_locale(cfg: Any) -> str:
        """与会话配置档一致的本地化语言；无法确定时退回 zh-CN。"""
        if cfg is None or get_config_locale is None:
            return _DEFAULT_LOCALE
        try:
            return get_config_locale(cfg)
        except Exception:
            return _DEFAULT_LOCALE

    @staticmethod
    def _registry_signature() -> tuple:
        """注册表指纹：handler 集合、enabled 或插件激活状态变化即失效缓存。"""
        handlers = tuple(
            (h.handler_full_name, bool(getattr(h, "enabled", True)))
            for h in star_handlers_registry
        )
        plugins = tuple(
            (path, bool(getattr(meta, "activated", False)))
            for path, meta in star_map.items()
        )
        return (handlers, plugins)

    #  扫描

    def scan_commands(self) -> list[dict]:
        """扫描所有已注册的命令处理器（不含 chat_engine 自身）。

        仅扫描 AdapterMessageEvent 类型的 handler（命令只可能注册在该事件上），
        并跳过指令组节点（它本身不执行具体操作，子命令才是）。

        Returns:
            list[dict]: 命令信息列表，每项包含 name, aliases, description,
            parameters, plugin_name, permission, handler, filter
        """
        signature = self._registry_signature()
        if self._commands_cache is not None and self._cache_signature == signature:
            return self._commands_cache

        commands: list[dict] = []
        seen: set[str] = set()

        for handler in star_handlers_registry:
            # 命令只注册在适配器消息事件上，其余事件类型的 handler 不属于命令
            if getattr(handler, "event_type", None) != EventType.AdapterMessageEvent:
                continue

            # 跳过 chat_engine 自身的 handler
            if "chat_engine" in str(getattr(handler, "handler_module_path", "")):
                continue

            # 跳过未激活的插件
            plugin_meta = star_map.get(handler.handler_module_path)
            if not plugin_meta or not getattr(plugin_meta, "activated", False):
                continue

            # 跳过已禁用的 handler
            if not getattr(handler, "enabled", True):
                continue

            # 查找 CommandFilter
            cmd_filter: CommandFilter | None = None
            for f in getattr(handler, "event_filters", []):
                if isinstance(f, CommandFilter):
                    cmd_filter = f
                    break

            if not cmd_filter:
                continue

            # 获取完整命令名列表
            try:
                names = cmd_filter.get_complete_command_names()
            except Exception:
                continue

            if not names:
                continue

            # 跳过命令组 handler（它本身不执行具体操作，子命令才是）
            is_group = False
            for f in getattr(handler, "event_filters", []):
                if isinstance(f, CommandGroupFilter):
                    is_group = True
                    break

            if is_group:
                continue

            primary_name = names[0]

            # 去重（注册表按 priority 降序排列，先注册者即高优先级者）
            if primary_name in seen:
                continue
            seen.add(primary_name)

            # 获取插件名
            plugin_meta = star_map.get(handler.handler_module_path)
            plugin_name = (
                plugin_meta.display_name or plugin_meta.name
                if plugin_meta
                else handler.handler_module_path
            )

            # 构建参数描述
            param_desc = self._build_param_description(cmd_filter)

            # 确定命令权限
            permission = self._determine_permission(handler)

            commands.append(
                {
                    "name": primary_name,
                    "aliases": [n for n in names[1:] if n],
                    "description": handler.desc or "",
                    "parameters": param_desc,
                    "plugin_name": plugin_name,
                    "permission": permission,
                    "handler": handler,
                    "filter": cmd_filter,
                }
            )

        self._commands_cache = commands
        self._cache_signature = signature
        return commands

    def refresh(self):
        """清除缓存，强制下次重新扫描"""
        self._commands_cache = None
        self._cache_signature = None

    def list_plugins(self) -> list[dict]:
        """列出所有提供命令的插件（含框架内置）。

        Returns:
            list[dict]: 插件信息列表，每项包含 name, command_count
        """
        commands = self.scan_commands()
        plugin_map: dict[str, int] = {}
        for cmd in commands:
            name = cmd["plugin_name"]
            plugin_map[name] = plugin_map.get(name, 0) + 1

        return [
            {"name": name, "command_count": count}
            for name, count in sorted(plugin_map.items())
        ]

    def list_commands(self, plugin: str = "", query: str = "") -> list[dict]:
        """查询命令列表，支持按插件名或关键词过滤。

        Args:
            plugin: 按插件名过滤（精确匹配）。
            query: 按关键词过滤（模糊匹配命令名、描述、别名）。

        Returns:
            list[dict]: 命令信息列表
        """
        commands = self.scan_commands()

        if plugin:
            commands = [c for c in commands if c["plugin_name"] == plugin]

        if query:
            q = query.lower()
            commands = [
                c
                for c in commands
                if q in c["name"].lower()
                or q in c["description"].lower()
                or any(q in a.lower() for a in c["aliases"])
            ]

        result = []
        for cmd in commands:
            item = {"name": cmd["name"]}
            if cmd["aliases"]:
                item["aliases"] = cmd["aliases"]
            if cmd["description"]:
                item["description"] = cmd["description"]
            if cmd["parameters"]:
                item["parameters"] = cmd["parameters"]
            if cmd["permission"] != "everyone":
                item["permission"] = cmd["permission"]
            result.append(item)

        return result

    def find_handler(self, command_str: str):
        """根据命令字符串查找匹配的 handler（实时扫描注册表，不读缓存）。

        匹配规则：取匹配长度最长的完整命令名；长度相同取注册表中靠前者
        （注册表按 priority 降序排列，即框架执行顺序中的第一个）。
        指令组节点与非 AdapterMessageEvent handler 不参与匹配。

        Args:
            command_str: 命令字符串（不含唤醒前缀），如 "help" 或 "plugin list"

        Returns:
            匹配的 (handler, cmd_filter, matched_name, permission) 元组，未找到返回 None
        """
        command_str = re.sub(r"\s+", " ", command_str.strip())
        if not command_str:
            return None

        best_match = None
        best_match_len = 0

        for handler in star_handlers_registry:
            if getattr(handler, "event_type", None) != EventType.AdapterMessageEvent:
                continue
            if "chat_engine" in str(getattr(handler, "handler_module_path", "")):
                continue
            # 跳过未激活的插件
            plugin_meta = star_map.get(handler.handler_module_path)
            if not plugin_meta or not getattr(plugin_meta, "activated", False):
                continue
            if not getattr(handler, "enabled", True):
                continue

            has_group_filter = False
            cmd_filters: list[CommandFilter] = []
            for f in getattr(handler, "event_filters", []):
                if isinstance(f, CommandGroupFilter):
                    has_group_filter = True
                elif isinstance(f, CommandFilter):
                    cmd_filters.append(f)
            if has_group_filter or not cmd_filters:
                continue

            for f in cmd_filters:
                try:
                    names = f.get_complete_command_names()
                except Exception:
                    continue
                for name in names:
                    if not name:
                        continue
                    if command_str == name or command_str.startswith(name + " "):
                        if len(name) > best_match_len:
                            perm = self._determine_permission(handler)
                            best_match = (handler, f, name, perm)
                            best_match_len = len(name)

        return best_match

    #  激活条件复核（fail closed）

    def _check_executable(
        self,
        handler,
        cmd_filter: CommandFilter,
        event: AstrMessageEvent,
        cfg: Any,
        matched_name: str,
    ) -> str | None:
        """分发前复核框架激活条件。返回 None 表示放行，否则返回拒绝原因。

        无法核实的过滤器一律拒绝（fail closed），绝不静默绕过。
        """
        plugin_meta = star_map.get(handler.handler_module_path)

        # 1) 插件作用域：框架按会话配置档计算 event.plugins_name
        #    （disabled_plugins / plugin_set），保留 reserved 豁免
        plugins_name = getattr(event, "plugins_name", None)
        if plugins_name is not None and plugin_meta is not None:
            plugin_name = getattr(plugin_meta, "name", "")
            if not getattr(plugin_meta, "reserved", False) and (
                plugin_name not in plugins_name
            ):
                return (
                    f"当前会话未启用插件「{plugin_name}」，"
                    f"命令 '{matched_name}' 不可用。"
                )

        # 2) 权限：逐个核对 handler 上的全部 PermissionTypeFilter（框架对每个
        #    都评估，任一未通过即拒绝）。判定语义与 PermissionTypeFilter.filter
        #    一致（群外不限制 group_admin / shared_group_admin；组合 Flag 值
        #    与框架同样按放行处理）。
        in_group = bool(event.get_group_id())
        for f in getattr(handler, "event_filters", []):
            if not isinstance(f, PermissionTypeFilter):
                continue
            ptype = f.permission_type
            if ptype == PermissionType.ADMIN and not event.is_admin():
                return f"权限不足：命令 '{matched_name}' 仅限管理员使用。"
            if (
                ptype == PermissionType.GROUP_ADMIN
                and in_group
                and not event.is_admin()
            ):
                return f"权限不足：命令 '{matched_name}' 仅限群管理员使用。"
            if (
                ptype == PermissionType.SHARED_GROUP_ADMIN
                and in_group
                and not (
                    event.is_admin() or event.get_extra("_session_isolated", False)
                )
            ):
                return f"权限不足：命令 '{matched_name}' 仅限群管理员使用。"

        # 3) 命令自带的 CustomFilter（框架在 CommandFilter.filter 内评估）
        if getattr(cmd_filter, "custom_filter_list", None):
            try:
                ok = cmd_filter.custom_filter_ok(event, cfg)
            except Exception as e:
                logger.warning(
                    f"[ChatEngine] 命令 '{matched_name}' 自定义过滤器评估失败: {e}"
                )
                return f"命令 '{matched_name}' 的条件无法核实，已拒绝执行。"
            if not ok:
                return f"权限不足：命令 '{matched_name}' 的使用条件未通过。"

        # 4) handler 其余过滤器（PermissionTypeFilter 已在步骤 2 处理）
        for f in getattr(handler, "event_filters", []):
            if f is cmd_filter or isinstance(f, PermissionTypeFilter):
                continue
            filter_name = type(f).__name__
            if filter_name in ("PlatformAdapterTypeFilter", "EventMessageTypeFilter"):
                # 框架标准过滤器，直接用过滤器自身的判定逻辑核实
                try:
                    ok = bool(f.filter(event, cfg))
                except Exception as e:
                    logger.warning(
                        f"[ChatEngine] 命令 '{matched_name}' 过滤器评估失败: {e}"
                    )
                    return f"命令 '{matched_name}' 的条件无法核实，已拒绝执行。"
                if not ok:
                    return f"当前平台或聊天类型不支持命令 '{matched_name}'。"
                continue
            if filter_name == "RegexFilter":
                return f"命令 '{matched_name}' 由正则触发，无法通过自然语言执行。"
            if filter_name in ("UIActionFilter", "ButtonActionFilter"):
                return f"命令 '{matched_name}' 仅限界面或按钮交互触发。"
            # 未知过滤器：无法核实是否放行，fail closed
            return f"命令 '{matched_name}' 存在无法核实的条件（{filter_name}），已拒绝执行。"

        return None

    #  分发

    async def dispatch(
        self, event: AstrMessageEvent, command_str: str, capture_result: bool = False
    ) -> dict[str, Any]:
        """分发命令并返回执行结果。

        Args:
            event: 消息事件
            command_str: 命令字符串
            capture_result: 是否捕获结果链（用于直接发送给用户）

        Returns:
            dict: 包含 success (bool) 和 result (str) 的结果字典。
                  当 capture_result=True 时，额外包含 result_chains (list[list])。
        """
        command_str = re.sub(r"\s+", " ", command_str.strip())

        # 去除前导 /
        if command_str.startswith("/"):
            command_str = command_str[1:].strip()

        if not command_str:
            return {"success": False, "result": "命令不能为空。"}

        match = self.find_handler(command_str)
        if not match:
            return {
                "success": False,
                "result": (
                    f"未找到匹配的命令: '{command_str}'。"
                    "请直接告知用户该命令不存在，不要尝试其他命令。"
                ),
            }

        handler, cmd_filter, matched_name, _permission = match

        # 激活条件复核：权限 / 插件作用域 / 其余过滤器（fail closed）
        cfg = self._resolve_config(event)
        deny_reason = self._check_executable(
            handler, cmd_filter, event, cfg, matched_name
        )
        if deny_reason:
            return {"success": False, "result": deny_reason}

        # 提取剩余文本作为参数
        remaining = command_str[len(matched_name) :].strip()
        params_list = [p for p in remaining.split(" ") if p] if remaining else []

        # 解析参数：保留 CommandFilter 发现的已声明参数定义，
        # 缺少必填参数时与框架一致抛 ValueError（不再静默空参调用）
        handler_params = getattr(cmd_filter, "handler_params", {}) or {}
        params: dict = {}
        if handler_params:
            try:
                parse_params = cmd_filter.validate_and_convert_params
                if "locale" in inspect.signature(parse_params).parameters:
                    params = parse_params(
                        params_list, handler_params, locale=self._resolve_locale(cfg)
                    )
                else:
                    params = parse_params(params_list, handler_params)
            except ValueError as e:
                return {
                    "success": False,
                    "result": f"参数解析失败: {e}",
                }

        # 执行命令 handler
        result: dict[str, Any]
        captured_chains: list[list] = []
        try:
            plugin_meta = star_map.get(handler.handler_module_path)
            plugin_display = (
                plugin_meta.display_name or plugin_meta.name
                if plugin_meta
                else "未知插件"
            )
            logger.info(
                f"[ChatEngine] 命令分发: {command_str} -> "
                f"{plugin_display}.{handler.handler_name}"
            )

            # 保存当前 event 状态，执行后恢复（防止影响 Chat Engine 自身管道）
            saved_result = event._result
            saved_stopped = event._force_stopped
            saved_call_llm = getattr(event, "call_llm", None)
            saved_extras = dict(getattr(event, "_extras", {}) or {})

            result_text: str | None = None
            try:
                ret = self._invoke_handler(handler, event, params)

                if inspect.isasyncgen(ret):
                    result_text = await self._consume_asyncgen(
                        ret, capture_result, captured_chains
                    )
                elif inspect.isawaitable(ret):
                    ret_result = await ret
                    if isinstance(ret_result, MessageEventResult):
                        chain = getattr(ret_result, "chain", []) or []
                        text = self._chain_text(chain)
                        if text:
                            result_text = text
                        if capture_result and chain:
                            captured_chains.append(list(chain))
                    elif ret_result is not None:
                        result_text = str(ret_result)
                elif ret is not None:
                    result_text = str(ret)

                # 捕获 event._result（适用于非 async gen 或未 yield 结果的情况）
                if capture_result and not captured_chains and event._result is not None:
                    chain = getattr(event._result, "chain", []) or []
                    if chain:
                        captured_chains.append(list(chain))

                # 检查 handler 是否通过 event.set_result 设置了结果
                if result_text is None and event._result is not None:
                    result_text = (
                        self._chain_text(getattr(event._result, "chain", []) or [])
                        or None
                    )
            finally:
                event._result = saved_result
                event._force_stopped = saved_stopped
                if saved_call_llm is not None:
                    event.call_llm = saved_call_llm
                extras = getattr(event, "_extras", None)
                if extras is not None:
                    extras.clear()
                    extras.update(saved_extras)

            result = {
                "success": True,
                "result": result_text or "命令执行完成（无输出）",
            }
            if capture_result and captured_chains:
                result["result_chains"] = captured_chains

        except Exception as e:
            logger.error(f"[ChatEngine] 命令分发执行失败: {e}", exc_info=True)
            return {
                "success": False,
                "result": f"命令执行失败: {type(e).__name__}: {e}",
            }

        return result

    @staticmethod
    def _invoke_handler(handler, event, params: dict):
        """调用命令 handler，与框架一致地以 event 为首个业务参数。

        不基于 TypeError 重试。框架经 functools.partial(raw, 实例) 绑定，
        直接以 (event, **params) 调用；重载竞态可能残留未绑定的裸函数
        （首参名为 self），仅在签名确定该形态时补占位实例调用。
        签名不匹配的 TypeError 由 dispatch 的异常路径兜底返回失败。
        """
        callable_obj = handler.handler
        if isinstance(callable_obj, functools.partial):
            return callable_obj(event, **params)
        try:
            signature = inspect.signature(callable_obj)
            first = next(iter(signature.parameters.values()), None)
        except (TypeError, ValueError):
            first = None
        if first is not None and first.name == "self":
            logger.warning(
                f"[ChatEngine] 命令 handler {handler.handler_name} 未绑定实例，"
                "以占位实例调用。"
            )
            return callable_obj(None, event, **params)
        return callable_obj(event, **params)

    async def _consume_asyncgen(
        self, ret, capture_result: bool, captured_chains: list[list]
    ) -> str | None:
        """消费异步生成器 handler 的所有 yield，返回最后一段文本。

        与框架 call_handler 一致：yield 的 MessageEventResult（含旧别名
        CommandResult）作为结果链，其余对象取 text 或 str()。
        """
        parts: list[str] = []
        async for item in ret:
            if item is None:
                continue
            if isinstance(item, MessageEventResult):
                chain = getattr(item, "chain", []) or []
                text = self._chain_text(chain)
                if text:
                    parts.append(text)
                # 捕获完整链用于直接发送（保持每条消息独立）
                if capture_result and chain:
                    captured_chains.append(list(chain))
                continue
            if isinstance(getattr(item, "text", None), str):
                parts.append(item.text)
            else:
                parts.append(str(item))
        return parts[-1] if parts else None

    #  内部工具方法

    @staticmethod
    def _chain_text(chain: list) -> str:
        """提取消息链中的文本（无 text 属性的组件如图片跳过）。"""
        parts = []
        for comp in chain:
            if isinstance(getattr(comp, "text", None), str):
                parts.append(comp.text)
        return "".join(parts)

    @staticmethod
    def _determine_permission(handler) -> str:
        """从 handler 的 event_filters 中确定权限等级。

        语义与框架 PermissionTypeFilter.filter 对齐（框架对非
        ADMIN/GROUP_ADMIN/SHARED_GROUP_ADMIN 一律放行，即 member/everyone）。

        Returns:
            "admin" | "group_admin" | "shared_group_admin" | "member" | "everyone"
        """
        for f in getattr(handler, "event_filters", []):
            if isinstance(f, PermissionTypeFilter):
                if f.permission_type == PermissionType.ADMIN:
                    return "admin"
                if f.permission_type == PermissionType.GROUP_ADMIN:
                    return "group_admin"
                if f.permission_type == PermissionType.SHARED_GROUP_ADMIN:
                    return "shared_group_admin"
                return "member"
        return "everyone"

    @staticmethod
    def _build_param_description(cmd_filter: CommandFilter) -> str:
        """从 CommandFilter 构建参数描述文本。"""
        handler_params = getattr(cmd_filter, "handler_params", {})
        if not handler_params:
            return ""

        parts = []
        for name, val in handler_params.items():
            if isinstance(val, type):
                parts.append(f"{name}({val.__name__})")
            elif isinstance(val, str) and val:
                parts.append(f'{name}="{val}"')
            elif isinstance(val, bool):
                parts.append(f"{name}={val}")
            elif isinstance(val, (int, float)):
                parts.append(f"{name}={val}")
            else:
                parts.append(f"{name}")

        return ", ".join(parts)
