import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from astrbot_plugin_chat_engine.context.diagnostics import ReplyDiagnostics
from astrbot_plugin_chat_engine.context.group_digest import (
    generate_digest,
    render_digest,
)
from astrbot_plugin_chat_engine.db.engine import ChatEngineDB
from astrbot_plugin_chat_engine.db.utility_repo import in_quiet_hours
from astrbot_plugin_chat_engine.persona.manager import ChatPersonaManager
from astrbot_plugin_chat_engine.proactive.reminders import ReminderManager

KEY = "telegram:-100"
TOPIC = "telegram-A:GroupMessage:-100#5"
OTHER_TOPIC = "telegram-A:GroupMessage:-100#6"
OTHER_INSTANCE = "telegram-B:GroupMessage:-100#5"
NOW = datetime(2026, 11, 29, 12)


@pytest.fixture
async def database(tmp_path):
    db = ChatEngineDB(f"sqlite+aiosqlite:///{(tmp_path / 'ce.db').as_posix()}")
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


async def test_rules_are_bound_to_exact_origin(database):
    mgr = ChatPersonaManager(database.persona_repo, database.utility_repo)
    await mgr.create_persona("Default", "Default prompt", is_default=True)
    scoped = await mgr.create_persona("Scope", "Scoped prompt")
    await database.utility_repo.set_policy(
        KEY,
        TOPIC,
        persona_id=scoped.id,
        quiet_start="23:00",
        quiet_end="06:00",
        digest_enabled=True,
        reply_instructions="Keep answers short.",
    )
    assert (await mgr.get_active_persona(TOPIC)).name == "Scope"
    assert "Keep answers short." in await mgr.get_system_prompt(TOPIC)
    assert await mgr.get_system_prompt(TOPIC, include_rules=False) == "Scoped prompt"
    for other in (OTHER_TOPIC, OTHER_INSTANCE):
        assert await mgr.get_system_prompt(other) == "Default prompt"
        assert await database.utility_repo.get_policy(other) is None
    await mgr.delete_persona(scoped.id)
    assert (await mgr.get_active_persona(TOPIC)).name == "Default"
    assert await database.utility_repo.origins(KEY) == {TOPIC}


@pytest.mark.parametrize(
    "start,end,now,expected",
    [
        ("23:00", "06:00", "23:00", True),
        ("23:00", "06:00", "01:30", True),
        ("23:00", "06:00", "06:00", False),
        ("23:00", "06:00", "20:00", False),
        ("08:00", "10:00", "09:00", True),
        ("08:00", "10:00", "10:00", False),
        ("", "", "00:00", False),
    ],
)
def test_quiet_interval(start, end, now, expected):
    assert in_quiet_hours(start, end, now) is expected


async def test_recap_is_opt_in_bounded_and_deduplicated(database):
    repo = database.utility_repo
    await repo.record_digest(TOPIC, "unrecorded", "before opt-in")
    for enabled in (True, False):
        await repo.set_policy(
            KEY,
            TOPIC,
            persona_id=None,
            quiet_start="",
            quiet_end="",
            digest_enabled=enabled,
            reply_instructions="",
        )
        if enabled:
            for i in range(63):
                await repo.record_digest(TOPIC, str(i), f"msg-{i}")
            await repo.record_digest(TOPIC, "62", "duplicate")
            await repo.record_digest(OTHER_INSTANCE, "62", "other room")
            sources = await repo.digest_sources(TOPIC, 70)
            assert len(sources) == 60
            assert sources[0]["id"] == "3"
            assert sources[-1] == {"id": "62", "text": "msg-62"}
            assert await repo.digest_sources(OTHER_INSTANCE, 60) == []
        else:
            assert await repo.digest_sources(TOPIC, 60) == []


