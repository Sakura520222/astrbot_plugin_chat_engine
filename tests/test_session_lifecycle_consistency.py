"""Cover isolated conversation lifecycle operations on a temporary database."""

from datetime import datetime

import pytest

pytest.importorskip("astrbot.api.platform")

from astrbot_plugin_chat_engine.context.manager import ChatContextManager
from astrbot_plugin_chat_engine.db.engine import ChatEngineDB
from astrbot_plugin_chat_engine.db.models import CEArchivedSession


@pytest.fixture
async def session_manager(tmp_path):
    database = ChatEngineDB(f"sqlite+aiosqlite:///{(tmp_path / 'ce.db').as_posix()}")
    await database.initialize()
    manager = ChatContextManager(database.session_repo, database.persona_repo, {})
    manager.archive_repo = database.archived_session_repo
    manager.utility_repo = database.utility_repo
    try:
        yield manager, database
    finally:
        await database.close()


async def test_restore_validates_before_rotating_and_keeps_token_snapshot(
    session_manager,
):
    manager, db = session_manager
    key = "instance:GroupMessage:room/topic"
    current = [{"role": "user", "content": "current"}]
    previous = [{"role": "user", "content": "older"}]
    await db.session_repo.save_context(key, current)
    await db.session_repo.set_token_usage(key, 10, 4)
    archive = await db.archived_session_repo.archive(key, "older", previous, 4, 2)
    async with db.session_factory.begin() as session:
        invalid = CEArchivedSession(
            session_key=key, title="invalid", messages_json="{}"
        )
        session.add(invalid)
        await session.flush()
        invalid_id = invalid.id
    with pytest.raises(ValueError):
        await manager.restore_session_archive(key, invalid_id)
    assert await db.session_repo.get_context(key) == current
    assert len(await db.archived_session_repo.list_by_session_key(key)) == 2
    generation = manager.inflight_mgr.generation(key)
    assert await manager.restore_session_archive(key, archive.id) == "older"
    assert await db.session_repo.get_context(key) == previous
    assert await db.session_repo.get_token_usage(key) == (4, 2)
    assert manager.inflight_mgr.generation(key) == generation + 1
    backup = next(
        row
        for row in await db.archived_session_repo.list_by_session_key(key)
        if row.id != invalid_id
    )
    assert (backup.prompt_tokens, backup.completion_tokens) == (10, 4)


async def test_legacy_history_stays_separate_but_old_reminders_follow_their_exact_scope(
    session_manager,
):
    manager, db = session_manager
    legacy = "qq:room"
    first = "qq-A:GroupMessage:room"
    second = "qq-B:GroupMessage:room"
    for origin in (first, second):
        await db.utility_repo.set_policy(
            legacy,
            origin,
            persona_id=None,
            quiet_start="",
            quiet_end="",
            digest_enabled=True,
            reply_instructions="",
        )
        await db.utility_repo.record_digest(origin, "m", origin)
        await db.utility_repo.create_reminder(
            legacy, origin, origin, datetime(2026, 11, 30, 10)
        )
    old = [{"role": "user", "content": "ambiguous"}]
    await db.session_repo.save_context(legacy, old)
    await db.session_repo.save_context(first, [{"role": "user", "content": "first"}])
    assert await manager.clear_session_state(first) == 1
    assert await db.session_repo.get_context(legacy) == old
    assert not await db.utility_repo.digest_sources(first, 10)
    assert await db.utility_repo.digest_sources(second, 10) == [
        {"id": "m", "text": second}
    ]
    assert [
        row.text for row in await db.utility_repo.list_reminders(first, umo=first)
    ] == [first]
    assert await manager.clear_session_state(legacy, delete=True) == 0
    assert await db.utility_repo.digest_sources(second, 10)


async def test_passive_compression_notifies_only_after_receipt(session_manager):
    manager, db = session_manager
    manager.config["max_turns"] = 1
    manager.reload_compressor()
    key = "instance:GroupMessage:room"
    received = []

    async def compressed(scope, provider, snapshot):
        saved = await db.session_repo.get_context(scope)
        received.append((saved, snapshot))

    manager.on_compressed = compressed
    before = {"role": "user", "content": "before"}
    after = {"role": "observed", "content": "after"}
    await manager.record_passive_message(key, before)
    assert not received
    await manager.record_passive_message(key, after)
    assert received == [([after], [before, after])]


async def test_framework_limit_wins_over_old_auto_saved_fallback(session_manager):
    manager, _ = session_manager
    manager.config["fallback_max_context_tokens"] = 32000
    manager.astrbot_config_getter = lambda: {
        "provider_settings": {"fallback_max_context_tokens": 64000}
    }
    assert await manager.get_max_context_tokens(None) == 64000
    manager.astrbot_config_getter = lambda: {}
    assert await manager.get_max_context_tokens(None) == 32000
    assert manager.config["fallback_max_context_tokens"] == 32000
