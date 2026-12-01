"""Web API coverage for scoped policies, reminders, and keyed routes."""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip(
    "astrbot.api.web",
    reason="AstrBot Web API is required for utility route tests",
)

from astrbot_plugin_chat_engine.db.engine import ChatEngineDB
from astrbot_plugin_chat_engine.web import api as web_api_module
from astrbot_plugin_chat_engine.web.api import (
    ChatWebAPI,
    _keyed_route_handler,
    register_web_api_routes,
)

from astrbot.api import AstrBotConfig
from astrbot.api.web import PluginMultiDict

SESSION_KEY = "telegram-A:GroupMessage:room/话题#5"
OTHER_SESSION_KEY = "telegram-B:GroupMessage:room/话题#6"
UMO = "telegram-A:GroupMessage:room/话题#5"
OTHER_UMO = "telegram-B:GroupMessage:room/话题#6"
THIRD_UMO = "telegram-C:GroupMessage:room/话题#7"
NOW = datetime(2026, 11, 29, 12)


class _Diagnostics:
    def __init__(self, origins=None):
        self._origins = origins or {}

    def origins(self, key):
        return set(self._origins.get(key, ()))


class _WebContext:
    def __init__(self):
        self.routes = {}

    def register_web_api(self, path, handler, methods, description):
        self.routes[path] = handler


@pytest.fixture
async def database(tmp_path):
    db = ChatEngineDB(f"sqlite+aiosqlite:///{(tmp_path / 'chat-engine.db').as_posix()}")
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture
def make_api(database):
    def factory(origins=None):
        plugin = SimpleNamespace(
            db=database,
            diagnostics=_Diagnostics(origins),
        )
        return ChatWebAPI(plugin)

    return factory


@pytest.fixture
def set_request_json(monkeypatch):
    def set_payload(payload):
        async def json(*, default=None):
            return payload

        monkeypatch.setattr(web_api_module, "request", SimpleNamespace(json=json))

    return set_payload


def _response_json(response):
    return json.loads(response.body.decode("utf-8"))


async def test_mysql_url_is_write_only_and_blank_updates_keep_it(
    tmp_path, set_request_json
):
    config_path = tmp_path / "config.json"
    config = AstrBotConfig(str(config_path), default_config={"mysql_url": ""})
    api = ChatWebAPI(
        SimpleNamespace(
            config=config,
            context_mgr=SimpleNamespace(reload_compressor=lambda: None),
            debouncer=None,
        )
    )
    assert (await api.get_config())["mysql_url_set"] is False

    url = "mysql+aiomysql://test:fake-password@localhost/test_db"
    set_request_json({"mysql_url": url})
    assert await api.update_config() == {"ok": True}
    saved = await api.get_config()
    assert saved["mysql_url"] == ""
    assert saved["mysql_url_set"] is True

    for blank in ("", " \t"):
        set_request_json({"mysql_url": blank})
        assert await api.update_config() == {"ok": True}
        assert config["mysql_url"] == url
    persisted = json.loads(config_path.read_text(encoding="utf-8-sig"))
    assert persisted["mysql_url"] == url


async def test_list_sessions_caps_page_size(make_api, monkeypatch):
    api = make_api()
    list_sessions = AsyncMock(return_value=([], 300))
    api.plugin.context_mgr = SimpleNamespace(
        repo=SimpleNamespace(list_sessions=list_sessions)
    )
    query = PluginMultiDict([("page", "2"), ("page_size", "1000")])
    monkeypatch.setattr(web_api_module, "request", SimpleNamespace(query=query))

    assert await api.list_sessions() == {
        "sessions": [],
        "total": 300,
        "page": 2,
        "page_size": 200,
    }
    list_sessions.assert_awaited_once_with(2, 200, query="", kind="")


async def test_observed_origins_keep_session_editable_after_restart(
    database, set_request_json, monkeypatch
):
    key = "telegram:room"
    await database.utility_repo.remember_origin(key, UMO)
    await database.utility_repo.remember_origin(key, OTHER_UMO)
    await database.utility_repo.remember_origin(key, UMO)
    await database.utility_repo.remember_origin(OTHER_SESSION_KEY, THIRD_UMO)
    await database.close()

    restarted = ChatEngineDB(database.db_url)
    try:
        await restarted.initialize()
        api = ChatWebAPI(SimpleNamespace(db=restarted, diagnostics=_Diagnostics()))
        monkeypatch.setattr(web_api_module, "request", SimpleNamespace(query={}))

        assert await api.get_utility(key) == {"origins": [UMO, OTHER_UMO], "umo": ""}
        assert await api.get_utility("telegram:unobserved") == {
            "origins": [],
            "umo": "",
        }

        set_request_json({"umo": THIRD_UMO})
        assert (await api.update_policy(key)).status_code == 400

        set_request_json({"umo": UMO, "quiet_start": "23:00", "quiet_end": "06:00"})
        assert await api.update_policy(key) == {"ok": True}
        policy = await restarted.utility_repo.get_policy(UMO)
        assert (policy.session_key, policy.quiet_start, policy.quiet_end) == (
            key,
            "23:00",
            "06:00",
        )
        assert await restarted.utility_repo.get_policy(OTHER_UMO) is None
    finally:
        await restarted.close()


