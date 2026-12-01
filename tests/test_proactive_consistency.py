"""主动回复调度/发送一致性测试。

覆盖点：
- 判断与生成共用一份纯文本快照（一次性取自原始上下文库）
- 记忆检索以对话内容为查询（而非触发原因）
- 通知代际失效：判断/生成期间到达的普通消息使主动回复丢弃
- 回执制计数：连续主动计数/轮数重置/冷却只在真正送达后生效
- 真实分段结果：只存储交到平台手里的文本，部分送达不算完整回执
- 每会话唯一自动任务：占用槽位时保留计数，窗口/唤醒任务按身份清理
- 旧注册表条目：exact 模式（require_key_is_umo）下保留但不自动发送
- reset_session_activity：失效在途生成、清零计数、保留开关、锁外取消
- busy_check / send_chain / candidates_getter / context_prefix / diagnostics
- observed 门控：未记录的隐形消息不累计 AI 判断；FriendMessage 不按群聊判定

运行约束（见 CLAUDE.md）：仅依赖 astrbot.api 的 logger 桩（conftest 注入）；
管理器内 astrbot.core.message 为延迟导入，此处仅在其缺失时注入最小桩。
"""

import asyncio
import json
import sys
import types
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from astrbot_plugin_chat_engine.context.diagnostics import ReplyDiagnostics
from astrbot_plugin_chat_engine.context.inflight import InflightManager
from astrbot_plugin_chat_engine.proactive.manager import ProactiveManager
from astrbot_plugin_chat_engine.utils import SHANGHAI_TZ


def _ensure_astrbot_message_stubs() -> None:
    """脱离 AstrBot 运行环境时注入最小消息组件桩（管理器为延迟导入）。"""
    try:
        import astrbot.core.message.components  # noqa: F401
        import astrbot.core.message.message_event_result  # noqa: F401

        return
    except Exception:
        pass

    if "astrbot" not in sys.modules:
        sys.modules["astrbot"] = types.ModuleType("astrbot")
    if "astrbot.core" not in sys.modules:
        core = types.ModuleType("astrbot.core")
        sys.modules["astrbot.core"] = core
        sys.modules["astrbot"].core = core
    if "astrbot.core.message" not in sys.modules:
        message = types.ModuleType("astrbot.core.message")
        sys.modules["astrbot.core.message"] = message
        sys.modules["astrbot.core"].message = message

    components = types.ModuleType("astrbot.core.message.components")

    class Plain:
        def __init__(self, text):
            self.text = text

    components.Plain = Plain
    sys.modules["astrbot.core.message.components"] = components

    mer = types.ModuleType("astrbot.core.message.message_event_result")

    class MessageChain:
        def __init__(self, chain):
            self.chain = chain

    mer.MessageChain = MessageChain
    sys.modules["astrbot.core.message.message_event_result"] = mer


_ensure_astrbot_message_stubs()

GROUP_KEY = "aiocqhttp:g100"
GROUP_UMO = "inst1:GroupMessage:g100"


class ScriptedProvider:
    """记录 text_chat 入参、按脚本返回的 Provider 桩。

    results 依次消费：异常实例则抛出（模拟 Provider 故障），
    其他项原样返回；耗尽后返回 null 决策（保持沉默）。
    gate=(started, release) 时首个调用阻塞在 release，用于注入并发消息。
    """

    def __init__(self, name, results=None, gate=None):
        self.name = name
        self.calls = []
        self._results = list(results) if results else []
        self.started, self.release = gate or (None, None)

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        if self.release is not None:
            if self.started is not None:
                self.started.set()
            await self.release.wait()
        if self._results:
            item = self._results.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return SimpleNamespace(completion_text='{"message":null}')


