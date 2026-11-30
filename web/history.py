"""Page saved messages without expanding their images into the response."""

import asyncio
import base64
import json
import re
from hashlib import blake2s
from io import BytesIO
from urllib.parse import urlsplit

import aiofiles
from PIL import Image, ImageOps

from ..image_gen.avatar import detect_image_mime

HISTORY_PAGE_SIZE = 40
_MAX_IMAGE_BYTES = 24 * 1024 * 1024
_MAX_THUMB_PIXELS = 24_000_000
_FINGERPRINT = r"[0-9a-f]{24}"


class HistoryError(ValueError):
    """A browse request cannot be served for the requested history."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _stamp(value: dict) -> str:
    raw = json.dumps(value, sort_keys=True).encode("ascii")
    return blake2s(raw, digest_size=12).hexdigest()


def _image_url(part: dict) -> str:
    image = part.get("image_url")
    url = image.get("url") if isinstance(image, dict) else None
    return url if isinstance(url, str) else ""


def _is_remote(url: str) -> bool:
    # Do not pass large inline images to the URL parser and its cache.
    if not url[:8].lower().startswith(("http://", "https://")):
        return False
    try:
        return bool(urlsplit(url).hostname)
    except ValueError:
        return False


def _message_at(messages: list[dict], index: int) -> dict:
    row = messages[index]
    if not isinstance(row, dict):
        raise HistoryError("消息记录无法读取。", 500)
    return row


def history_page(messages: list[dict], before: str) -> dict:
    """Page through saved messages from newest to oldest.

    Args:
        messages: Saved messages with unexpanded image references.
        before: The preceding page's cursor, or empty for the latest page.

    Returns:
        Message previews in chronological order, counts, and the next cursor.

    Raises:
        HistoryError: The cursor is invalid or stale, or a row is unreadable.
    """
    if not isinstance(messages, list):
        raise HistoryError("消息记录无法读取。", 500)
    total = len(messages)
    end = total
    if before:
        match = re.fullmatch(rf"([1-9][0-9]{{0,8}})\.({_FINGERPRINT})", before)
        if not match:
            raise HistoryError("页码无效，请刷新详情。")
        end = int(match[1])
        if end >= total or _stamp(_message_at(messages, end)) != match[2]:
            raise HistoryError("历史消息已变化，请刷新详情。", 409)

    start = max(0, end - HISTORY_PAGE_SIZE)
    rows = []
    for index in range(start, end):
        row = _message_at(messages, index)
        content = row.get("content")
        if isinstance(content, list):
            parts = []
            for part_index, part in enumerate(content):
                if not isinstance(part, dict):
                    continue
                kind = part.get("type")
                if kind == "text" and isinstance(part.get("text"), str):
                    parts.append({"type": "text", "text": part["text"]})
                elif kind in ("image_ref", "image_url"):
                    parts.append(
                        {
                            "type": "history_image",
                            "index": index,
                            "part": part_index,
                            "stamp": _stamp(part),
                            "remote": kind == "image_url"
                            and _is_remote(_image_url(part)),
                        }
                    )
                else:
                    parts.append({"type": kind if isinstance(kind, str) else ""})
            content = parts
        entry = {"content": content if isinstance(content, (str, list)) else ""}
        for field in ("role", "name"):
            if isinstance(row.get(field), str):
                entry[field] = row[field]
        calls = row.get("tool_calls")
        if isinstance(calls, list):
            entry["tool_calls"] = []
            for call in calls:
                fn = call.get("function") if isinstance(call, dict) else None
                if isinstance(fn, dict) and isinstance(fn.get("name"), str):
                    entry["tool_calls"].append({"function": {"name": fn["name"]}})
        rows.append(entry)
    return {
        "messages": rows,
        "message_count": total,
        "start_index": start,
        "next_before": f"{start}.{_stamp(messages[start])}" if start else "",
    }


def history_image_part(messages: list[dict], index: int, part: int, stamp: str) -> dict:
    """Look up the image displayed in a history page.

    Args:
        messages: Saved messages for the requested session or archive.
        index: Zero-based message position.
        part: Zero-based content position.
        stamp: Image fingerprint returned with the page.

    Returns:
        The matching saved image part.

    Raises:
        HistoryError: The record is unreadable, or the image is absent or stale.
    """
    if not isinstance(messages, list):
        raise HistoryError("消息记录无法读取。", 500)
    if not (0 <= index < len(messages)):
        raise HistoryError("图片不在当前记录里，请刷新详情。", 404)
    parts = _message_at(messages, index).get("content")
    if not isinstance(parts, list) or not (0 <= part < len(parts)):
        raise HistoryError("图片不在当前记录里，请刷新详情。", 404)
    image = parts[part]
    if not isinstance(image, dict) or image.get("type") not in (
        "image_ref",
        "image_url",
    ):
        raise HistoryError("图片不在当前记录里，请刷新详情。", 404)
    if not re.fullmatch(_FINGERPRINT, stamp) or _stamp(image) != stamp:
        raise HistoryError("图片记录已变化，请刷新详情。", 409)
    return image


def _image_data_url(data: bytes, thumbnail: bool) -> str:
    if len(data) > _MAX_IMAGE_BYTES:
        raise HistoryError("图片超过 24 MB，无法在管理页打开。", 413)
    mime = detect_image_mime(data)
    if not mime:
        raise HistoryError("这张图片的格式不受支持。", 415)
    if thumbnail:
        try:
            with Image.open(
                BytesIO(data), formats=("JPEG", "PNG", "GIF", "BMP", "WEBP")
            ) as source:
                if source.width * source.height > _MAX_THUMB_PIXELS:
                    raise HistoryError("图片尺寸太大，无法生成缩略图。", 413)
                source.thumbnail((256, 256), Image.Resampling.LANCZOS)
                image = ImageOps.exif_transpose(source).convert("RGBA")
                output = BytesIO()
                image.save(output, format="WEBP", quality=72)
                data, mime = output.getvalue(), "image/webp"
        except Image.DecompressionBombError as exc:
            raise HistoryError("图片尺寸太大，无法生成缩略图。", 413) from exc
        except (OSError, SyntaxError) as exc:
            raise HistoryError("无法生成这张图片的缩略图。", 415) from exc
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _decode_inline(url: str) -> bytes:
    comma = url.find(",", 0, 128)
    if (
        comma < 0
        or not url.startswith("data:image/")
        or not url[:comma].endswith(";base64")
    ):
        raise HistoryError("这张图片没有可读取的原图。", 404)
    if len(url) - comma - 1 > 4 * ((_MAX_IMAGE_BYTES + 2) // 3):
        raise HistoryError("图片超过 24 MB，无法在管理页打开。", 413)
    try:
        return base64.b64decode(url[comma + 1 :], validate=True)
    except ValueError as exc:
        raise HistoryError("图片数据无法读取。", 415) from exc


async def history_image_url(part: dict, image_repo, thumbnail: bool) -> str:
    """Load one image without fetching remote URLs on the server.

    Args:
        part: Saved image part checked against the requested history.
        image_repo: Repository of original images stored on disk.
        thumbnail: Whether to resize and encode a thumbnail.

    Returns:
        A data URL for local images, or the URL of a remote original.

    Raises:
        HistoryError: The image is missing, too large, or unreadable.
    """
    if part["type"] == "image_ref":
        image_id = part.get("image_id")
        record = await image_repo.get_by_id(image_id) if type(image_id) is int else None
        if record is None:
            raise HistoryError("原图已不在图片库中。", 404)
        try:
            async with aiofiles.open(record.file_path, "rb") as file:
                data = await file.read(_MAX_IMAGE_BYTES + 1)
        except OSError as exc:
            raise HistoryError("原图文件无法读取。", 404) from exc
    else:
        url = _image_url(part)
        if _is_remote(url):
            if thumbnail:
                raise HistoryError("外链图片没有缩略图。", 404)
            return url
        data = await asyncio.to_thread(_decode_inline, url)
    return await asyncio.to_thread(_image_data_url, data, thumbnail)