async def test_existing_proactive_registration_can_identify_origin(
    make_api, set_request_json
):
    api = make_api()
    api.plugin.proactive_mgr = SimpleNamespace(
        get_session_settings=lambda key: {"umo": UMO} if key == SESSION_KEY else {}
    )
    set_request_json({"umo": UMO, "reply_instructions": "Keep it brief."})

    assert (await api.update_policy(OTHER_SESSION_KEY)).status_code == 400
    assert await api.update_policy(SESSION_KEY) == {"ok": True}


async def test_update_policy_persists_exact_umo_without_changing_other_scope(
    database, make_api, set_request_json
):
    await database.utility_repo.set_policy(
        OTHER_SESSION_KEY,
        OTHER_UMO,
        persona_id=None,
        quiet_start="20:00",
        quiet_end="21:00",
        digest_enabled=False,
        reply_instructions="Keep existing rule.",
    )
    api = make_api({SESSION_KEY: {UMO}})
    set_request_json(
        {
            "umo": UMO,
            "quiet_start": "23:00",
            "quiet_end": "06:00",
            "digest_enabled": True,
            "reply_instructions": "  Keep it brief.  ",
        }
    )

    assert await api.update_policy(SESSION_KEY) == {"ok": True}

    policy = await database.utility_repo.get_policy(UMO)
    assert policy.session_key == SESSION_KEY
    assert policy.quiet_start == "23:00"
    assert policy.quiet_end == "06:00"
    assert policy.digest_enabled is True
    assert policy.reply_instructions == "Keep it brief."

    other_policy = await database.utility_repo.get_policy(OTHER_UMO)
    assert other_policy.session_key == OTHER_SESSION_KEY
    assert other_policy.reply_instructions == "Keep existing rule."
    assert await database.utility_repo.origins(SESSION_KEY) == {UMO}
    assert await database.utility_repo.origins(OTHER_SESSION_KEY) == {OTHER_UMO}


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"umo": "unrecognized:GroupMessage:room"},
        {"umo": UMO, "quiet_start": "24:00", "quiet_end": "06:00"},
        {"umo": UMO, "quiet_start": "22:00"},
        {"umo": UMO, "persona_id": True},
        {"umo": UMO, "digest_enabled": 1},
    ],
)
async def test_update_policy_rejects_invalid_settings(
    database, make_api, set_request_json, payload
):
    api = make_api({SESSION_KEY: {UMO}})
    set_request_json(payload)

    response = await api.update_policy(SESSION_KEY)

    assert response.status_code == 400
    assert _response_json(response)["status"] == "error"
    assert await database.utility_repo.get_policy(UMO) is None


async def test_cancel_reminder_is_scoped_by_session_key_and_umo(
    database, make_api, set_request_json
):
    target_id = await database.utility_repo.create_reminder(
        SESSION_KEY, UMO, "cancel me", NOW
    )
    other_umo_id = await database.utility_repo.create_reminder(
        SESSION_KEY, OTHER_UMO, "keep this scoped reminder", NOW
    )
    other_session_id = await database.utility_repo.create_reminder(
        OTHER_SESSION_KEY, THIRD_UMO, "keep this other session", NOW
    )
    api = make_api()

    set_request_json({"umo": OTHER_UMO})
    wrong_umo_response = await api.cancel_reminder(SESSION_KEY, target_id)
    assert wrong_umo_response.status_code == 409

    set_request_json({"umo": THIRD_UMO})
    wrong_session_response = await api.cancel_reminder(SESSION_KEY, other_session_id)
    assert wrong_session_response.status_code == 400

    set_request_json({"umo": UMO})
    assert await api.cancel_reminder(SESSION_KEY, target_id) == {"ok": True}

    target_rows = await database.utility_repo.list_reminders(SESSION_KEY, umo=UMO)
    other_umo_rows = await database.utility_repo.list_reminders(
        SESSION_KEY, umo=OTHER_UMO
    )
    other_session_rows = await database.utility_repo.list_reminders(
        OTHER_SESSION_KEY, umo=THIRD_UMO
    )
    assert [(row.id, row.status) for row in target_rows] == [(target_id, "cancelled")]
    assert [(row.id, row.status) for row in other_umo_rows] == [
        (other_umo_id, "pending")
    ]
    assert [(row.id, row.status) for row in other_session_rows] == [
        (other_session_id, "pending")
    ]