class ScriptedSendContext:
    """StarContext 桩：按脚本回执 send_message，记录已送达文本。"""

    def __init__(self, results=None):
        self.results = list(results) if results is not None else None
        self.sent = []

    async def send_message(self, umo, chain) -> bool:
        text = "".join(getattr(c, "text", "") for c in chain.chain)
        if self.results is None:
            ok = True
        else:
            ok = bool(self.results.pop(0)) if self.results else False
        if ok:
            self.sent.append(text)
        return ok


class StubCtxMgr:
    """context_mgr 桩：load_context 返回固定历史并计数（快照一次性验证）。"""

    def __init__(self, messages):
        self._messages = messages
        self.load_calls = 0
        self.saved = []
        self.inflight_mgr = InflightManager()

    async def load_context(self, key):
        self.load_calls += 1
        return self._messages

    async def append_assistant_message(self, key, msg, provider=None):
        self.saved.append(msg)


class MemoryStub:
    """记忆桩：记录检索 query（验证以对话而非触发原因检索）。"""

    def __init__(self):
        self.queries = []

    async def get_memory_prompt(self, session_key, query="", hits=None):
        self.queries.append(query)
        return "### Short-Term Memory\n- [id:1] 上次聊到火锅"


class ChainTransport:
    """共享发送通道桩：记录 (umo, components 文本) 并返回送达回执。"""

    def __init__(self):
        self.chains = []

    async def __call__(self, umo, components) -> bool:
        self.chains.append((umo, [getattr(c, "text", "") for c in components]))
        return True


def make_manager(
    tmp_path,
    context_messages=None,
    config=None,
    provider=None,
    memory_mgr=None,
    **kwargs,
):
    cfg = {
        "enable_proactive": False,
        "proactive_ai_judge_context_messages": 10,
        "split_delay_ms": 0,
    }
    if config:
        cfg.update(config)
    if provider is None:
        provider = ScriptedProvider(
            "prov", [SimpleNamespace(completion_text='{"message":"在吗"}')]
        )
    ctx = StubCtxMgr(context_messages or [])
    context = ScriptedSendContext()
    mgr = ProactiveManager(
        config=cfg,
        data_dir=str(tmp_path),
        context=context,
        provider_getter=lambda: provider,
        persona_mgr=None,
        context_mgr=ctx,
        memory_mgr=memory_mgr,
        **kwargs,
    )
    return mgr, provider, ctx, context


def past_iso(minutes):
    return (datetime.now(SHANGHAI_TZ) - timedelta(minutes=minutes)).isoformat()


# ---------------------------------------------------------------- 判断/生成快照


async def test_judge_and_generation_share_one_snapshot(tmp_path):
    """判断与生成共用同一份快照：原始上下文库只读取一次，两阶段提示一致。"""
    messages = [
        {"role": "user", "message_id": "m1", "content": "Alice(u1)说：今天吃什么"},
        {"role": "assistant", "content": "〔AI主动发言〕火锅"},
    ]
    provider = ScriptedProvider(
        "prov",
        [
            SimpleNamespace(completion_text="YES"),
            SimpleNamespace(completion_text='{"message":"那要不要一起点"}'),
        ],
    )
    mgr, provider, ctx, context = make_manager(tmp_path, messages, provider=provider)
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    mgr._schedule_cooldown_wakeup = Mock()

    await mgr._ai_judge_and_reply(GROUP_KEY)

    # 快照只取一次（判断取完直接传给生成，不再二次读库）
    assert ctx.load_calls == 1
    assert len(provider.calls) == 2
    snapshot_line = "[msg:m1] Alice(u1)说：今天吃什么"
    for call in provider.calls:
        assert snapshot_line in call["prompt"]
    assert context.sent == ["那要不要一起点"]
    # 回执后才进入冷却，且旧钩子约定保持不变：(key, cooldown_sec)
    mgr._schedule_cooldown_wakeup.assert_called_once_with(GROUP_KEY, 300)