async def test_recap_calls_model_with_numbered_data_and_no_tools():
    async def chat(**kwargs):
        assert set(kwargs) == {"prompt", "system_prompt"}
        assert '"ref": 1' in kwargs["prompt"] and '"ref": 2' in kwargs["prompt"]
        assert "other-session" not in kwargs["prompt"]
        return SimpleNamespace(
            role="assistant",
            completion_text=(
                '{"decided":[{"text":"早点出发","refs":[1,true,99]}],'
                '"open":[{"text":"没有出处的消息","refs":[99]}]}'
            ),
        )

    output = await generate_digest(
        SimpleNamespace(text_chat=chat),
        [
            {"id": "h1", "text": "早点出发"},
            {"id": "h2", "text": "无关内容"},
        ],
    )
    assert output.startswith("群聊摘要（最近记录的 2 条文字消息）")
    assert "消息 h1：早点出发" in output
    assert "• 早点出发（[1]）" in output
    assert "h2" not in output and "没有出处的消息" not in output
    assert "没能生成摘要" in render_digest("[]", [])


def test_digest_rejects_malformed_json_and_unverifiable_references():
    sources = [{"id": "h1", "text": "唯一可信的来源"}]
    malformed = render_digest("{not json", sources)
    assert "没能生成摘要" in malformed and "h1" not in malformed

    unverified = render_digest(
        '{"decided":[{"text":"未经核实的结论","refs":[true,"1",0,-1,99]}]}',
        sources,
    )
    assert "未经核实的结论" not in unverified
    assert "消息 h1" not in unverified and "出处：" not in unverified


async def test_pending_reminders_survive_reopen_and_are_not_replayed(database):
    repo = database.utility_repo
    pending = await repo.create_reminder(KEY, TOPIC, "take notes", NOW)
    cancelled = await repo.create_reminder(KEY, TOPIC, "cancel this", NOW)
    uncertain = await repo.create_reminder(KEY, TOPIC, "delivery unconfirmed", NOW)
    await repo.create_reminder(KEY, OTHER_TOPIC, "expired", NOW - timedelta(hours=2))
    assert not await repo.transition(
        KEY, pending, "pending", "cancelled", umo=OTHER_INSTANCE
    )
    assert await repo.transition(KEY, cancelled, "pending", "cancelled", umo=TOPIC)
    assert await repo.transition(KEY, uncertain, "pending", "sending", umo=TOPIC)
    sends = []

    async def send(umo, text):
        sends.append((umo, text))
        return True

    await database.close()
    restarted = ChatEngineDB(database.db_url)
    try:
        await restarted.initialize()
        manager = ReminderManager(restarted.utility_repo, send)
        await manager.deliver_due(NOW)
        await manager.deliver_due(NOW)
        assert sends == [(TOPIC, "提醒：take notes")]
        rows = await restarted.utility_repo.list_reminders(KEY, umo=TOPIC)
        assert {row.id: row.status for row in rows} == {
            pending: "sent",
            cancelled: "cancelled",
            uncertain: "sending",
        }
        assert (await restarted.utility_repo.list_reminders(KEY, umo=OTHER_TOPIC))[
            0
        ].status == "expired"
    finally:
        await restarted.close()


async def test_reminder_waits_for_platform_after_startup(database):
    repo = database.utility_repo
    ident = await repo.create_reminder(KEY, TOPIC, "reopen", NOW)
    attempts = []

    async def send(umo, text):
        attempts.append(umo)
        return len(attempts) > 1

    manager = ReminderManager(repo, send)
    await manager.deliver_due(NOW)
    assert (await repo.list_reminders(KEY, umo=TOPIC))[0].status == "pending"
    await manager.deliver_due(NOW + timedelta(seconds=20))
    assert attempts == [TOPIC]
    await manager.deliver_due(NOW + timedelta(seconds=30))
    assert attempts == [TOPIC, TOPIC]
    (row,) = await repo.list_reminders(KEY, umo=TOPIC)
    assert (row.id, row.status) == (ident, "sent")


