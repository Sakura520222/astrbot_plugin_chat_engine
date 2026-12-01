"""Web 层契约一致性：有界预览、会话清理/恢复、配置校验与主动回复开关。

依赖真实 AstrBot Web API（完整测试环境中可用）；与 test_utility_web.py 相同，
通过 importorskip 在缺少框架的环境中跳过，保持 conftest 仅注入 logger 桩的约定。
插件管理器（prepare_history_for_model、记忆/主动回复管理器）按约定契约打桩。
"""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip(
    "astrbot.api.web",
    reason="AstrBot Web API is required for web consistency tests",
)

from astrbot_plugin_chat_engine.db.engine import ChatEngineDB  # noqa: E402
from astrbot_plugin_chat_engine.memory.errors import (  # noqa: E402
    MemoryCapacityError,
    MemoryOperationError,
    MemoryStoreUnavailableError,
    MemoryValidationError,
)
from astrbot_plugin_chat_engine.web import api as web_api_module  # noqa: E402
from astrbot_plugin_chat_engine.web.api import (  # noqa: E402
    _PREVIEW_MAX_MESSAGES,
    _PREVIEW_MAX_TEXT_CHARS,
    ChatWebAPI,
)

KEY = "telegram-A:GroupMessage:room/话题#5"
UMO = "telegram-A:GroupMessage:room/话题#5"

_UNSET = object()


@pytest.fixture
async def database(tmp_path):
    db = ChatEngineDB(f"sqlite+aiosqlite:///{(tmp_path / 'chat-engine.db').as_posix()}")
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