async def test_memory_searches_conversation_not_trigger_reason(tmp_path):
    """记忆检索以对话快照为查询，触发原因（内部状态描述）不进入检索。"""
    messages = [{"role": "user", "message_id": "m1", "content": "Alice(u1)说：想火锅"}]
    memory = MemoryStub()
    mgr, provider, _, _ = make_manager(tmp_path, messages, memory_mgr=memory)
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)

    reason = "用户已 30 分钟未发消息（超时阈值 30 分钟）"
    assert await mgr._send_proactive(GROUP_KEY, reason)

    assert len(memory.queries) == 1
    assert "[msg:m1] Alice(u1)说：想火锅" in memory.queries[0]
    assert "30 分钟" not in memory.queries[0]
    assert provider.calls


# ---------------------------------------------------------------- 通知代际失效


async def test_message_during_generation_invalidates_proactive(tmp_path):
    """生成期间到达普通消息 → 丢弃主动回复（普通回合优先）。"""
    started, release = asyncio.Event(), asyncio.Event()
    provider = ScriptedProvider(
        "prov",
        [SimpleNamespace(completion_text='{"message":"嗨"}')],
        gate=(started, release),
    )
    mgr, _, ctx, context = make_manager(tmp_path, provider=provider)
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)

    task = asyncio.create_task(mgr._send_proactive(GROUP_KEY, "timeout"))
    await asyncio.wait_for(started.wait(), 1)
    await mgr.on_message(GROUP_KEY)
    release.set()

    assert await task is False
    assert not context.sent
    assert not ctx.saved


async def test_judge_phase_message_also_invalidates(tmp_path):
    """通知代际在判断前捕获：判断期间到达的消息同样使发送失效、不进冷却。"""
    started, release = asyncio.Event(), asyncio.Event()
    provider = ScriptedProvider(
        "prov",
        [
            SimpleNamespace(completion_text="YES"),
            SimpleNamespace(completion_text='{"message":"嗨"}'),
        ],
        gate=(started, release),
    )
    messages = [{"role": "user", "message_id": "m1", "content": "Alice(u1)说：在吗"}]
    mgr, _, ctx, context = make_manager(
        tmp_path, context_messages=messages, provider=provider
    )
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    mgr._schedule_cooldown_wakeup = Mock()

    task = asyncio.create_task(mgr._ai_judge_and_reply(GROUP_KEY))
    await asyncio.wait_for(started.wait(), 1)
    await mgr.on_message(GROUP_KEY)
    release.set()
    await task

    assert not context.sent
    assert not ctx.saved
    mgr._schedule_cooldown_wakeup.assert_not_called()


# ---------------------------------------------------------------- 回执制计数


async def test_timeout_count_is_receipt_based(tmp_path):
    """连续主动计数只在发送回执后累加；未送达（模型放弃）不计数。"""
    provider = ScriptedProvider(
        "prov",
        [
            SimpleNamespace(completion_text="（决定保持安静）"),
            SimpleNamespace(completion_text='{"message":"在吗"}'),
        ],
    )
    mgr, _, _, _ = make_manager(tmp_path, provider=provider)
    session = mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)

    await mgr._auto_timeout_trigger(GROUP_KEY, "r", GROUP_UMO)
    assert session["consecutive_proactive_count"] == 0

    await mgr._auto_timeout_trigger(GROUP_KEY, "r", GROUP_UMO)
    assert session["consecutive_proactive_count"] == 1


# ---------------------------------------------------------------- 真实分段结果


async def test_partial_segment_delivery_stores_only_handed_text(tmp_path):
    """分段中途失败：只存储已送达的段，返回 False（不算完整回执）。"""
    provider = ScriptedProvider(
        "prov", [SimpleNamespace(completion_text='{"message":"一二三"}')]
    )
    mgr, _, ctx, context = make_manager(tmp_path, provider=provider)
    mgr._split_fn = lambda t: ["一。", "二。", "三。"]
    context.results = [True, True, False]
    session = mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    session["round_count"] = 2

    assert not await mgr._send_proactive(GROUP_KEY, "r")

    assert context.sent == ["一。", "二。"]
    assert ctx.saved == [{"role": "assistant", "content": "〔AI主动发言〕一。\n二。"}]
    # 未完整送达：轮数计数不被重置
    assert session["round_count"] == 2


