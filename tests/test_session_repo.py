"""Session finder queries against an isolated SQLite database."""

import json
from threading import get_ident
from types import SimpleNamespace

import pytest_asyncio
from astrbot_plugin_chat_engine.db import session_repo
from astrbot_plugin_chat_engine.db.models import chat_engine_metadata
from astrbot_plugin_chat_engine.db.session_repo import SessionRepository
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest_asyncio.fixture
async def repo():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(chat_engine_metadata.create_all)
        repo = SessionRepository(async_sessionmaker(engine))
        for key in (
            "telegram:group:alpha#52",
            "telegram:private:alpha",
            "aiocqhttp:group:123",
            "test:group:alpha_100%",
        ):
            await repo.save_context(key, [{"role": "user", "content": "sample"}])
        yield repo
    finally:
        await engine.dispose()


async def test_search_filters_before_pagination(repo):
    first, total = await repo.list_sessions(1, 1, query="ALPHA", kind="group")
    second, second_total = await repo.list_sessions(2, 1, query="ALPHA", kind="group")
    assert total == second_total == 2
    assert {first[0]["session_key"], second[0]["session_key"]} == {
        "telegram:group:alpha#52",
        "test:group:alpha_100%",
    }
    assert first[0]["message_count"] == 1


async def test_private_search_preserves_literal_characters(repo):
    private, total = await repo.list_sessions(kind="private")
    assert total == 1
    assert private[0]["session_key"] == "telegram:private:alpha"
    found, total = await repo.list_sessions(query="_100%")
    assert total == 1
    assert found[0]["session_key"] == "test:group:alpha_100%"
    assert await repo.list_sessions(query="_%#missing") == ([], 0)
    assert (await repo.list_sessions())[1] == 4


async def test_session_list_decodes_histories_off_the_event_loop(repo, monkeypatch):
    event_loop_thread = get_ident()

    def loads(snapshot):
        assert get_ident() != event_loop_thread
        return json.loads(snapshot)

    monkeypatch.setattr(session_repo, "json", SimpleNamespace(loads=loads))
    summaries, total = await repo.list_sessions()
    assert total == len(summaries) == 4
    assert all(row["message_count"] == 1 for row in summaries)
