"""Chat Engine 插件 Web API — 通过 AstrBot 插件 Pages bridge 暴露。

handler 通过 register_web_api 注册,请求经 Dashboard 同源转发,
认证继承 Dashboard JWT。请求读取用 astrbot.api.web.request 代理,
响应用 dict / error_response。
"""

import asyncio
import json
import re
import time
import traceback
from collections.abc import Awaitable, Callable
from datetime import timezone
from typing import Any

from astrbot.api import logger
from astrbot.api.web import error_response, request

from ..memory.errors import (
    MemoryCapacityError,
    MemoryOperationError,
    MemoryStoreError,
    MemoryStoreUnavailableError,
    MemoryValidationError,
)
from ..proactive.reminders import REMINDER_STATUS
from ..utils import SHANGHAI_TZ, shanghai_now_iso
from ..utils.config import cfg_bool
from .history import HistoryError, history_image_part, history_image_url, history_page

# 记忆管理器的类型化异常 → HTTP 状态映射（未列出的沿用 500）
_MEMORY_ERROR_STATUS = (
    (MemoryValidationError, 400),
    (MemoryCapacityError, 409),
    (MemoryStoreUnavailableError, 503),
    (MemoryOperationError, 500),
)


def _memory_error_response(exc: MemoryStoreError):
    """把记忆管理器的类型化异常映射为对应 HTTP 状态的错误响应。"""
    for cls, status in _MEMORY_ERROR_STATUS:
        if isinstance(exc, cls):
            return error_response(str(exc), status_code=status)
    return error_response(str(exc), status_code=500)


# 输入预览的传输上限：预览是近似视图，超过上限的内容以计数提示代替
_PREVIEW_MAX_MESSAGES = 100
_PREVIEW_MAX_TEXT_CHARS = 2000
_PREVIEW_MAX_PARTS = 20


def _preview_truncate(text: str, limit: int = _PREVIEW_MAX_TEXT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}…（预览截断，原文 {len(text)} 字）"


def _preview_redact_content(content):
    """把媒体块折叠为占位符并截断过长文本，不解析任何引用或 Base64。"""
    if isinstance(content, str):
        return _preview_truncate(content)
    if not isinstance(content, list):
        return ""
    parts = []
    remaining = _PREVIEW_MAX_TEXT_CHARS
    for part in content[:_PREVIEW_MAX_PARTS]:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text" and isinstance(part.get("text"), str):
            if remaining <= 0:
                continue
            text = part["text"]
            parts.append({"type": "text", "text": _preview_truncate(text, remaining)})
            remaining -= len(text)
        elif kind in ("image", "image_ref", "image_url"):
            parts.append({"type": "image", "redacted": True})
        elif kind in ("audio", "input_audio"):
            parts.append({"type": "audio", "redacted": True})
        else:
            parts.append({"type": kind[:80] if isinstance(kind, str) else "unknown"})
    if len(content) > _PREVIEW_MAX_PARTS:
        parts.append({"type": "text", "text": "…（其余内容未显示）"})
    return parts


def _redact_preview_contexts(contexts) -> list[dict]:
    """只保留最近若干条消息，并剥掉工具参数等大字段供前端渲染。"""
    rows = []
    for msg in list(contexts)[-_PREVIEW_MAX_MESSAGES:]:
        if not isinstance(msg, dict):
            continue
        row = {
            "role": str(msg.get("role", ""))[:80],
            "content": _preview_redact_content(msg.get("content")),
        }
        if isinstance(msg.get("name"), str):
            row["name"] = msg["name"][:128]
        calls = msg.get("tool_calls")
        if isinstance(calls, list):
            row["tool_calls"] = []
            for call in calls[:_PREVIEW_MAX_PARTS]:
                function = call.get("function") if isinstance(call, dict) else None
                name = function.get("name") if isinstance(function, dict) else None
                if isinstance(name, str):
                    row["tool_calls"].append({"function": {"name": name[:128]}})
        rows.append(row)
    return rows


def _preview_filter_summary(stats) -> dict | None:
    if stats is None or not getattr(stats, "changed", False):
        return None
    return {
        "fixed_image_blocks": getattr(stats, "fixed_image_blocks", 0),
        "fixed_audio_blocks": getattr(stats, "fixed_audio_blocks", 0),
        "fixed_tool_messages": getattr(stats, "fixed_tool_messages", 0),
        "removed_tool_calls": getattr(stats, "removed_tool_calls", 0),
    }


# 与 main.py 群信息缓存的正常条目 TTL 保持一致（降级条目短 TTL，不用于展示）
_GROUP_INFO_CACHE_TTL = 300


def _cached_group_identity(plugin, session_key: str) -> str:
    """读取运行时群信息缓存中的群名与 Bot 群昵称。

    优先使用插件共享的 :meth:`cached_group_identity`（含降级条目短 TTL
    与可信转义）；不可用时（如测试替身）退回本地原始缓存读取——
    只取未降级且仍在正常 TTL 内的条目。
    """
    getter = getattr(plugin, "cached_group_identity", None)
    if callable(getter):
        try:
            return str(getter(session_key) or "")
        except Exception:
            return ""
    cache = getattr(plugin, "_group_info_cache", None)
    entry = cache.get(session_key) if isinstance(cache, dict) else None
    if not isinstance(entry, (tuple, list)) or len(entry) < 4:
        return ""
    ts, group_name, bot_card, is_fallback = entry[:4]
    if is_fallback or not isinstance(ts, (int, float)):
        return ""
    if time.time() - ts >= _GROUP_INFO_CACHE_TTL:
        return ""
    parts = []
    if isinstance(group_name, str) and group_name:
        parts.append(f"群名: {group_name}")
    if isinstance(bot_card, str) and bot_card:
        parts.append(f"你在群里的昵称: {bot_card}")
    return "；".join(parts)