async def test_full_segment_delivery_returns_receipt(tmp_path):
    """全部分段送达：完整回执，存储全文并重置轮数计数。"""
    provider = ScriptedProvider(
        "prov", [SimpleNamespace(completion_text='{"message":"一二三"}')]
    )
    mgr, _, ctx, context = make_manager(tmp_path, provider=provider)
    mgr._split_fn = lambda t: ["一。", "二。", "三。"]
    context.results = [True, True, True]
    session = mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    session["round_count"] = 2

    assert await mgr._send_proactive(GROUP_KEY, "r")

    assert context.sent == ["一。", "二。", "三。"]
    assert ctx.saved == [
        {"role": "assistant", "content": "〔AI主动发言〕一。\n二。\n三。"}
    ]
    assert session["round_count"] == 0


# ---------------------------------------------------------------- 每会话唯一自动任务


async def test_busy_slot_keeps_accumulated_count(tmp_path):
    """自动任务占用槽位时：窗口触发保留累计计数，空闲后重新触发成功。"""
    provider = ScriptedProvider(
        "prov",
        [
            SimpleNamespace(completion_text="YES"),
            SimpleNamespace(completion_text='{"message":"插一句"}'),
        ],
    )
    messages = [{"role": "user", "message_id": "m1", "content": "Alice(u1)说：在吗"}]
    mgr, provider, _, context = make_manager(
        tmp_path, context_messages=messages, provider=provider
    )
    session = mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    session["ai_judge_enabled"] = True
    session["ai_judge_count"] = 5

    assert mgr._spawn_auto(GROUP_KEY, asyncio.sleep(0.2)) is True
    await mgr._on_judge_window_expired(GROUP_KEY, 0)
    assert session["ai_judge_count"] == 5
    assert not provider.calls

    await asyncio.sleep(0.3)
    await mgr._on_judge_window_expired(GROUP_KEY, 0)
    assert GROUP_KEY in mgr._auto_tasks
    await mgr._auto_tasks[GROUP_KEY]
    assert session["ai_judge_count"] == 0
    assert context.sent == ["插一句"]


async def test_rescheduled_judge_window_keeps_newest_task(tmp_path):
    """延迟任务竞态：旧窗口任务被取消后按身份清理，不得移除新任务的登记。"""
    mgr, _, _, _ = make_manager(tmp_path)
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)

    mgr._schedule_judge_window(GROUP_KEY)
    first = mgr._judge_window_tasks[GROUP_KEY]
    mgr._schedule_judge_window(GROUP_KEY)
    second = mgr._judge_window_tasks[GROUP_KEY]
    assert second is not first

    await asyncio.sleep(0.02)  # 让旧任务的取消与 finally 执行
    assert mgr._judge_window_tasks.get(GROUP_KEY) is second

    await mgr.close()


# ---------------------------------------------------------------- 旧注册表条目