@pytest.mark.parametrize(
    "encoded_key",
    ["", "0", "gg", "c3", "AA", "00" * 2049],
)
async def test_keyed_route_rejects_invalid_key_encodings(encoded_key):
    calls = []

    async def handler(key, **params):
        calls.append((key, params))
        return {"ok": True}

    response = await _keyed_route_handler(handler)(encoded_key)

    assert response.status_code == 400
    assert _response_json(response)["status"] == "error"
    assert calls == []


async def test_keyed_route_decodes_key_and_propagates_parameters():
    key = "telegram-A:GroupMessage:room/话题#5"
    expected = object()
    calls = []

    async def handler(decoded_key, **params):
        calls.append((decoded_key, params))
        return expected

    result = await _keyed_route_handler(handler)(
        key.encode("utf-8").hex(), id="abcdef123456", action="cancel"
    )

    assert result is expected
    assert calls == [(key, {"id": "abcdef123456", "action": "cancel"})]


async def test_registered_keyed_cancel_route_passes_decoded_key_and_id(
    database, set_request_json
):
    reminder_id = await database.utility_repo.create_reminder(
        SESSION_KEY, UMO, "cancel through keyed route", NOW
    )
    context = _WebContext()
    plugin = SimpleNamespace(
        name="astrbot_plugin_chat_engine",
        context=context,
        db=database,
        diagnostics=_Diagnostics(),
    )
    register_web_api_routes(plugin)
    route = context.routes[
        "/astrbot_plugin_chat_engine/api/keyed/sessions/"
        "<encoded_key>/reminders/<id>/cancel"
    ]
    set_request_json({"umo": UMO})

    result = await route(encoded_key=SESSION_KEY.encode("utf-8").hex(), id=reminder_id)

    assert result == {"ok": True}
    rows = await database.utility_repo.list_reminders(SESSION_KEY, umo=UMO)
    assert [(row.id, row.status) for row in rows] == [(reminder_id, "cancelled")]


async def test_registered_history_routes_page_and_scope_images(database, monkeypatch):
    context = _WebContext()
    plugin = SimpleNamespace(
        name="astrbot_plugin_chat_engine",
        context=context,
        db=database,
        context_mgr=SimpleNamespace(repo=database.session_repo),
    )
    register_web_api_routes(plugin)
    base = f"/{plugin.name}/api"
    keyed = f"{base}/keyed/sessions/<encoded_key>"
    encoded = SESSION_KEY.encode("utf-8").hex()
    repo = database.session_repo
    messages = [{"role": "user", "content": str(i)} for i in range(1417)]
    url = "https://example.invalid/history.png"
    messages[-1]["content"] = [{"type": "image_url", "image_url": {"url": url}}]
    await repo.save_context(SESSION_KEY, messages)
    await repo.set_token_usage(SESSION_KEY, 15, 20)
    archive = await database.archived_session_repo.archive(
        SESSION_KEY, "History", messages
    )

    def query(**params):
        values = PluginMultiDict([(key, str(value)) for key, value in params.items()])
        monkeypatch.setattr(web_api_module, "request", SimpleNamespace(query=values))

    query()
    live = await context.routes[keyed](encoded)
    archive_route = context.routes[f"{keyed}/archives/<id>"]
    saved = await archive_route(encoded, id=str(archive.id))
    assert live["total_tokens"] == 35
    assert saved["title"] == "History"
    assert live["message_count"] == saved["message_count"] == 1417
    assert len(live["messages"]) == len(saved["messages"]) == 40
    assert live["start_index"] == saved["start_index"] == 1377
    assert url not in json.dumps(live)
    assert url not in json.dumps(saved)

    query(before=live["next_before"])
    earlier_live = await context.routes[keyed](encoded)
    earlier_saved = await archive_route(encoded, id=str(archive.id))
    assert earlier_live["messages"] == earlier_saved["messages"] == messages[1337:1377]

    image_route = context.routes[f"{base}/history-image"]
    part = saved["messages"][-1]["content"][0]
    locator = {field: part[field] for field in ("index", "part", "stamp")}
    query(key=SESSION_KEY, size="original", **locator)
    assert await image_route() == {"url": url}
    query(key=SESSION_KEY, archive=archive.id, size="original", **locator)
    assert await image_route() == {"url": url}
    query(key=OTHER_SESSION_KEY, archive=archive.id, size="original", **locator)
    assert (await image_route()).status_code == 403
    assert (
        await archive_route(OTHER_SESSION_KEY.encode("utf-8").hex(), id=str(archive.id))
    ).status_code == 403

    await repo.save_context(SESSION_KEY, messages[:-1])
    query(key=SESSION_KEY, size="original", **locator)
    assert (await image_route()).status_code == 404
    await repo.save_context(
        SESSION_KEY,
        [
            *messages[:-1],
            {"role": "assistant", "content": [{"type": "image_ref", "image_id": 2}]},
        ],
    )
    assert (await image_route()).status_code == 409