async def test_reminder_claim_is_atomic_and_unknown_is_not_retried(database):
    repo = database.utility_repo
    ident = await repo.create_reminder(KEY, TOPIC, "send once", NOW)
    original_due = repo.due
    both_snapshots_ready = asyncio.Event()
    due_calls = 0

    async def synchronized_due(now):
        nonlocal due_calls
        rows = await original_due(now)
        due_calls += 1
        if due_calls == 2:
            both_snapshots_ready.set()
        await asyncio.wait_for(both_snapshots_ready.wait(), timeout=5)
        return rows

    repo.due = synchronized_due
    attempts = []

    async def send(umo, text):
        attempts.append((umo, text))
        raise RuntimeError("delivery outcome is uncertain")

    managers = [ReminderManager(repo, send), ReminderManager(repo, send)]
    await asyncio.gather(*(manager.deliver_due(NOW) for manager in managers))
    await asyncio.gather(
        *(manager.deliver_due(NOW + timedelta(hours=1)) for manager in managers)
    )

    (row,) = await repo.list_reminders(KEY, umo=TOPIC)
    assert (row.id, row.status) == (ident, "unknown")
    assert attempts == [(TOPIC, "提醒：send once")]


async def test_archive_copy_preserves_live_and_original_records(database):
    archive_repo = database.archived_session_repo
    live = [{"role": "user", "content": "current"}]
    await database.session_repo.save_context(KEY, live)
    original = await archive_repo.archive(
        KEY,
        "Original",
        [{"role": "user", "content": [{"type": "image_ref", "sha256": "a"}]}],
        prompt_tokens=19,
        completion_tokens=7,
    )
    assert await archive_repo.copy_archive("other-key", original.id) is None
    copy = await archive_repo.copy_archive(KEY, original.id)
    assert copy.id != original.id and copy.messages_json == original.messages_json
    assert (copy.prompt_tokens, copy.completion_tokens) == (19, 7)
    assert await database.session_repo.get_context(KEY) == live
    await archive_repo.delete(copy.id)
    assert await archive_repo.get_by_id(original.id)


def test_diagnostics_are_bounded_and_scoped():
    journal = ReplyDiagnostics()
    for i in range(50):
        journal.begin(KEY, OTHER_INSTANCE, str(i))
    trace = journal.begin(KEY, TOPIC, "42")
    ReplyDiagnostics.note(trace, "calling")
    ReplyDiagnostics.note(trace, "processed")
    assert len(journal.recent(KEY, OTHER_INSTANCE)) == 49
    (row,) = journal.recent(KEY, TOPIC)
    assert row["status"] == "processed"
    assert [step["status"] for step in row["steps"]] == ["calling", "processed"]
    assert not {key for key in row if key.startswith("_")}
    assert journal.find(KEY, OTHER_TOPIC, "42") is None


def test_diagnostics_evict_old_sessions_and_bound_trace_details():
    journal = ReplyDiagnostics()
    for i in range(128):
        journal.begin(f"session-{i}", TOPIC, str(i))
    trace = journal.begin("session-0", TOPIC, "recent")
    journal.begin("session-new", TOPIC, "new")

    assert len(journal.keys()) == 128
    assert "session-0" in journal.keys() and "session-1" not in journal.keys()
    for i in range(30):
        ReplyDiagnostics.note(trace, f"step-{i}")
    row = journal.recent("session-0", TOPIC)[0]
    assert len(row["steps"]) == 24
    assert [step["status"] for step in row["steps"]] == [f"step-{i}" for i in range(24)]
    assert all(step["elapsed_ms"] >= 0 for step in row["steps"])

    long_message_id = "x" * 200
    journal.begin("session-new", TOPIC, long_message_id)
    assert (
        journal.find("session-new", TOPIC, long_message_id)["message_id"] == "x" * 128
    )
    assert journal.recent("session-new", TOPIC)[0]["message_id"] == "x" * 128