async def test_exact_mode_spares_legacy_entries(tmp_path):
    """exact 模式：旧键条目保留在注册表但绝不自动发送；canonical（键==umo）正常触发。"""
    registry_dir = tmp_path / "proactive"
    registry_dir.mkdir(parents=True)
    registry = {
        "legacy:old": {
            "umo": "inst1:GroupMessage:old",
            "timeout_enabled": True,
            "last_message_at": past_iso(90),
            "consecutive_proactive_count": 0,
        },
        "inst1:GroupMessage:new": {
            "umo": "inst1:GroupMessage:new",
            "timeout_enabled": True,
            "last_message_at": past_iso(90),
            "consecutive_proactive_count": 0,
        },
    }
    (registry_dir / "registry.json").write_text(
        json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    provider = ScriptedProvider(
        "prov", [SimpleNamespace(completion_text='{"message":"好久不见"}')]
    )
    messages = [{"role": "user", "message_id": "m1", "content": "Alice(u1)说：在吗"}]
    mgr, provider, _, context = make_manager(
        tmp_path,
        context_messages=messages,
        provider=provider,
        require_key_is_umo=True,
    )
    await mgr.initialize()  # enable_proactive=False：仅加载注册表

    legacy = mgr._sessions["legacy:old"]
    await mgr._timeout_tick(
        "legacy:old", legacy, timeout_min=30, probability=1.0, max_consecutive=0
    )
    assert not provider.calls
    assert not mgr._auto_tasks
    assert "legacy:old" in mgr._sessions  # 不删除旧状态

    current = mgr._sessions["inst1:GroupMessage:new"]
    await mgr._timeout_tick(
        "inst1:GroupMessage:new",
        current,
        timeout_min=30,
        probability=1.0,
        max_consecutive=0,
    )
    task = mgr._auto_tasks.pop("inst1:GroupMessage:new")
    await task
    assert context.sent == ["好久不见"]
    assert current["consecutive_proactive_count"] == 1


# ---------------------------------------------------------------- reset_session_activity


async def test_reset_session_activity_invalidates_and_keeps_flags(tmp_path):
    """会话重置：失效在途生成（锁外取消不等待）、清零计数、保留开关。"""
    started, release = asyncio.Event(), asyncio.Event()
    provider = ScriptedProvider(
        "prov",
        [SimpleNamespace(completion_text='{"message":"嗨"}')],
        gate=(started, release),
    )
    mgr, _, ctx, context = make_manager(tmp_path, provider=provider)
    session = mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    session["timeout_enabled"] = True
    session["round_enabled"] = True
    session["ai_judge_enabled"] = True
    session["round_count"] = 3
    session["ai_judge_count"] = 4
    session["ai_judge_cooldown_until"] = (
        datetime.now(SHANGHAI_TZ) + timedelta(seconds=300)
    ).isoformat()
    session["consecutive_proactive_count"] = 2

    assert mgr._spawn_auto(
        GROUP_KEY, mgr._send_proactive(GROUP_KEY, "r", expected_umo=GROUP_UMO)
    )
    auto_task = mgr._auto_tasks[GROUP_KEY]
    await asyncio.wait_for(started.wait(), 1)

    await mgr.reset_session_activity(GROUP_KEY)
    await asyncio.gather(auto_task, return_exceptions=True)

    assert auto_task.cancelled()
    assert not context.sent
    assert not ctx.saved
    assert session["round_count"] == 0
    assert session["ai_judge_count"] == 0
    assert session["ai_judge_cooldown_until"] == ""
    assert session["consecutive_proactive_count"] == 0
    # 开关保留
    assert session["timeout_enabled"] and session["round_enabled"]
    assert session["ai_judge_enabled"]
    assert GROUP_KEY not in mgr._auto_tasks
    release.set()


# ---------------------------------------------------------------- 派发检查与共享传输


async def test_busy_check_blocks_dispatch(tmp_path):
    """busy_check 为真（防抖缓冲待处理）时不派发生成。"""
    busy = {"flag": True}
    provider = ScriptedProvider(
        "prov", [SimpleNamespace(completion_text='{"message":"在吗"}')]
    )
    mgr, provider, _, context = make_manager(
        tmp_path, provider=provider, busy_check=lambda key: busy["flag"]
    )
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)

    assert not await mgr._send_proactive(GROUP_KEY, "r")
    assert not provider.calls
    assert not context.sent

    busy["flag"] = False
    assert await mgr._send_proactive(GROUP_KEY, "r")
    assert context.sent == ["在吗"]