class ChatWebAPI:
    """插件 Pages Web API — 提供管理端点的注册与全部 handler"""

    # 与 _conf_schema.json 保持一致的全量配置键（GET/PUT 共用，避免两处维护）
    _CONFIG_KEYS = [
        # 上下文与压缩
        "compression_mode",
        "max_turns",
        "token_threshold_ratio",
        "keep_recent_turns",
        "fallback_max_context_tokens",
        "user_id_format",
        "require_at_in_group",
        # 工具与命令
        "enable_tool_calls",
        "max_tool_rounds",
        "broadcast_llm_hooks",
        "enable_command_execution",
        # 数据库
        "db_type",
        "mysql_url",
        # 被动记录
        "enable_passive_record",
        # 分段发送
        "enable_split_send",
        "split_mode",
        "split_pattern",
        "max_segments",
        "split_delay_ms",
        # 文本清洗
        "enable_text_clean",
        "clean_emoji",
        "clean_brackets",
        "clean_trailing_chars",
        "trailing_chars_pattern",
        # 记忆
        "enable_memory",
        "short_term_max_count",
        "short_term_max_chars",
        "long_term_max_count",
        "long_term_retrieval_top_k",
        "long_term_fetch_k",
        "long_term_enable_rerank",
        "long_term_similarity_threshold",
        "memory_summary_interval",
        "memory_summary_recent_turns",
        "enable_auto_summary",
        # 主动回复
        "enable_proactive",
        "proactive_timeout_minutes",
        "proactive_timeout_probability",
        "proactive_timeout_max_consecutive",
        "proactive_round_interval",
        "proactive_ai_judge_interval",
        "proactive_ai_judge_cooldown",
        "proactive_ai_judge_context_messages",
        "proactive_ai_judge_window_ms",
        # 消息抖动
        "enable_message_debounce",
        "debounce_window_ms",
        "debounce_max_messages",
        "debounce_scope",
        "debounce_merge_mode",
        "debounce_separator",
        "debounce_absorb_passive",
        # 并发消息引导
        "enable_inflight_guidance",
        "max_inflight_guidance_messages",
        "max_inflight_followup_rounds",
        # 画图 (OpenAI 兼容)
        "enable_image_generation",
        "image_gen_api_base",
        "image_gen_api_key",
        "image_gen_model",
        "image_gen_size",
        "image_gen_quality",
        "image_gen_timeout",
        "image_gen_admin_only",
        "image_gen_quota_dimension",
        "image_gen_daily_quota",
    ]

    # 敏感凭证：GET 不回显真实值（仅返回是否已设置），PUT 空值表示不修改
    _SENSITIVE_KEYS = frozenset({"image_gen_api_key", "mysql_url"})

    # PUT 校验规格：枚举白名单 / bool / int / float，其余按文本处理。
    # 枚举取值与 config-fields.js 的 options 保持一致，持久化前完成校验。
    _CONFIG_ENUMS = {
        "compression_mode": ("turn_limit", "token"),
        "split_mode": ("sentence", "newline", "smart"),
        "debounce_scope": ("group", "private", "all"),
        "debounce_merge_mode": ("concat", "numbered"),
        "image_gen_size": ("1024x1024", "1024x1536", "1536x1024", "auto"),
        "image_gen_quality": ("auto", "low", "medium", "high"),
        "image_gen_quota_dimension": ("user", "session"),
        "db_type": ("sqlite", "mysql"),
    }
    _CONFIG_BOOLS = frozenset(
        {
            "require_at_in_group",
            "enable_tool_calls",
            "broadcast_llm_hooks",
            "enable_inflight_guidance",
            "enable_passive_record",
            "enable_split_send",
            "enable_text_clean",
            "clean_emoji",
            "clean_brackets",
            "clean_trailing_chars",
            "enable_memory",
            "long_term_enable_rerank",
            "enable_auto_summary",
            "enable_proactive",
            "enable_command_execution",
            "enable_message_debounce",
            "debounce_absorb_passive",
            "enable_image_generation",
            "image_gen_admin_only",
        }
    )
    _CONFIG_INTS = frozenset(
        {
            "max_turns",
            "keep_recent_turns",
            "fallback_max_context_tokens",
            "max_inflight_guidance_messages",
            "max_inflight_followup_rounds",
            "max_segments",
            "split_delay_ms",
            "short_term_max_count",
            "short_term_max_chars",
            "long_term_max_count",
            "long_term_retrieval_top_k",
            "long_term_fetch_k",
            "memory_summary_interval",
            "memory_summary_recent_turns",
            "proactive_timeout_minutes",
            "proactive_timeout_probability",
            "proactive_timeout_max_consecutive",
            "proactive_round_interval",
            "proactive_ai_judge_interval",
            "proactive_ai_judge_cooldown",
            "proactive_ai_judge_context_messages",
            "proactive_ai_judge_window_ms",
            "debounce_window_ms",
            "debounce_max_messages",
            "image_gen_timeout",
            "image_gen_daily_quota",
        }
    )
    _CONFIG_FLOATS = frozenset(
        {"token_threshold_ratio", "long_term_similarity_threshold"}
    )

    # 这些键的变更需要重建对应运行时组件，其余键由各管理器在读取时生效
    _COMPRESS_KEYS = frozenset(
        {
            "compression_mode",
            "max_turns",
            "token_threshold_ratio",
            "keep_recent_turns",
            "fallback_max_context_tokens",
        }
    )
    _DEBOUNCE_KEYS = frozenset(
        {
            "enable_message_debounce",
            "debounce_window_ms",
            "debounce_max_messages",
            "debounce_scope",
            "debounce_merge_mode",
            "debounce_separator",
            "debounce_absorb_passive",
        }
    )

    def __init__(self, plugin):
        self.plugin = plugin
        self._history_image_slots = asyncio.Semaphore(2)
        self._config_lock = asyncio.Lock()

    def _get_memory_mgr(self):
        """获取记忆管理器，未初始化时返回 None"""
        return getattr(self.plugin, "memory_mgr", None)

    def _get_proactive_mgr(self):
        """获取主动回复管理器"""
        return getattr(self.plugin, "proactive_mgr", None)

    def _validate_config_value(self, key, value):
        """校验单个配置值的类型与枚举取值，返回错误消息；None 表示通过。"""
        if key in self._CONFIG_ENUMS:
            if not isinstance(value, str) or value not in self._CONFIG_ENUMS[key]:
                allowed = " / ".join(self._CONFIG_ENUMS[key])
                return f"{key} 仅支持：{allowed}"
            return None
        if key in self._CONFIG_BOOLS:
            if type(value) is not bool:
                return f"{key} 必须是 true / false"
            return None
        if key in self._CONFIG_INTS:
            if type(value) is not int:
                return f"{key} 必须是整数"
            if value < 0:
                return f"{key} 不能为负数"
            return None
        if key in self._CONFIG_FLOATS:
            if type(value) not in (int, float):
                return f"{key} 必须是数字"
            if not 0 <= value <= 1:
                return f"{key} 取值范围为 0 至 1"
            return None
        if not isinstance(value, str):
            return f"{key} 必须是文本"
        return None

    # --- 图片配额 API ---

    async def list_image_quota(self):
        """列出指定日期(默认今日)所有画图/改图配额用量记录。

        返回当前配额相关配置(daily_quota / dimension / admin_only)供前端展示。
        """
        date = request.query.get("date") or shanghai_now_iso()[:10]
        try:
            records = await self.plugin.db.image_quota_repo.list_today(date)
        except Exception as e:
            return error_response(str(e), status_code=500)

        items = []
        for r in records:
            key = r.quota_key
            if key.startswith("user:"):
                dimension, identifier = "user", key[len("user:") :]
            elif key.startswith("session:"):
                dimension, identifier = "session", key[len("session:") :]
            else:
                dimension, identifier = "unknown", key
            items.append(
                {
                    "quota_key": key,
                    "dimension": dimension,
                    "identifier": identifier,
                    "date": r.date,
                    "used_count": r.used_count,
                    "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                }
            )
        return {
            "date": date,
            "items": items,
            "daily_quota": self.plugin.config.get("image_gen_daily_quota", 10),
            "dimension": self.plugin.config.get("image_gen_quota_dimension", "user"),
            "admin_only": cfg_bool(self.plugin.config, "image_gen_admin_only", True),
        }

    async def reset_image_quota(self):
        """重置指定 quota_key 当日配额(删行,用量归零)。

        请求体: {"quota_key": "user:123", "date": "2026-07-07"(可选,默认今日)}
        """
        data = await request.json(default=None)
        if data is None:
            return error_response("无效的 JSON 格式", status_code=400)
        quota_key = str(data.get("quota_key", "")).strip()
        if not quota_key:
            return error_response("quota_key 不能为空", status_code=400)
        date = str(data.get("date", "")).strip() or shanghai_now_iso()[:10]
        try:
            ok = await self.plugin.db.image_quota_repo.reset(quota_key, date)
        except Exception as e:
            return error_response(str(e), status_code=500)
        if not ok:
            return error_response("指定记录不存在", status_code=404)
        return {"ok": True}

    # --- 人格 API ---

    async def list_personas(self):
        personas = await self.plugin.persona_mgr.list_personas()
        return {
            "personas": [
                {
                    "id": p.id,
                    "name": p.name,
                    "system_prompt": p.system_prompt,
                    "is_default": p.is_default,
                    "created_at": p.created_at.isoformat() if p.created_at else None,
                    "updated_at": p.updated_at.isoformat() if p.updated_at else None,
                }
                for p in personas
            ]
        }

    async def create_persona(self):
        data = await request.json(default=None)
        if data is None:
            return error_response("无效的 JSON 格式", status_code=400)
        name = data.get("name", "").strip()
        if not name:
            return error_response("名称不能为空", status_code=400)

        system_prompt = data.get("system_prompt", "")
        is_default = data.get("is_default", False)

        try:
            persona = await self.plugin.persona_mgr.create_persona(
                name, system_prompt, is_default
            )
            return {
                "persona": {
                    "id": persona.id,
                    "name": persona.name,
                    "system_prompt": persona.system_prompt,
                    "is_default": persona.is_default,
                }
            }
        except Exception as e:
            return error_response(str(e), status_code=400)

    async def update_persona(self, id):
        data = await request.json(default=None)
        if data is None:
            return error_response("无效的 JSON 格式", status_code=400)
        try:
            persona_id = int(id)
        except (ValueError, TypeError):
            return error_response("无效的人格 ID", status_code=400)

        kwargs = {}
        if "name" in data:
            kwargs["name"] = data["name"]
        if "system_prompt" in data:
            kwargs["system_prompt"] = data["system_prompt"]
        if "is_default" in data:
            kwargs["is_default"] = data["is_default"]

        persona = await self.plugin.persona_mgr.update_persona(persona_id, **kwargs)
        if persona is None:
            return error_response("人格不存在", status_code=404)

        return {
            "persona": {
                "id": persona.id,
                "name": persona.name,
                "system_prompt": persona.system_prompt,
                "is_default": persona.is_default,
            }
        }

    async def delete_persona(self, id):
        try:
            persona_id = int(id)
        except (ValueError, TypeError):
            return error_response("无效的人格 ID", status_code=400)
        ok = await self.plugin.persona_mgr.delete_persona(persona_id)
        if not ok:
            return error_response("人格不存在", status_code=404)
        return {"ok": True}

    async def set_default_persona(self, id):
        try:
            persona_id = int(id)
        except (ValueError, TypeError):
            return error_response("无效的人格 ID", status_code=400)
        ok = await self.plugin.persona_mgr.set_default(persona_id)
        if not ok:
            return error_response("人格不存在", status_code=404)
        return {"ok": True}

    # --- 会话 API ---

    async def list_sessions(self):
        page = request.query.get("page", 1, type=int)
        page_size = request.query.get("page_size", 50, type=int)
        if page < 1 or page_size < 1:
            return error_response("分页参数必须大于零", status_code=400)
        page_size = min(page_size, 200)
        query = request.query.get("query", "").strip()[:512]
        kind = request.query.get("kind", "")
        sessions, total = await self.plugin.context_mgr.repo.list_sessions(
            page, page_size, query=query, kind=kind
        )
        # 批量查询归档数量（单次 GROUP BY 查询，避免 N+1）
        session_keys = [s["session_key"] for s in sessions]
        try:
            archive_counts = (
                await self.plugin.db.archived_session_repo.count_by_session_keys(
                    session_keys
                )
            )
        except Exception:
            archive_counts = {}
        for s in sessions:
            s["archive_count"] = archive_counts.get(s["session_key"], 0)
        return {
            "sessions": sessions,
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    async def get_session(self, key):
        repo = self.plugin.context_mgr.repo
        try:
            messages = await repo.get_context(key)
            page = await asyncio.to_thread(
                history_page, messages, request.query.get("before", "")
            )
            del messages
        except HistoryError as exc:
            return error_response(str(exc), status_code=exc.status_code)
        except json.JSONDecodeError:
            return error_response("消息记录无法读取。", status_code=500)
        prompt_tokens, completion_tokens = await repo.get_token_usage(key)
        return {
            **page,
            "session_key": key,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }

    async def get_history_image(self):
        key = request.query.get("key", "")
        archive_id = request.query.get("archive", "")
        index = request.query.get("index", -1, type=int)
        part = request.query.get("part", -1, type=int)
        stamp = request.query.get("stamp", "")
        size = request.query.get("size", "thumbnail")
        if not (0 < len(key) <= 512 and index >= 0 and part >= 0) or size not in (
            "thumbnail",
            "original",
        ):
            return error_response("图片参数无效。", status_code=400)
        try:
            async with self._history_image_slots:
                if archive_id:
                    archive = await self._get_history_archive(key, archive_id)
                    messages = await asyncio.to_thread(
                        json.loads, archive.messages_json
                    )
                else:
                    messages = await self.plugin.context_mgr.repo.get_context(key)
                image = await asyncio.to_thread(
                    history_image_part, messages, index, part, stamp
                )
                del messages
                return {
                    "url": await history_image_url(
                        image, self.plugin.db.image_repo, size == "thumbnail"
                    )
                }
        except HistoryError as exc:
            return error_response(str(exc), status_code=exc.status_code)
        except (json.JSONDecodeError, TypeError):
            return error_response("消息记录无法读取。", status_code=500)

    async def clear_session(self, key):
        """清空指定会话的上下文并归零 Token 计数（保留会话行，对应 /clear）。

        状态清理由 context_mgr.clear_session_state 在会话锁内完成
        （含 in-flight 缓冲与会话级缓存），Web 层不再自行操作各仓库。
        """
        cleared = await self.plugin.context_mgr.clear_session_state(key)
        return {"ok": True, "cleared_messages": cleared}

    async def delete_session(self, key):
        """删除会话行。记忆与归档不随会话删除，保留以供后续会话复用。"""
        deleted = await self.plugin.context_mgr.clear_session_state(key, delete=True)
        if deleted == -1:
            return error_response("会话不存在", status_code=404)
        return {"ok": True}

    async def list_utility_sessions(self):
        keys = (
            self.plugin.diagnostics.keys()
            | await self.plugin.db.utility_repo.session_keys()
        )
        return {"sessions": [{"session_key": key} for key in sorted(keys)]}

    async def _utility_origins(self, key: str) -> list[str]:
        if len(key) > 512:
            return []
        origins = self.plugin.diagnostics.origins(key)
        origins.update(await self.plugin.db.utility_repo.origins(key))
        # 只并入持久化注册表里 canonical 匹配（key==umo）的来源；旧注册表
        # 条目（key != umo）记录的来源属于另一会话作用域，不并入，
        # 避免旧会话的规则/提醒页串到别的会话。
        proactive = self._get_proactive_mgr()
        get_settings = getattr(proactive, "get_session_settings", None)
        settings = get_settings(key) if callable(get_settings) else None
        registered = settings.get("umo") if isinstance(settings, dict) else None
        if registered and registered == key:
            origins.add(registered)
        return sorted(umo for umo in origins if umo and len(umo) <= 1024)

    async def get_utility(self, key):
        origins = await self._utility_origins(key)
        selected = request.query.get("umo", "")
        umo = (
            selected
            if selected in origins
            else (origins[0] if len(origins) == 1 and not selected else "")
        )
        result = {"origins": origins, "umo": umo}
        if not umo:
            return result
        repo = self.plugin.db.utility_repo
        policy = await repo.get_policy(umo)
        active = await self.plugin.persona_mgr.get_active_persona(umo)
        return {
            **result,
            "policy": {
                "persona_id": policy.persona_id if policy else None,
                "effective_persona": active.name,
                "reply_instructions": policy.reply_instructions if policy else "",
                "quiet_start": policy.quiet_start if policy else "",
                "quiet_end": policy.quiet_end if policy else "",
                "digest_enabled": bool(policy and policy.digest_enabled),
            },
            "diagnostics": self.plugin.diagnostics.recent(key, umo),
            "reminders": [
                {
                    "id": row.id,
                    "text": row.text,
                    "status": row.status,
                    "status_label": REMINDER_STATUS.get(row.status, row.status),
                    "due_at": row.due_at.replace(tzinfo=timezone.utc)  # noqa: UP017
                    .astimezone(SHANGHAI_TZ)
                    .isoformat(),
                }
                for row in await repo.list_reminders(key, umo=umo)
            ],
        }

    async def update_policy(self, key):
        data = await request.json(default=None)
        if not isinstance(data, dict):
            return error_response("无效的设置", status_code=400)
        umo = data.get("umo")
        if not isinstance(umo, str) or umo not in await self._utility_origins(key):
            return error_response("请选择已识别的会话来源", status_code=400)
        persona_id = data.get("persona_id")
        if persona_id is not None and (
            type(persona_id) is not int
            or not 0 < persona_id <= 2147483647
            or not await self.plugin.db.persona_repo.get_by_id(persona_id)
        ):
            return error_response("所选人格不存在", status_code=400)
        start, end = data.get("quiet_start", ""), data.get("quiet_end", "")
        if (
            not all(
                isinstance(val, str)
                and (not val or re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", val))
                for val in (start, end)
            )
            or bool(start) != bool(end)
            or (start and start == end)
        ):
            return error_response(
                "请填写两个不同的免打扰时间，或同时留空", status_code=400
            )
        instructions = data.get("reply_instructions", "")
        if not isinstance(instructions, str) or len(instructions) > 2000:
            return error_response("回复规则最多 2000 字", status_code=400)
        digest = data.get("digest_enabled", False)
        if type(digest) is not bool or (
            digest and umo.split(":", 2)[1:2] != ["GroupMessage"]
        ):
            return error_response("只有群聊能开启摘要", status_code=400)
        await self.plugin.db.utility_repo.set_policy(
            key,
            umo,
            persona_id=persona_id,
            quiet_start=start,
            quiet_end=end,
            digest_enabled=digest,
            reply_instructions=instructions.strip(),
        )
        return {"ok": True}

    async def cancel_reminder(self, key, id):
        data = await request.json(default=None)
        umo = data.get("umo") if isinstance(data, dict) else None
        if (
            not isinstance(umo, str)
            or umo not in await self._utility_origins(key)
            or not re.fullmatch(r"[0-9a-f]{12}", id)
        ):
            return error_response("无效的会话或提醒编号", status_code=400)
        if not await self.plugin.db.utility_repo.transition(
            key, id, "pending", "cancelled", umo=umo
        ):
            return error_response("没有这条待发提醒，或它已开始发送", status_code=409)
        return {"ok": True}

    async def llm_preview(self, key):
        """返回有界的模型输入预览。

        直接读取数据库原始行（image_ref 不解析、Base64 不进入响应），
        交给 :meth:`plugin.prepare_history_for_model` 以 preview 模式重建
        模型输入（observed→user、模态过滤、历史图片占位、Token 截断），
        再由 Web 层折叠媒体、截断超长文本并限制条数后返回。

        System prompt 仅展示人格与会话规则；环境只补充运行时缓存的
        群名/昵称（如有），时间与记忆等注入内容不在预览范围内
        （见响应中的 preview_limits）。
        """
        try:
            raw_rows = await self.plugin.context_mgr.repo.get_context(key)

            origins = await self._utility_origins(key)
            selected = request.query.get("umo", "")
            umo = (
                selected
                if selected in origins
                else (origins[0] if not selected and len(origins) == 1 else None)
            )

            # 模型（含回退候选）与能力
            providers = []
            provider = None
            try:
                providers = self.plugin._get_chat_providers_with_fallback(umo)
                provider = providers[0] if providers else None
            except Exception:
                pass
            modalities = []
            try:
                modalities = await self.plugin.context_mgr.get_modalities(provider)
            except Exception:
                pass

            contexts, stats = await self.plugin.prepare_history_for_model(
                raw_rows, provider, preview=True
            )

            system_prompt = ""
            try:
                system_prompt = await self.plugin.persona_mgr.get_system_prompt(
                    umo or ""
                )
            except Exception:
                pass

            # 工具列表：仅当所选 Provider 支持工具调用时才列出
            tool_names = []
            if provider and "tool_use" in modalities:
                try:
                    tool_set = await self.plugin.build_chat_tools()
                    if tool_set and not tool_set.empty():
                        tool_names = sorted(tool_set.names())
                except Exception:
                    pass

            from ..context.token_counter import TokenEstimator

            estimated_tokens = TokenEstimator().estimate_prompt(system_prompt, contexts)

            previewed = _redact_preview_contexts(contexts)
            return {
                "session_key": key,
                "umo": umo,
                "origins": origins,
                "provider": (
                    str(provider.meta().id)
                    if provider and hasattr(provider, "meta")
                    else None
                ),
                "modalities": modalities,
                "system_prompt": _preview_truncate(system_prompt, 16000),
                "system_prompt_length": len(system_prompt),
                "environment": _cached_group_identity(self.plugin, key),
                "contexts": previewed,
                "context_count": len(contexts),
                "preview_messages": len(previewed),
                "omitted_messages": max(len(contexts) - len(previewed), 0),
                "tools": tool_names,
                "tool_count": len(tool_names),
                "estimated_tokens": estimated_tokens,
                "filter_summary": _preview_filter_summary(stats),
                "preview_limits": {
                    "max_messages": _PREVIEW_MAX_MESSAGES,
                    "max_text_chars": _PREVIEW_MAX_TEXT_CHARS,
                    "media": "占位显示，不解析图片或音频",
                },
            }
        except Exception as e:
            logger.error(f"LLM 预览异常: {e}\n{traceback.format_exc()}")
            return error_response(str(e), status_code=500)

    # --- 归档会话 API ---

    async def list_archives(self, key):
        """列出指定会话的所有归档"""
        archives = await self.plugin.db.archived_session_repo.list_by_session_key(key)
        return {
            "archives": [
                {
                    "id": a.id,
                    "title": a.title or "未命名",
                    "message_count": a.message_count,
                    "created_at": a.created_at.isoformat() if a.created_at else None,
                    "updated_at": a.updated_at.isoformat() if a.updated_at else None,
                }
                for a in archives
            ]
        }

    async def _get_history_archive(self, key, id):
        if not re.fullmatch(r"[0-9]{1,10}", id) or not 0 < int(id) <= 2147483647:
            raise HistoryError("无效的归档 ID")
        archive = await self.plugin.db.archived_session_repo.get_by_id(int(id))
        if not archive:
            raise HistoryError("归档不存在", 404)
        if archive.session_key != key:
            raise HistoryError("归档不属于此会话", 403)
        return archive

    async def get_archive(self, key, id):
        """Browse an archive without expanding its images.

        Args:
            key: Session key owning the archive.
            id: Archive identifier from the route.

        Returns:
            Archive metadata and a page of messages, or an error response.
        """
        try:
            archive = await self._get_history_archive(key, id)
            messages = await asyncio.to_thread(json.loads, archive.messages_json)
            page = await asyncio.to_thread(
                history_page, messages, request.query.get("before", "")
            )
        except HistoryError as exc:
            return error_response(str(exc), status_code=exc.status_code)
        except (json.JSONDecodeError, TypeError):
            return error_response("归档消息数据损坏，无法解析", status_code=500)

        return {
            **page,
            "id": archive.id,
            "session_key": archive.session_key,
            "title": archive.title or "未命名",
            "created_at": archive.created_at.isoformat()
            if archive.created_at
            else None,
            "updated_at": archive.updated_at.isoformat()
            if archive.updated_at
            else None,
        }

    async def copy_archive(self, key, id):
        if not re.fullmatch(r"[0-9]{1,10}", id) or not 0 < int(id) <= 2147483647:
            return error_response("无效的归档 ID", status_code=400)
        async with self.plugin.context_mgr.get_session_lock(key):
            try:
                archive = await self.plugin.db.archived_session_repo.copy_archive(
                    key, int(id)
                )
            except (ValueError, TypeError):
                return error_response("归档消息数据损坏，无法复制", status_code=422)
        if archive is None:
            return error_response("此会话下没有该归档", status_code=404)
        return {"ok": True, "id": archive.id, "title": archive.title}

    async def restore_archive(self, key, id):
        """恢复归档会话到活跃状态（校验、交换与缓冲重置均在会话锁内完成）。

        context_mgr.restore_session_archive 先验证归档 JSON 完整性再执行
        不可逆交换；异常映射：ValueError → 422（数据损坏），
        LookupError → 404，PermissionError → 403。
        """
        try:
            archive_id = int(id)
        except (ValueError, TypeError):
            return error_response("无效的归档 ID", status_code=400)

        try:
            title = await self.plugin.context_mgr.restore_session_archive(
                key, archive_id
            )
        except ValueError:
            return error_response("归档消息数据损坏，无法恢复", status_code=422)
        except LookupError:
            return error_response("归档不存在", status_code=404)
        except PermissionError:
            return error_response("归档不属于此会话", status_code=403)

        return {"ok": True, "title": title or "未命名"}

    async def delete_archive(self, key, id):
        """删除归档会话"""
        try:
            archive_id = int(id)
        except (ValueError, TypeError):
            return error_response("无效的归档 ID", status_code=400)

        async with self.plugin.context_mgr.get_session_lock(key):
            archive = await self.plugin.db.archived_session_repo.get_by_id(archive_id)
            if not archive:
                return error_response("归档不存在", status_code=404)
            if archive.session_key != key:
                return error_response("归档不属于此会话", status_code=403)
            ok = await self.plugin.db.archived_session_repo.delete(archive_id)
            if not ok:
                return error_response("归档不存在", status_code=404)
            return {"ok": True}

    # --- 配置 API ---

    async def get_config(self):
        config_data = {}
        for key in self._CONFIG_KEYS:
            if key in self._SENSITIVE_KEYS:
                config_data[key] = ""
                config_data[f"{key}_set"] = bool(self.plugin.config.get(key))
            else:
                config_data[key] = self.plugin.config.get(key)
        return config_data

    async def update_config(self):
        data = await request.json(default=None)
        if not isinstance(data, dict):
            return error_response("无效的 JSON 格式", status_code=400)

        updates = {}
        for key in self._CONFIG_KEYS:
            if key not in data:
                continue
            value = data[key]
            if key in self._SENSITIVE_KEYS and not str(value or "").strip():
                continue
            error = self._validate_config_value(key, value)
            if error:
                return error_response(error, status_code=400)
            updates[key] = float(value) if key in self._CONFIG_FLOATS else value

        if not updates:
            return {"ok": True}
        async with self._config_lock:
            missing = object()
            snapshot = {key: self.plugin.config.get(key, missing) for key in updates}
            for key, value in updates.items():
                self.plugin.config[key] = value
            try:
                await asyncio.to_thread(self.plugin.config.save_config)
            except Exception as e:
                # 保存失败即回滚内存值，避免"接口成功但改动未持久化"的假象
                for key, value in snapshot.items():
                    if value is missing:
                        self.plugin.config.pop(key, None)
                    else:
                        self.plugin.config[key] = value
                logger.error(
                    f"[ChatEngine] Configuration could not be written: {type(e).__name__}"
                )
                return error_response("配置保存失败，修改未生效", status_code=500)
            await self._apply_runtime_changes(frozenset(updates))

        return {"ok": True}

    async def _apply_runtime_changes(self, changed: frozenset) -> None:
        """只重载受本次改动影响的运行时组件，无关组件不做额外重建。"""
        if changed & self._COMPRESS_KEYS:
            self.plugin.context_mgr.reload_compressor()
        if changed & self._DEBOUNCE_KEYS:
            await self._apply_debounce_change()

    async def _apply_debounce_change(self):
        """按最新配置确保或停用消息抖动管理器。"""
        from ..debounce.manager import MessageDebouncer

        if cfg_bool(self.plugin.config, "enable_message_debounce", False):
            if self.plugin.debouncer:
                # 确保抖动器使用最新 config 引用
                self.plugin.debouncer.config = self.plugin.config
            else:
                try:
                    self.plugin.debouncer = MessageDebouncer(
                        config=self.plugin.config,
                        process_fn=self.plugin._process_debounced_messages,
                    )
                    logger.info("[ChatEngine] 消息抖动已通过 WebUI 启用")
                except Exception as e:
                    logger.warning(f"[ChatEngine] 消息抖动初始化失败: {e}")
        elif self.plugin.debouncer:
            try:
                # close() 内部会先 flush_all() 再等待进行中的任务完成
                await self.plugin.debouncer.close()
            except Exception:
                pass
            self.plugin.debouncer = None
            logger.info("[ChatEngine] 消息抖动已通过 WebUI 禁用")

    # --- 工具 API ---

    async def list_tools(self):
        tools = await self.plugin.tool_mgr.get_all_tools_info()
        active = await self.plugin.build_chat_tools()
        effective = set(active.names()) if active else set()
        return {
            "tools": [
                {**item, "effective": item["name"] in effective} for item in tools
            ]
        }

    async def refresh_tools(self):
        tools = await self.plugin.tool_mgr.refresh_tools()
        return {"tools": tools, "count": len(tools)}

    async def enable_tool(self, name):
        await self.plugin.tool_mgr.enable_tool(name)
        return {"ok": True}

    async def disable_tool(self, name):
        await self.plugin.tool_mgr.disable_tool(name)
        return {"ok": True}

    # --- 记忆 API ---

    async def list_short_term_memories(self, key):
        mgr = self._get_memory_mgr()
        if not mgr:
            return {"memories": []}
        try:
            memories = await mgr.list_short_term(key)
            return {"memories": memories}
        except Exception as e:
            return error_response(str(e), status_code=500)

    async def list_long_term_memories(self, key):
        mgr = self._get_memory_mgr()
        if not mgr:
            return {"memories": []}
        try:
            memories = await mgr.list_long_term(key)
            return {"memories": memories}
        except Exception as e:
            return error_response(str(e), status_code=500)

    async def add_short_term_memory(self, key):
        mgr = self._get_memory_mgr()
        if not mgr:
            return error_response("记忆系统未启用", status_code=400)
        data = await request.json(default=None)
        if data is None:
            return error_response("无效的 JSON 格式", status_code=400)
        content = data.get("content", "").strip()
        if not content:
            return error_response("内容不能为空", status_code=400)
        try:
            mid = await mgr.save_memory(key, content, "short_term", source="manual")
            return {"ok": True, "id": mid}
        except MemoryStoreError as e:
            return _memory_error_response(e)
        except Exception as e:
            return error_response(str(e), status_code=500)

    async def add_long_term_memory(self, key):
        mgr = self._get_memory_mgr()
        if not mgr:
            return error_response("记忆系统未启用", status_code=400)
        data = await request.json(default=None)
        if data is None:
            return error_response("无效的 JSON 格式", status_code=400)
        content = data.get("content", "").strip()
        pinned = bool(data.get("pinned", False))
        if not content:
            return error_response("内容不能为空", status_code=400)
        try:
            mid = await mgr.save_memory(
                key,
                content,
                "long_term",
                source="manual",
                pinned=pinned,
            )
            return {"ok": True, "id": mid}
        except MemoryStoreError as e:
            return _memory_error_response(e)
        except Exception as e:
            return error_response(str(e), status_code=500)

    async def update_short_term_memory(self, key, id):
        mgr = self._get_memory_mgr()
        if not mgr:
            return error_response("记忆系统未启用", status_code=400)
        data = await request.json(default=None)
        if data is None:
            return error_response("无效的 JSON 格式", status_code=400)
        content = data.get("content", "").strip()
        if not content:
            return error_response("内容不能为空", status_code=400)
        try:
            ok = await mgr.update_memory(key, id, content)
            if not ok:
                return error_response("记忆不存在，或内容未变化", status_code=404)
            return {"ok": True}
        except MemoryStoreError as e:
            return _memory_error_response(e)
        except Exception as e:
            return error_response(str(e), status_code=500)

    async def update_long_term_memory(self, key, id):
        mgr = self._get_memory_mgr()
        if not mgr:
            return error_response("记忆系统未启用", status_code=400)
        data = await request.json(default=None)
        if data is None:
            return error_response("无效的 JSON 格式", status_code=400)
        content = data.get("content", "").strip()
        if not content:
            return error_response("内容不能为空", status_code=400)
        # pinned: true/false 显式设置，null/缺省表示不修改
        pinned_raw = data.get("pinned")
        pinned = bool(pinned_raw) if pinned_raw is not None else None
        try:
            ok = await mgr.update_memory(
                key,
                id,
                content,
                pinned=pinned,
            )
            if not ok:
                return error_response("记忆不存在，或内容未变化", status_code=404)
            return {"ok": True}
        except MemoryStoreError as e:
            return _memory_error_response(e)
        except Exception as e:
            return error_response(str(e), status_code=500)

    async def delete_short_term_memory(self, key, id):
        mgr = self._get_memory_mgr()
        if not mgr:
            return error_response("记忆系统未启用", status_code=400)
        try:
            ok = await mgr.delete_memory(key, id, "short_term")
            if not ok:
                return error_response("记忆不存在", status_code=404)
            return {"ok": True}
        except MemoryStoreError as e:
            return _memory_error_response(e)
        except Exception as e:
            return error_response(str(e), status_code=500)

    async def delete_long_term_memory(self, key, id):
        mgr = self._get_memory_mgr()
        if not mgr:
            return error_response("记忆系统未启用", status_code=400)
        try:
            ok = await mgr.delete_memory(key, id, "long_term")
            if not ok:
                return error_response("记忆不存在", status_code=404)
            return {"ok": True}
        except MemoryStoreError as e:
            return _memory_error_response(e)
        except Exception as e:
            return error_response(str(e), status_code=500)

    # --- 主动回复 API ---

    def _proactive_running(self, mgr) -> bool:
        """管理器运行态：优先读注册表 API 的运行标志，缺省回退到配置开关。"""
        running = getattr(mgr, "_running", None)
        if running is None:
            return cfg_bool(self.plugin.config, "enable_proactive", False)
        return bool(running)

    async def list_proactive_sessions(self):
        mgr = self._get_proactive_mgr()
        if not mgr:
            return {"enabled": False, "sessions": []}
        try:
            sessions = await mgr.list_sessions()
        except Exception as e:
            return error_response(str(e), status_code=500)
        return {"enabled": self._proactive_running(mgr), "sessions": sessions}

    async def _set_proactive_rule(self, key, rule):
        """按 canonical key+UMO 设置单条主动回复规则。

        只有 UMO 形态的会话键（key 即会话来源）且管理器正在运行时才允许；
        旧键（非 UMO 形态）一律拒绝，绝不点亮真实生效的自动触发开关。
        尚未注册的键先登记一次来源；已注册的键不重复登记——
        register_session 会刷新 last_message_at，重登记等于清掉超时计时。
        """
        mgr = self._get_proactive_mgr()
        if not mgr or not self._proactive_running(mgr):
            return error_response(
                "主动回复未运行，请先在设置里启用并重启插件", status_code=400
            )
        data = await request.json(default=None)
        if not isinstance(data, dict):
            return error_response("无效的 JSON 格式", status_code=400)
        enabled = data.get("enabled")
        if type(enabled) is not bool:
            return error_response("无效的开关状态", status_code=400)
        umo = data.get("umo")
        segments = key.split(":", 2)
        if (
            umo != key
            or len(segments) < 3
            or segments[1] not in ("GroupMessage", "FriendMessage", "OtherMessage")
        ):
            return error_response(
                "仅当前会话来源（UMO 键）可以开启规则；旧会话键不支持",
                status_code=400,
            )
        if umo not in await self._utility_origins(key):
            return error_response(
                "请先在目标会话发一条消息，再设置主动回复", status_code=400
            )
        if rule != "timeout" and segments[1] != "GroupMessage":
            return error_response("只有群聊能开启此规则", status_code=400)
        setter = {
            "timeout": mgr.set_timeout_enabled,
            "round": mgr.set_round_enabled,
            "ai_judge": mgr.set_ai_judge_enabled,
        }[rule]
        get_settings = getattr(mgr, "get_session_settings", None)
        registered = get_settings(key) if callable(get_settings) else None
        if not registered or registered.get("umo") != umo:
            register = getattr(mgr, "register_session", None)
            if not callable(register):
                return error_response(
                    "主动回复管理器不支持登记会话来源", status_code=500
                )
            await register(key, umo)
        try:
            await setter(key, enabled)
        except OSError:
            return error_response("主动回复规则保存失败，修改未生效", status_code=500)
        return {"ok": True}

    async def set_proactive_timeout(self, key):
        return await self._set_proactive_rule(key, "timeout")

    async def set_proactive_round(self, key):
        return await self._set_proactive_rule(key, "round")

    async def set_proactive_ai_judge(self, key):
        return await self._set_proactive_rule(key, "ai_judge")


def _keyed_route_handler(
    handler: Callable[..., Awaitable[Any]],
) -> Callable[..., Awaitable[Any]]:
    """Dispatch a session key carried as UTF-8 hex instead of a raw path."""

    async def keyed_handler(encoded_key: str, **params):
        if not re.fullmatch(r"(?:[0-9a-f]{2}){1,2048}", encoded_key):
            return error_response("无效的会话标识", status_code=400)
        try:
            key = bytes.fromhex(encoded_key).decode("utf-8")
        except UnicodeDecodeError:
            return error_response("无效的会话标识", status_code=400)
        return await handler(key, **params)

    return keyed_handler


def register_web_api_routes(plugin) -> None:
    """向 AstrBot Dashboard 注册全部插件 Web API 路由。

    注意:<path:key> 可跨 "/" 匹配,注册顺序即匹配优先级,
    更长的具体路由必须先于更短的通配路由注册。
    """
    ctx = plugin.context
    api = ChatWebAPI(plugin)

    routes = [
        # --- 人格 ---
        ("/api/personas", api.list_personas, ["GET"]),
        ("/api/personas", api.create_persona, ["POST"]),
        ("/api/personas/<id>/update", api.update_persona, ["POST"]),
        ("/api/personas/<id>/delete", api.delete_persona, ["POST"]),
        ("/api/personas/<id>/set_default", api.set_default_persona, ["POST"]),
        # --- 会话(长路由在前,通配在后) ---
        ("/api/utility/sessions", api.list_utility_sessions, ["GET"]),
        ("/api/sessions/<path:key>/utility", api.get_utility, ["GET"]),
        ("/api/sessions/<path:key>/policy", api.update_policy, ["POST"]),
        (
            "/api/sessions/<path:key>/reminders/<id>/cancel",
            api.cancel_reminder,
            ["POST"],
        ),
        ("/api/sessions/<path:key>/archives/<id>/copy", api.copy_archive, ["POST"]),
        ("/api/sessions/<path:key>/llm-preview", api.llm_preview, ["GET"]),
        (
            "/api/sessions/<path:key>/archives/<id>/restore",
            api.restore_archive,
            ["POST"],
        ),
        ("/api/sessions/<path:key>/archives/<id>/delete", api.delete_archive, ["POST"]),
        ("/api/sessions/<path:key>/archives/<id>", api.get_archive, ["GET"]),
        ("/api/sessions/<path:key>/archives", api.list_archives, ["GET"]),
        ("/api/sessions/<path:key>/clear", api.clear_session, ["POST"]),
        ("/api/sessions/<path:key>/delete", api.delete_session, ["POST"]),
        ("/api/sessions/<path:key>", api.get_session, ["GET"]),
        ("/api/sessions", api.list_sessions, ["GET"]),
        ("/api/history-image", api.get_history_image, ["GET"]),
        # --- 配置 ---
        ("/api/config", api.get_config, ["GET"]),
        ("/api/config/update", api.update_config, ["POST"]),
        # --- 工具 ---
        ("/api/tools", api.list_tools, ["GET"]),
        ("/api/tools/refresh", api.refresh_tools, ["POST"]),
        ("/api/tools/<name>/enable", api.enable_tool, ["POST"]),
        ("/api/tools/<name>/disable", api.disable_tool, ["POST"]),
        # --- 记忆(带 id 的长路由在前) ---
        (
            "/api/memories/<path:key>/short/<id>/update",
            api.update_short_term_memory,
            ["POST"],
        ),
        (
            "/api/memories/<path:key>/short/<id>/delete",
            api.delete_short_term_memory,
            ["POST"],
        ),
        (
            "/api/memories/<path:key>/long/<id>/update",
            api.update_long_term_memory,
            ["POST"],
        ),
        (
            "/api/memories/<path:key>/long/<id>/delete",
            api.delete_long_term_memory,
            ["POST"],
        ),
        ("/api/memories/<path:key>/short", api.list_short_term_memories, ["GET"]),
        ("/api/memories/<path:key>/long", api.list_long_term_memories, ["GET"]),
        ("/api/memories/<path:key>/short", api.add_short_term_memory, ["POST"]),
        ("/api/memories/<path:key>/long", api.add_long_term_memory, ["POST"]),
        # --- 主动回复 ---
        ("/api/proactive/sessions", api.list_proactive_sessions, ["GET"]),
        ("/api/proactive/<path:key>/timeout", api.set_proactive_timeout, ["POST"]),
        ("/api/proactive/<path:key>/round", api.set_proactive_round, ["POST"]),
        ("/api/proactive/<path:key>/ai_judge", api.set_proactive_ai_judge, ["POST"]),
        # --- 图片配额 ---
        ("/api/image-quota", api.list_image_quota, ["GET"]),
        ("/api/image-quota/reset", api.reset_image_quota, ["POST"]),
    ]

    # 路由必须以插件名为前缀:Dashboard 按 /<plugin_name>/<route> 全路径匹配转发请求,
    # 而 View 端 bridge endpoint 不含插件名(bridge channel 名 astrbot-plugin-page
    # 属线上协议,框架改名后保持不变)。
    prefix = f"/{plugin.name}"
    for route, handler, methods in routes:
        ctx.register_web_api(
            f"{prefix}{route}", handler, methods, f"ChatEngine {route}"
        )
        if "/<path:key>" in route:
            keyed_route = route.replace("/api/", "/api/keyed/", 1).replace(
                "<path:key>", "<encoded_key>"
            )
            ctx.register_web_api(
                f"{prefix}{keyed_route}",
                _keyed_route_handler(handler),
                methods,
                f"ChatEngine {keyed_route}",
            )