class FakeConfig(dict):
    """带持久化计数的配置替身：save_config 失败可注入。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.save_calls = 0
        self.save_error = None

    def save_config(self):
        if self.save_error is not None:
            raise self.save_error
        self.save_calls += 1


def make_api(**attrs):
    return ChatWebAPI(SimpleNamespace(**attrs))


def set_request(monkeypatch, payload=_UNSET, query=None):
    async def _json(*, default=None):
        return default if payload is _UNSET else payload

    monkeypatch.setattr(
        web_api_module, "request", SimpleNamespace(json=_json, query=query or {})
    )


def _stats(**overrides):
    base = {
        "changed": False,
        "fixed_image_blocks": 0,
        "fixed_audio_blocks": 0,
        "fixed_tool_messages": 0,
        "removed_tool_calls": 0,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def make_preview_api(
    *,
    raw_rows,
    prepared,
    stats,
    providers,
    modalities,
    tool_set,
    origins=(),
    group_cache=None,
):
    provider = SimpleNamespace(meta=lambda: SimpleNamespace(id="prov-main"))
    if providers is not None and providers:
        providers = [provider if p is None else p for p in providers]
    prepare = AsyncMock(return_value=(prepared, stats))
    build_tools = AsyncMock(return_value=tool_set)
    plugin = SimpleNamespace(
        context_mgr=SimpleNamespace(
            repo=SimpleNamespace(get_context=AsyncMock(return_value=raw_rows)),
            get_modalities=AsyncMock(return_value=modalities),
        ),
        _get_chat_providers_with_fallback=lambda umo: providers or [],
        prepare_history_for_model=prepare,
        build_chat_tools=build_tools,
        persona_mgr=SimpleNamespace(
            get_system_prompt=AsyncMock(return_value="persona rules")
        ),
        db=SimpleNamespace(
            utility_repo=SimpleNamespace(origins=AsyncMock(return_value=set(origins)))
        ),
        diagnostics=SimpleNamespace(origins=lambda key: set()),
    )
    if group_cache is not None:
        plugin._group_info_cache = group_cache
    return ChatWebAPI(plugin), provider, prepare, build_tools


# --- llm_preview：有界与脱敏 ---


async def test_llm_preview_is_bounded_and_redacted(monkeypatch):
    raw_rows = [{"role": "user", "content": [{"type": "image_ref", "image_id": 7}]}]
    prepared = [
        {"role": "user", "content": "x" * 3000},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "ok"},
                {"type": "image_ref", "image_id": 7},
            ],
            "tool_calls": [{"function": {"name": "search", "arguments": '{"q":1}'}}],
        },
    ]
    stats = _stats(
        changed=True,
        fixed_image_blocks=1,
        fixed_audio_blocks=2,
        fixed_tool_messages=3,
        removed_tool_calls=4,
    )
    api, provider, prepare, build_tools = make_preview_api(
        raw_rows=raw_rows,
        prepared=prepared,
        stats=stats,
        providers=[None],
        modalities=["text", "tool_use"],
        tool_set=SimpleNamespace(names=lambda: ["b", "a"], empty=lambda: False),
        origins={UMO},
    )
    set_request(monkeypatch, query={"umo": UMO})

    result = await api.llm_preview(KEY)

    prepare.assert_awaited_once_with(raw_rows, provider, preview=True)
    build_tools.assert_awaited_once_with()
    assert result["umo"] == UMO
    assert result["provider"] == "prov-main"
    assert result["tools"] == ["a", "b"]
    assert result["tool_count"] == 2
    assert result["filter_summary"] == {
        "fixed_image_blocks": 1,
        "fixed_audio_blocks": 2,
        "fixed_tool_messages": 3,
        "removed_tool_calls": 4,
    }
    assert result["estimated_tokens"] > 0
    assert result["preview_limits"]["max_text_chars"] == _PREVIEW_MAX_TEXT_CHARS

    contexts = result["contexts"]
    assert len(contexts) == 2
    truncated = contexts[0]["content"]
    assert truncated.startswith("x")
    assert "预览截断" in truncated and len(truncated) < 3000
    assert contexts[1]["content"][1] == {"type": "image", "redacted": True}
    assert contexts[1]["tool_calls"] == [{"function": {"name": "search"}}]

    payload = json.dumps(result, ensure_ascii=False)
    assert "image_id" not in payload
    assert "arguments" not in payload


async def test_llm_preview_caps_message_count(monkeypatch):
    prepared = [{"role": "user", "content": str(index)} for index in range(130)]
    api, _, prepare, _ = make_preview_api(
        raw_rows=[],
        prepared=prepared,
        stats=_stats(),
        providers=[],
        modalities=["text"],
        tool_set=None,
    )
    set_request(monkeypatch)

    result = await api.llm_preview(KEY)

    assert prepare.await_count == 1
    assert result["context_count"] == 130
    assert result["preview_messages"] == _PREVIEW_MAX_MESSAGES
    assert result["omitted_messages"] == 130 - _PREVIEW_MAX_MESSAGES
    assert result["contexts"][0]["content"] == str(130 - _PREVIEW_MAX_MESSAGES)
    assert result["filter_summary"] is None
    assert result["tools"] == []


async def test_llm_preview_lists_tools_only_for_tool_use_providers(monkeypatch):
    tool_set = SimpleNamespace(names=lambda: ["t"], empty=lambda: False)

    api, _, _, build_tools = make_preview_api(
        raw_rows=[],
        prepared=[],
        stats=_stats(),
        providers=[],
        modalities=["text"],
        tool_set=tool_set,
    )
    set_request(monkeypatch)
    result = await api.llm_preview(KEY)
    assert result["tools"] == []
    build_tools.assert_not_awaited()

    api, _, _, build_tools = make_preview_api(
        raw_rows=[],
        prepared=[],
        stats=_stats(),
        providers=[None],
        modalities=["text", "tool_use"],
        tool_set=None,
    )
    set_request(monkeypatch)
    result = await api.llm_preview(KEY)
    assert result["tools"] == []
    build_tools.assert_awaited_once_with()


async def test_llm_preview_shows_cached_group_identity(monkeypatch):
    cache = {
        KEY: (time.time(), "测试群", "群昵称", False),
        "telegram-B:GroupMessage:stale": (time.time() - 301, "过期群", "", False),
        "telegram-C:GroupMessage:fallback": (time.time(), "兜底群", "", True),
    }
    api, _, _, _ = make_preview_api(
        raw_rows=[],
        prepared=[],
        stats=_stats(),
        providers=[],
        modalities=["text"],
        tool_set=None,
        group_cache=cache,
    )
    set_request(monkeypatch)

    result = await api.llm_preview(KEY)

    assert result["environment"] == "群名: 测试群；你在群里的昵称: 群昵称"
    assert "过期群" not in json.dumps(result, ensure_ascii=False)
    assert "兜底群" not in json.dumps(result, ensure_ascii=False)


# --- 会话清理 / 删除 / 归档恢复：委托与异常映射 ---


async def test_clear_and_delete_delegate_without_scope_override():
    ctx = SimpleNamespace(clear_session_state=AsyncMock(return_value=5))
    api = make_api(context_mgr=ctx)

    assert await api.clear_session(KEY) == {"ok": True, "cleared_messages": 5}
    ctx.clear_session_state.assert_awaited_once_with(KEY)

    deleting = SimpleNamespace(clear_session_state=AsyncMock(return_value=-1))
    api = make_api(context_mgr=deleting)
    response = await api.delete_session(KEY)
    assert response.status_code == 404
    deleting.clear_session_state.assert_awaited_once_with(KEY, delete=True)

    deleted = SimpleNamespace(clear_session_state=AsyncMock(return_value=0))
    api = make_api(context_mgr=deleted)
    assert await api.delete_session(KEY) == {"ok": True}


async def test_clear_session_state_scopes_digest_by_canonical_key(database):
    from astrbot_plugin_chat_engine.context.manager import ChatContextManager

    canonical = "wap:GroupMessage:room-1"
    legacy = "qq:legacy-group"
    mgr = ChatContextManager(
        session_repo=database.session_repo,
        persona_repo=database.persona_repo,
        config={"compression_mode": "turn_limit"},
    )
    mgr.utility_repo = database.utility_repo

    for key in (canonical, legacy):
        await database.utility_repo.set_policy(
            key,
            key,
            persona_id=None,
            quiet_start="",
            quiet_end="",
            digest_enabled=True,
            reply_instructions="",
        )
        await database.utility_repo.record_digest(key, "m-1", "hello")
        await database.session_repo.save_context(
            key, [{"role": "user", "content": "hi"}]
        )

    assert await mgr.clear_session_state(canonical) == 1
    assert await database.utility_repo.digest_sources(canonical, 10) == []

    # 旧格式 key 无法安全推断来源：上下文清空，摘要保持原样
    assert await mgr.clear_session_state(legacy) == 1
    assert len(await database.utility_repo.digest_sources(legacy, 10)) == 1

    assert await mgr.clear_session_state(canonical, delete=True) == 0
    assert await mgr.clear_session_state(canonical, delete=True) == -1


@pytest.mark.parametrize(
    ("raised", "status"),
    [
        (ValueError("corrupt archive"), 422),
        (LookupError("missing archive"), 404),
        (PermissionError("other session"), 403),
    ],
)
async def test_restore_archive_maps_manager_errors(raised, status):
    ctx = SimpleNamespace(restore_session_archive=AsyncMock(side_effect=raised))
    api = make_api(context_mgr=ctx)

    response = await api.restore_archive(KEY, "12")

    assert response.status_code == status
    assert json.loads(response.body)["status"] == "error"


async def test_restore_archive_success_and_bad_id():
    ctx = SimpleNamespace(restore_session_archive=AsyncMock(return_value="早上的话题"))
    api = make_api(context_mgr=ctx)
    assert await api.restore_archive(KEY, "12") == {"ok": True, "title": "早上的话题"}
    ctx.restore_session_archive.assert_awaited_once_with(KEY, 12)

    response = await api.restore_archive(KEY, "abc")
    assert response.status_code == 400
    assert ctx.restore_session_archive.await_count == 1


# --- 配置保存：类型 / 枚举校验、bool 对等、持久化失败回滚、按需重载 ---


@pytest.mark.parametrize(
    "payload",
    [
        {"compression_mode": "bogus"},
        {"require_at_in_group": 1},
        {"require_at_in_group": "true"},
        {"max_turns": True},
        {"max_turns": "5"},
        {"max_turns": -1},
        {"token_threshold_ratio": 1.5},
        {"token_threshold_ratio": "0.8"},
        {"image_gen_size": "4096x4096"},
        {"image_gen_timeout": 1.5},
        {"user_id_format": 5},
    ],
)
async def test_update_config_rejects_invalid_values(monkeypatch, payload):
    config = FakeConfig(compression_mode="turn_limit", max_turns=20)
    api = make_api(
        config=config,
        context_mgr=SimpleNamespace(reload_compressor=Mock()),
        debouncer=None,
    )
    set_request(monkeypatch, payload=payload)

    response = await api.update_config()

    assert response.status_code == 400
    assert json.loads(response.body)["status"] == "error"
    assert config.save_calls == 0
    assert config["max_turns"] == 20
    assert "token_threshold_ratio" not in config


async def test_update_config_validates_and_persists(monkeypatch):
    config = FakeConfig(
        compression_mode="turn_limit",
        mysql_url="mysql://old",
        token_threshold_ratio=0.8,
    )
    reload = Mock()
    api = make_api(
        config=config,
        context_mgr=SimpleNamespace(reload_compressor=reload),
        debouncer=None,
    )
    set_request(
        monkeypatch,
        payload={
            "compression_mode": "token",
            "max_turns": 30,
            "token_threshold_ratio": 1,
            "require_at_in_group": True,
            "mysql_url": "  ",
        },
    )

    assert await api.update_config() == {"ok": True}
    assert config.save_calls == 1
    assert config["compression_mode"] == "token"
    assert config["max_turns"] == 30
    assert config["token_threshold_ratio"] == 1.0
    assert config["require_at_in_group"] is True
    assert config["mysql_url"] == "mysql://old"
    reload.assert_called_once()


async def test_update_config_rolls_back_when_persistence_fails(monkeypatch):
    config = FakeConfig(max_turns=20)
    config.save_error = RuntimeError("disk full")
    api = make_api(
        config=config,
        context_mgr=SimpleNamespace(reload_compressor=Mock()),
        debouncer=None,
    )
    set_request(monkeypatch, payload={"max_turns": 99})

    response = await api.update_config()

    assert response.status_code == 500
    assert json.loads(response.body)["status"] == "error"
    assert config["max_turns"] == 20


async def test_update_config_reloads_only_affected_components(monkeypatch):
    config = FakeConfig(user_id_format="{NAME}", enable_message_debounce=False)
    reload = Mock()
    api = make_api(
        config=config,
        context_mgr=SimpleNamespace(reload_compressor=reload),
        debouncer=None,
    )

    set_request(monkeypatch, payload={"user_id_format": "{ID}"})
    assert await api.update_config() == {"ok": True}
    reload.assert_not_called()

    set_request(monkeypatch, payload={"debounce_window_ms": 300})
    assert await api.update_config() == {"ok": True}
    reload.assert_not_called()
    assert api.plugin.debouncer is None


async def test_get_config_keeps_bool_and_secret_parity():
    config = FakeConfig(require_at_in_group=True, image_gen_api_key="secret")
    api = make_api(config=config)

    saved = await api.get_config()

    assert saved["require_at_in_group"] is True
    assert saved["image_gen_api_key"] == ""
    assert saved["image_gen_api_key_set"] is True


# --- 记忆 API：管理器类型化异常映射与真实失败 ---


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (MemoryValidationError("invalid content"), 400),
        (MemoryCapacityError("memory full"), 409),
        (MemoryStoreUnavailableError("no embedding"), 503),
        (MemoryOperationError("io failure"), 500),
    ],
)
async def test_add_memory_maps_typed_manager_errors(monkeypatch, error, status):
    mgr = SimpleNamespace(save_memory=AsyncMock(side_effect=error))
    api = make_api(memory_mgr=mgr)
    set_request(monkeypatch, payload={"content": "remember this"})

    response = await api.add_long_term_memory(KEY)

    assert response.status_code == status
    mgr.save_memory.assert_awaited_once_with(
        KEY, "remember this", "long_term", source="manual", pinned=False
    )


async def test_update_memory_reports_missing_record(monkeypatch):
    mgr = SimpleNamespace(update_memory=AsyncMock(return_value=False))
    api = make_api(memory_mgr=mgr)
    set_request(monkeypatch, payload={"content": "changed"})

    response = await api.update_short_term_memory(KEY, "abc123")

    assert response.status_code == 404
    assert json.loads(response.body)["status"] == "error"


async def test_update_memory_accepts_manager_success(monkeypatch):
    mgr = SimpleNamespace(update_memory=AsyncMock(return_value=True))
    api = make_api(memory_mgr=mgr)
    set_request(monkeypatch, payload={"content": "changed"})

    assert await api.update_long_term_memory(KEY, "abc123") == {"ok": True}


# --- 主动回复：运行态感知与 canonical key+UMO 开关 ---


def make_proactive_api(mgr, config=None):
    if isinstance(mgr, SimpleNamespace) and not hasattr(mgr, "get_session_settings"):
        mgr.get_session_settings = lambda key: {}
    if isinstance(mgr, SimpleNamespace) and not hasattr(mgr, "register_session"):
        mgr.register_session = AsyncMock()
    return make_api(
        proactive_mgr=mgr,
        config=config or FakeConfig(enable_proactive=True),
        db=SimpleNamespace(
            utility_repo=SimpleNamespace(
                origins=AsyncMock(
                    side_effect=lambda key: {UMO} if key == KEY else set()
                )
            )
        ),
        diagnostics=SimpleNamespace(origins=lambda key: set()),
    )


def toggle_manager(*, registered=False, running=True):
    settings = {"umo": KEY, "timeout_enabled": False} if registered else {}
    return SimpleNamespace(
        set_timeout_enabled=AsyncMock(),
        set_round_enabled=AsyncMock(),
        set_ai_judge_enabled=AsyncMock(),
        register_session=AsyncMock(),
        get_session_settings=lambda key: settings,
        _running=running,
    )


async def test_list_proactive_sessions_reports_runtime_flag(monkeypatch):
    set_request(monkeypatch)

    assert await make_api().list_proactive_sessions() == {
        "enabled": False,
        "sessions": [],
    }

    running = SimpleNamespace(
        _running=True, list_sessions=AsyncMock(return_value=[{"session_key": KEY}])
    )
    result = await make_proactive_api(running).list_proactive_sessions()
    assert result == {"enabled": True, "sessions": [{"session_key": KEY}]}

    # 配置开着但运行态未启动 → 以运行态为准
    stopped = SimpleNamespace(_running=False, list_sessions=AsyncMock(return_value=[]))
    result = await make_proactive_api(stopped).list_proactive_sessions()
    assert result == {"enabled": False, "sessions": []}

    # 无运行标志的旧管理器 → 回退到配置开关
    legacy = SimpleNamespace(list_sessions=AsyncMock(return_value=[]))
    result = await make_proactive_api(legacy).list_proactive_sessions()
    assert result == {"enabled": True, "sessions": []}


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"enabled": 1, "umo": UMO},
        {"enabled": "true", "umo": UMO},
        {"enabled": True},
        {"enabled": True, "umo": "unknown:GroupMessage:room"},
    ],
)
async def test_proactive_toggle_requires_bool_and_canonical_umo(monkeypatch, payload):
    mgr = toggle_manager()
    api = make_proactive_api(mgr)
    set_request(monkeypatch, payload=payload)

    response = await api.set_proactive_timeout(KEY)

    assert response.status_code == 400
    mgr.set_timeout_enabled.assert_not_awaited()
    mgr.register_session.assert_not_awaited()


async def test_proactive_toggle_rejects_non_runtime_manager(monkeypatch):
    mgr = toggle_manager(running=False)
    api = make_proactive_api(mgr)
    set_request(monkeypatch, payload={"enabled": True, "umo": UMO})

    response = await api.set_proactive_timeout(KEY)

    assert response.status_code == 400
    mgr.set_timeout_enabled.assert_not_awaited()
    mgr.register_session.assert_not_awaited()


@pytest.mark.parametrize(
    ("handler", "setter"),
    [
        ("set_proactive_timeout", "set_timeout_enabled"),
        ("set_proactive_round", "set_round_enabled"),
        ("set_proactive_ai_judge", "set_ai_judge_enabled"),
    ],
)
async def test_proactive_toggle_registers_unregistered_canonical_session(
    monkeypatch, handler, setter
):
    mgr = toggle_manager()
    api = make_proactive_api(mgr)
    set_request(monkeypatch, payload={"enabled": True, "umo": UMO})

    assert await getattr(api, handler)(KEY) == {"ok": True}
    mgr.register_session.assert_awaited_once_with(KEY, UMO)
    getattr(mgr, setter).assert_awaited_once_with(KEY, True)


async def test_proactive_toggle_keeps_existing_registration(monkeypatch):
    mgr = toggle_manager(registered=True)
    api = make_proactive_api(mgr)
    set_request(monkeypatch, payload={"enabled": False, "umo": UMO})

    assert await api.set_proactive_round(KEY) == {"ok": True}
    mgr.register_session.assert_not_awaited()  # 重登记会重置超时计时
    mgr.set_round_enabled.assert_awaited_once_with(KEY, False)


@pytest.mark.parametrize(
    ("legacy_key", "umo"),
    [
        ("qq:legacy-group", "qq:GroupMessage:g1"),  # 旧键选择新来源 → 拒绝
        ("qq:legacy-group", "qq:legacy-group"),  # 旧键自身当作来源 → 拒绝
        ("tg:private:123", "tg:private:123"),  # 非消息类型段 → 拒绝
    ],
)
async def test_proactive_toggle_rejects_legacy_keys(monkeypatch, legacy_key, umo):
    mgr = toggle_manager()
    api = make_proactive_api(mgr)
    set_request(monkeypatch, payload={"enabled": True, "umo": umo})

    response = await api.set_proactive_timeout(legacy_key)

    assert response.status_code == 400
    mgr.set_timeout_enabled.assert_not_awaited()
    mgr.register_session.assert_not_awaited()


async def test_tool_list_keeps_saved_preference_separate_from_effective_state():
    api = make_api(
        tool_mgr=SimpleNamespace(
            get_all_tools_info=AsyncMock(
                return_value=[
                    {"name": "active", "enabled": True},
                    {"name": "feature_not_running", "enabled": True},
                    {"name": "disabled", "enabled": False},
                ]
            )
        ),
        build_chat_tools=AsyncMock(
            return_value=SimpleNamespace(names=lambda: ["active"])
        ),
    )
    result = await api.list_tools()
    assert [(row["enabled"], row["effective"]) for row in result["tools"]] == [
        (True, True),
        (True, False),
        (False, False),
    ]


async def test_proactive_requires_observed_origin_and_group_for_round(monkeypatch):
    mgr = toggle_manager()
    api = make_proactive_api(mgr)
    private = "qq-A:FriendMessage:user"
    api.plugin.db.utility_repo.origins.side_effect = lambda key: (
        {private} if key == private else set()
    )
    set_request(monkeypatch, payload={"enabled": True, "umo": UMO})
    assert (await api.set_proactive_timeout(KEY)).status_code == 400
    set_request(monkeypatch, payload={"enabled": True, "umo": private})
    assert (await api.set_proactive_round(private)).status_code == 400
    mgr.register_session.assert_not_awaited()
    mgr.set_timeout_enabled.assert_not_awaited()
    mgr.set_round_enabled.assert_not_awaited()