async def test_send_chain_shared_transport_is_used(tmp_path):
    """提供 send_chain 时走共享传输（与主发送路径一致），不再直连 context。"""
    transport = ChainTransport()
    provider = ScriptedProvider(
        "prov", [SimpleNamespace(completion_text='{"message":"在吗"}')]
    )
    mgr, _, _, context = make_manager(tmp_path, provider=provider, send_chain=transport)
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)

    assert await mgr._send_proactive(GROUP_KEY, "r")

    assert transport.chains == [(GROUP_UMO, ["在吗"])]
    assert not context.sent


# ---------------------------------------------------------------- observed 门控与群聊判定


async def test_observed_gate_feeds_judge_counters(tmp_path):
    """AI 判断计数：仅 observed=True（已记录）的群聊消息累计；默认调用不累计。"""
    mgr, _, _, _ = make_manager(tmp_path, config={"proactive_ai_judge_interval": 1})
    session = mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    session["ai_judge_enabled"] = True

    await mgr.on_message(GROUP_KEY)
    assert session["ai_judge_count"] == 0
    assert GROUP_KEY not in mgr._judge_window_tasks

    await mgr.on_message(GROUP_KEY, observed=True)
    assert session["ai_judge_count"] == 1
    assert GROUP_KEY in mgr._judge_window_tasks

    await mgr.close()


async def test_friend_message_umo_is_not_group(tmp_path):
    """canonical UMO 群聊判定：FriendMessage 不按群聊计数/判定，生成用私聊后缀。"""
    key = "inst1:FriendMessage:u1"
    provider = ScriptedProvider(
        "prov", [SimpleNamespace(completion_text='{"message":"在的"}')]
    )
    mgr, provider, _, context = make_manager(tmp_path, provider=provider)
    session = mgr._get_or_create_session(key, umo=key)
    session["ai_judge_enabled"] = True

    await mgr.on_message(key, observed=True)
    assert session["ai_judge_count"] == 0
    assert key not in mgr._judge_window_tasks

    assert await mgr._send_proactive(key, "r")
    system_prompt = provider.calls[0]["system_prompt"]
    assert "NOT a response to their message" in system_prompt
    assert "GROUP chat" not in system_prompt


# ---------------------------------------------------------------- Provider 候选与上下文前缀


async def test_candidates_getter_falls_back_on_failure(tmp_path):
    """candidates_getter：主 Provider 故障时逐个回退，未发内容前允许切换。"""
    primary = ScriptedProvider("primary", [RuntimeError("primary down")])
    fallback = ScriptedProvider(
        "fallback", [SimpleNamespace(completion_text='{"message":"来自备用"}')]
    )
    messages = [{"role": "user", "message_id": "m1", "content": "Alice(u1)说：在吗"}]
    mgr, _, _, context = make_manager(
        tmp_path,
        context_messages=messages,
        candidates_getter=lambda umo: [primary, fallback],
    )
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)

    assert await mgr._send_proactive(GROUP_KEY, "r")
    assert len(primary.calls) == 1
    assert len(fallback.calls) == 1
    assert context.sent == ["来自备用"]


async def test_candidates_getter_all_failed_is_not_receipt(tmp_path):
    """全部候选失败：无回执、不发送、不存储。"""
    primary = ScriptedProvider("primary", [RuntimeError("down")])
    fallback = ScriptedProvider("fallback", [RuntimeError("down")])
    mgr, _, ctx, context = make_manager(
        tmp_path,
        context_messages=[{"role": "user", "message_id": "m1", "content": "hi"}],
        candidates_getter=lambda umo: [primary, fallback],
    )
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)

    assert not await mgr._send_proactive(GROUP_KEY, "r")
    assert not context.sent
    assert not ctx.saved


async def test_context_prefix_injected_into_system_prompt(tmp_path):
    """context_prefix（如群信息缓存）注入生成的 system prompt。"""
    provider = ScriptedProvider(
        "prov", [SimpleNamespace(completion_text='{"message":"在吗"}')]
    )
    mgr, provider, _, _ = make_manager(
        tmp_path, provider=provider, context_prefix=lambda key: "【群成员】Alice、Bob"
    )
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)

    assert await mgr._send_proactive(GROUP_KEY, "r")
    assert "【群成员】Alice、Bob" in provider.calls[0]["system_prompt"]


