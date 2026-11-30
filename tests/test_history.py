"""Regression tests for paginated history and on-demand images."""

import base64
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from astrbot_plugin_chat_engine.web import history
from astrbot_plugin_chat_engine.web.history import (
    HistoryError,
    history_image_part,
    history_image_url,
    history_page,
)


def test_history_pages_in_order_even_after_a_message_is_appended():
    messages = [{"role": "user", "content": str(i)} for i in range(91)]
    latest = history_page(messages, "")
    messages.append({"role": "assistant", "content": "new message"})
    older = history_page(messages, latest["next_before"])
    oldest = history_page(messages, older["next_before"])

    assert latest["message_count"] == 91
    assert [p["start_index"] for p in (oldest, older, latest)] == [0, 11, 51]
    assert [len(p["messages"]) for p in (oldest, older, latest)] == [11, 40, 40]
    assert oldest["next_before"] == ""
    assert oldest["messages"] + older["messages"] + latest["messages"] == messages[:-1]

    with pytest.raises(HistoryError) as error:
        history_page(messages[1:], latest["next_before"])
    assert error.value.status_code == 409


def test_history_page_projects_images_audio_and_tool_calls():
    embedded = "data:image/png;base64," + "A" * 500_000
    messages = [
        {
            "role": "assistant",
            "name": "Bot",
            "content": [
                {"type": "text", "text": "A caption"},
                {"type": "image_ref", "image_id": 23},
                {"type": "image_url", "image_url": {"url": embedded}},
                {"type": "input_audio", "input_audio": {"data": embedded}},
            ],
            "tool_calls": [{"function": {"name": "draw", "arguments": embedded}}],
            "extra": {"blob": embedded},
        }
    ]

    row = history_page(messages, "")["messages"][0]
    assert row["role"] == "assistant"
    assert row["name"] == "Bot"
    assert row["tool_calls"] == [{"function": {"name": "draw"}}]
    assert row["content"][0] == {"type": "text", "text": "A caption"}
    assert row["content"][3] == {"type": "input_audio"}
    assert len(json.dumps(row)) < 1_000
    for part in row["content"][1:3]:
        assert set(part) == {"type", "index", "part", "stamp", "remote"}
        assert part["type"] == "history_image"
        assert not part["remote"]
        assert (
            history_image_part(messages, part["index"], part["part"], part["stamp"])
            == messages[0]["content"][part["part"]]
        )


@pytest.mark.parametrize(
    ("messages", "cursor", "status"),
    [([], "bad", 400), ({"not": "a list"}, "", 500), ([None], "", 500)],
)
def test_history_bad_cursor_or_saved_data(messages, cursor, status):
    with pytest.raises(HistoryError) as error:
        history_page(messages, cursor)
    assert error.value.status_code == status


@pytest.mark.parametrize("inline", [False, True])
async def test_thumbnail_is_small_and_original_bytes_are_preserved(tmp_path, inline):
    path = tmp_path / "source.png"
    Image.effect_noise((640, 480), 25).save(path)
    source = path.read_bytes()
    original = "data:image/png;base64," + base64.b64encode(source).decode("ascii")
    repo = SimpleNamespace(
        get_by_id=AsyncMock(return_value=SimpleNamespace(file_path=path))
    )
    part = (
        {"type": "image_url", "image_url": {"url": original}}
        if inline
        else {"type": "image_ref", "image_id": 23}
    )

    thumbnail = await history_image_url(part, repo, thumbnail=True)
    assert thumbnail.startswith("data:image/webp;base64,")
    assert len(thumbnail) < len(original)
    with Image.open(BytesIO(base64.b64decode(thumbnail.split(",", 1)[1]))) as img:
        assert img.size == (256, 192)
    assert await history_image_url(part, repo, thumbnail=False) == original
    assert path.read_bytes() == source
    if inline:
        repo.get_by_id.assert_not_awaited()


async def test_remote_image_is_only_returned_for_original():
    url = "https://example.invalid/history.png"
    part = {"type": "image_url", "image_url": {"url": url}}
    page = history_page([{"role": "user", "content": [part]}], "")
    assert page["messages"][0]["content"][0]["remote"]
    assert url not in json.dumps(page)
    with pytest.raises(HistoryError) as error:
        await history_image_url(part, None, thumbnail=True)
    assert error.value.status_code == 404
    assert await history_image_url(part, None, thumbnail=False) == url


async def test_thumbnail_checks_pixel_limit_and_original_checks_size(
    monkeypatch, tmp_path
):
    path = tmp_path / "source.png"
    Image.new("RGB", (32, 32)).save(path)
    repo = SimpleNamespace(
        get_by_id=AsyncMock(return_value=SimpleNamespace(file_path=path))
    )
    part = {"type": "image_ref", "image_id": 23}

    monkeypatch.setattr(history, "_MAX_THUMB_PIXELS", 1_000)
    with pytest.raises(HistoryError) as error:
        await history_image_url(part, repo, thumbnail=True)
    assert error.value.status_code == 413

    monkeypatch.setattr(history, "_MAX_IMAGE_BYTES", 16)
    with pytest.raises(HistoryError) as error:
        await history_image_url(part, repo, thumbnail=False)
    assert error.value.status_code == 413