# ---------------------------------------------------------------- 轮数触发与诊断


async def test_round_trigger_spawns_single_auto_task(tmp_path):
    """轮数触发：计数满派发唯一自动任务，先持久化清零再生成发送。"""
    provider = ScriptedProvider(
        "prov", [SimpleNamespace(completion_text='{"message":"到点发言"}')]
    )
    mgr, _, _, context = make_manager(
        tmp_path, provider=provider, config={"proactive_round_interval": 2}
    )
    session = mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    session["round_enabled"] = True

    await mgr.on_message(GROUP_KEY)
    assert session["round_count"] == 1
    await mgr.on_message(GROUP_KEY)
    assert GROUP_KEY in mgr._auto_tasks
    await mgr._auto_tasks[GROUP_KEY]

    assert context.sent == ["到点发言"]
    assert session["round_count"] == 0


async def test_diagnostics_rows_record_outcome(tmp_path):
    """diagnostics：发送结果按状态记录（silent/sent），不影响发送路径。"""
    diag = ReplyDiagnostics()
    bad = ScriptedProvider("bad", [SimpleNamespace(completion_text="（决定保持安静）")])
    good = ScriptedProvider(
        "good", [SimpleNamespace(completion_text='{"message":"在吗"}')]
    )
    mgr, _, _, _ = make_manager(tmp_path, provider=bad, diagnostics=diag)
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)

    assert not await mgr._send_proactive(GROUP_KEY, "r")
    assert diag.recent(GROUP_KEY, GROUP_UMO)[0]["status"] == "silent"

    mgr2, _, _, _ = make_manager(tmp_path / "d2", provider=good, diagnostics=diag)
    mgr2._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    assert await mgr2._send_proactive(GROUP_KEY, "r")
    assert diag.recent(GROUP_KEY, GROUP_UMO)[0]["status"] == "sent"


# ---------------------------------------------------------------- 生命周期


async def test_close_cancels_all_background_tasks(tmp_path):
    """关闭：取消定时器/自动任务/监控并等待退出；关闭后不再派发。"""
    mgr, _, _, _ = make_manager(tmp_path)
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    mgr._running = True
    mgr._monitor_task = asyncio.create_task(mgr._timeout_monitor())
    mgr._schedule_judge_window(GROUP_KEY)
    mgr._schedule_cooldown_wakeup(GROUP_KEY, 60)
    mgr._spawn_auto(GROUP_KEY, asyncio.sleep(5))
    await asyncio.sleep(0.01)

    await mgr.close()

    assert mgr._judge_window_tasks == {}
    assert mgr._cooldown_wakeup_tasks == {}
    assert mgr._auto_tasks == {}
    assert mgr._monitor_task.done()
    assert mgr._spawn_auto(GROUP_KEY, asyncio.sleep(0)) is False


# ---------------------------------------------------------------- 分离的旁观通知


async def test_on_observed_message_counts_judge_only(tmp_path):
    """on_observed_message 仅累计判断计数：不动时间戳/代际/轮数/连续计数。"""
    mgr, _, _, _ = make_manager(tmp_path, config={"proactive_ai_judge_interval": 1})
    session = mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    session["ai_judge_enabled"] = True
    session["round_enabled"] = True
    session["consecutive_proactive_count"] = 2
    session["round_count"] = 1
    before_ts = session["last_message_at"]
    before_gen = mgr._notification_generation_start(GROUP_KEY)

    try:
        await mgr.on_observed_message(GROUP_KEY)

        assert session["ai_judge_count"] == 1
        assert GROUP_KEY in mgr._judge_window_tasks
        # 仅计数：无活动副作用
        assert session["last_message_at"] == before_ts
        assert mgr._notification_generation_start(GROUP_KEY) == before_gen
        assert session["round_count"] == 1
        assert session["consecutive_proactive_count"] == 2
    finally:
        await mgr.close()


async def test_observed_delegation_matches_split_calls(tmp_path):
    """on_message(observed=True) 与「先 on_message(observed=False) 再
    on_observed_message」等价：活动一次、判断计数一次，无重复通知。"""
    config = {"proactive_ai_judge_interval": 1, "proactive_round_interval": 5}

    mgr_a, _, _, _ = make_manager(tmp_path, config=config)
    sa = mgr_a._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    sa["ai_judge_enabled"] = True
    sa["round_enabled"] = True
    await mgr_a.on_message(GROUP_KEY, observed=True)
    gen_a = mgr_a._notification_generation_start(GROUP_KEY)
    judge_a, ts_a, round_a = (
        sa["ai_judge_count"],
        sa["last_message_at"],
        sa["round_count"],
    )
    await mgr_a.close()

    mgr_b, _, _, _ = make_manager(tmp_path / "b", config=config)
    sb = mgr_b._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    sb["ai_judge_enabled"] = True
    sb["round_enabled"] = True
    # 生产推荐的分离调用：记录前活动通知 + 持久化后旁观通知
    await mgr_b.on_message(GROUP_KEY, observed=False)
    await mgr_b.on_observed_message(GROUP_KEY)
    gen_b = mgr_b._notification_generation_start(GROUP_KEY)

    assert sb["ai_judge_count"] == judge_a == 1
    assert gen_b == gen_a >= 1
    assert sb["round_count"] == round_a == 1
    assert bool(sb["last_message_at"]) and bool(ts_a)
    # 判断窗口各挂一个任务
    assert GROUP_KEY in mgr_b._judge_window_tasks
    await mgr_b.close()


async def test_failed_rule_write_restores_persisted_setting(tmp_path, monkeypatch):
    mgr, _, _, _ = make_manager(tmp_path)
    entry = mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    await mgr.set_round_enabled(GROUP_KEY, True)
    entry["round_count"] = 3
    persisted = mgr._registry_path.read_text("utf-8")

    def fail(_text):
        raise OSError("write failed")

    monkeypatch.setattr(mgr, "_write_registry", fail)
    with pytest.raises(OSError):
        await mgr.set_round_enabled(GROUP_KEY, False)
    assert entry["round_enabled"] is True and entry["round_count"] == 3
    assert mgr._registry_path.read_text("utf-8") == persisted


async def test_disabling_round_rule_while_model_is_running_prevents_send(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()
    provider = ScriptedProvider(
        "stub",
        [SimpleNamespace(completion_text='{"message":"old"}')],
        gate=(started, release),
    )
    mgr, _, ctx, transport = make_manager(
        tmp_path, provider=provider, config={"proactive_round_interval": 1}
    )
    mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    await mgr.set_round_enabled(GROUP_KEY, True)
    await mgr.on_message(GROUP_KEY)
    task = mgr._auto_tasks[GROUP_KEY]
    await asyncio.wait_for(started.wait(), 1)
    await mgr.set_round_enabled(GROUP_KEY, False)
    release.set()
    await asyncio.wait_for(task, 1)
    assert not transport.sent and not ctx.saved


async def test_round_trigger_noop_does_not_reset_counter(tmp_path):
    provider = ScriptedProvider(
        "quiet", [SimpleNamespace(completion_text='{"message":null}')]
    )
    mgr, _, ctx, transport = make_manager(
        tmp_path, provider=provider, config={"proactive_round_interval": 2}
    )
    entry = mgr._get_or_create_session(GROUP_KEY, umo=GROUP_UMO)
    await mgr.set_round_enabled(GROUP_KEY, True)
    await mgr.on_message(GROUP_KEY)
    await mgr.on_message(GROUP_KEY)
    await mgr._auto_tasks[GROUP_KEY]
    assert entry["round_count"] == 2
    assert not transport.sent and not ctx.saved
