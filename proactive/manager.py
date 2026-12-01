"""Proactive reply manager — scheduled, timeout, and round-based proactive messages."""

import asyncio
import json
import random
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path

from astrbot.api import logger

from ..context.diagnostics import ReplyDiagnostics
from ..context.semantics import GROUP_MESSAGE_HEADER_GUIDANCE
from ..utils import SHANGHAI_TZ as _SHANGHAI_TZ
from ..utils import format_current_time
from ..utils import shanghai_now_iso as _shanghai_now_iso
from ..utils.config import cfg_bool, cfg_int

PROACTIVE_SYSTEM_SUFFIX_PRIVATE = """

You are proactively sending a message to the user. This is NOT a response to their message.
Based on the conversation history, memories, and trigger reason, generate a natural, brief message.

Guidelines:
- Keep it to 3-5 short sentences
- Be casual and natural
- Reference something specific from context or memory if relevant
- Don't be pushy or annoying
- Match the tone of your persona
- Do NOT mention that this is a proactive/system-triggered message
"""

_GROUP_ADDRESSEE_GUIDANCE = (
    f"{GROUP_MESSAGE_HEADER_GUIDANCE}\n\n"
    "Use the trusted message headers to identify who is being addressed. "
    "A request directed only at other members is group context, not a request to you. "
    "If the same sender clearly follows up on that request without repeating the @, "
    "keep the same addressee unless the sender redirects the request. "
    "Never answer on the addressee's behalf or speak as them. "
    "Only chime in if you have something relevant to add in your own role."
)

PROACTIVE_SYSTEM_SUFFIX_GROUP = f"""

You are proactively sending a message in a GROUP chat. This is NOT a response to anyone's message.
Based on the conversation history, memories, and trigger reason, generate a natural, brief message.

{_GROUP_ADDRESSEE_GUIDANCE}

Guidelines:
- Keep it to 1-3 short sentences — be more concise than in private chat
- Be casual and natural
- Be considerate: you are speaking in front of many people, avoid flooding the chat
- Only speak up when you genuinely have something relevant or interesting to say
- Reference something specific from recent group conversation if relevant
- Don't be pushy or annoying — silence is better than noise in a group
- Match the tone of your persona
- Do NOT mention that this is a proactive/system-triggered message
"""

AI_JUDGE_SYSTEM_PROMPT = f"""You are a "should-I-chime-in" decider in a GROUP chat. Your task is to decide whether the bot (you) should proactively send a message to chime in, based on the recent group conversation only.

{_GROUP_ADDRESSEE_GUIDANCE}

Answer YES when:
- Someone is directly asking you a question or @-mentioning you (and you haven't answered yet)
- The topic is exactly your expertise and you can add real value
- There is a natural opening to continue a joke, topic, or emotional resonance
- The conversation has stalled and you can give a helpful reply in your own role

Answer NO when:
- The only reason to speak is a request addressed to someone else or a follow-up to that request
- The topic is unrelated to you; chiming in would feel abrupt or intrusive
- People are actively chatting and don't need you
- You have nothing genuinely valuable or interesting to add
- Someone else is already answering the question

Output ONLY "YES" or "NO" — nothing else."""

_PROACTIVE_OUTPUT_FORMAT = """

Return exactly one JSON object with one key, "message". Do not add any other keys.
- To speak, return {"message": "the exact words the chat should see"}.
- If there is nothing useful to say, return {"message": null} and nothing else.
Never include private thoughts, reasoning, a trigger explanation, or a note saying you
will stay silent. Keep those out of the message as well as outside the JSON.
"""

_PRIVATE_PROACTIVE_NOTE = re.compile(
    r"</?(?:think|thinking|analysis|reasoning)\b"
    r"|(?:^|[\r\n(（\[【])[^\S\r\n]*(?:"
    r"(?:判断|分析|推理|思考(?:过程)?|内心(?:活动|独白)|reasoning|analysis|decision)[^\S\r\n]*[:：]"
    r"|(?:决定|选择)\s*(?:保持(?:安静|沉默|静默)|不(?:主动)?(?:回复|发言|插话)|沉默|静默))",
    re.IGNORECASE,
)

# 单次 LLM 调用预算（秒）：HTTP 生产守卫，超时即放弃该候选（单发不重试）
_PROACTIVE_LLM_TIMEOUT = 120.0


def _parse_proactive_message(completion: str | None) -> str:
    """Extract a chat message from the expected envelope, or keep silent."""
    if not isinstance(completion, str):
        return ""
    raw = completion.strip()
    if raw.startswith("```") and raw.endswith("\n```"):
        fence, _, body = raw.partition("\n")
        if fence.strip().lower() in ("```", "```json"):
            raw = body.removesuffix("```")
    try:
        # Keep all pairs so duplicate message keys cannot override a null decision.
        pairs = json.loads(raw, object_pairs_hook=tuple)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(pairs, tuple) or len(pairs) != 1:
        return ""
    key, message = pairs[0]
    if key != "message" or not isinstance(message, str):
        return ""
    text = message.strip()
    if _PRIVATE_PROACTIVE_NOTE.search(text) or text.strip(
        " \t\r\n()（）[]【】.。!"
    ).lower() in {
        "no_reply",
        "保持安静",
        "保持沉默",
        "不回复",
        "不发言",
        "不插话",
    }:
        return ""
    return text


class ProactiveManager:
    """主动回复管理器 — 协调定时任务、超时监控和轮数触发。

    并发约定:
    - 每个会话同一时刻至多一个自动主动回复任务（_auto_tasks 仲裁），
      判断窗口/冷却唤醒/超时/轮数触发共用该槽位，冲突时保留计数放弃本次触发
    - in-flight 仲裁仅用于派发前的短检查；生成期间不持有执行权，
      期间到达的每条用户消息递增通知代际（notification generation），
      使在途生成在下一次发送守卫处失效——普通回合始终优先于主动消息
    - 计数与冷却一律回执制：只有消息真正交到平台手里才累加/冷却/重置
    """

    def __init__(
        self,
        config: dict,
        data_dir: str,
        context,  # StarContext
        provider_getter=None,
        persona_mgr=None,
        context_mgr=None,
        memory_mgr=None,
        clean_fn: Callable[[str], str] | None = None,
        split_fn: Callable[[str], list[str]] | None = None,
        quiet_hours=None,
        scoped_provider_getter=None,
        candidates_getter: Callable[[str], list] | None = None,
        context_prefix: Callable[[str], str] | None = None,
        diagnostics: ReplyDiagnostics | None = None,
        require_key_is_umo: bool = False,
        busy_check: Callable[[str], bool] | None = None,
        send_chain: Callable[[str, list], Awaitable[bool]] | None = None,
    ):
        self.config = config
        self.data_dir = data_dir
        self._context = context
        self._provider_getter = provider_getter
        self._scoped_provider_getter = scoped_provider_getter
        # 候选 Provider 列表（sync umo -> list）：生成失败逐个回退
        self._candidates_getter = candidates_getter
        # 会话上下文前缀（sync session_key -> str，如群信息缓存），注入 system prompt
        self._context_prefix = context_prefix
        self._diagnostics = diagnostics
        # exact 模式（生产）：注册键 == 会话记录的 umo 才允许自动触发，
        # 旧注册表条目保留但不自动启用/发送；默认关闭以兼容既有单测桩
        self._require_key_is_umo = require_key_is_umo
        # 派发前忙碌检查（sync session_key -> bool，如防抖缓冲仍有待处理消息）
        self._busy_check = busy_check
        # 共享发送通道（async (umo, components) -> bool）：与主发送路径同一传输；
        # 未提供时回退 StarContext.send_message
        self._send_chain_fn = send_chain
        self._quiet_hours = quiet_hours
        self._persona_mgr = persona_mgr
        self._context_mgr = context_mgr
        self._memory_mgr = memory_mgr
        self._clean_fn = clean_fn
        self._split_fn = split_fn

        self._registry_dir = Path(data_dir) / "proactive"
        self._registry_dir.mkdir(parents=True, exist_ok=True)
        self._registry_path = self._registry_dir / "registry.json"
        # {session_key: {umo, timeout_enabled, round_enabled, round_count,
        #   last_message_at, consecutive_proactive_count}}
        self._sessions: dict[str, dict] = {}

        self._cooldown_wakeup_tasks: dict[str, asyncio.Task] = {}
        self._judge_window_tasks: dict[str, asyncio.Task] = {}
        self._auto_tasks: dict[str, asyncio.Task] = {}
        self._monitor_task: asyncio.Task | None = None
        self._running = False
        self._closed = False
        self._registry_dirty = False
        self._registry_revision = 0
        self._registry_lock = asyncio.Lock()
        self._settings_lock = asyncio.Lock()
        # 通知代际：每条新用户消息递增，使生成中的主动回复失效（运行期状态，不持久化）
        self._notification_generations: dict[str, int] = {}

    # 配置读取辅助

    def _cfg_int(self, key: str, default: int) -> int:
        return cfg_int(self.config, key, default)

    def _cfg_bool(self, key: str, default: bool) -> bool:
        return cfg_bool(self.config, key, default)

    # 诊断辅助（尽力而为，绝不影响发送路径）

    def _begin_trace(self, session_key: str, umo: str) -> dict | None:
        if self._diagnostics is None:
            return None
        try:
            return self._diagnostics.begin(session_key, umo, "")
        except Exception:
            return None

    def _note(self, row: dict | None, status: str) -> None:
        if row is None:
            return
        try:
            ReplyDiagnostics.note(row, status)
        except Exception:
            pass

    # 通知代际（普通回合使在途主动生成失效）

    def _bump_notification_generation(self, session_key: str) -> None:
        self._notification_generations[session_key] = (
            self._notification_generations.get(session_key, 0) + 1
        )

    def _notification_generation_start(self, session_key: str) -> int:
        return self._notification_generations.get(session_key, 0)

    def _notification_invalid(self, session_key: str, gen: int) -> bool:
        return self._notification_generations.get(session_key, 0) != gen

    # 自动任务派发（每会话唯一）

    def _spawn_auto(self, session_key: str, coro) -> bool:
        """启动会话唯一的自动主动回复任务。

        Returns:
            是否成功占用槽位。False 表示已有自动任务在跑或已关闭，
            调用方必须保留累计计数（不得预先清零），等下次触发。
        """
        if self._closed:
            coro.close()
            return False
        existing = self._auto_tasks.get(session_key)
        if existing is not None and not existing.done():
            coro.close()
            return False

        def _done(task: asyncio.Task) -> None:
            if self._auto_tasks.get(session_key) is task:
                self._auto_tasks.pop(session_key, None)

        task = asyncio.create_task(coro)
        self._auto_tasks[session_key] = task
        task.add_done_callback(_done)
        return True

    def _auto_trigger_allowed(self, session_key: str, session: dict) -> bool:
        """自动触发前的注册键校验。

        exact 模式（生产）下仅当注册键 == 会话记录的 umo（即调用方按当前
        canonical 键注册）才允许自动触发；旧注册表条目原样保留（不删除、
        WebUI 仍可见），但绝不自动启用或发送。
        """
        if not self._require_key_is_umo:
            return True
        return session_key == session.get("umo", "")

    def _is_group_session(self, session_key: str, umo: str | None = None) -> bool:
        """群聊判定：优先按 canonical UMO 的消息类型段，FriendMessage
        （私聊）绝不算群聊；非 UMO 形态的键退回 :private: 标记。"""
        source = umo or session_key
        kind = source.split(":", 2)[1:2]
        if kind in (["GroupMessage"], ["FriendMessage"], ["OtherMessage"]):
            return kind == ["GroupMessage"]
        return ":private:" not in session_key

    # 初始化与持久化

    async def initialize(self):
        """加载会话注册表，启动后台监控。"""
        await asyncio.to_thread(self._load_registry)
        if self._cfg_bool("enable_proactive", False):
            self._running = True
            self._monitor_task = asyncio.create_task(self._timeout_monitor())
            logger.info("[Proactive] 主动回复已启用")
        else:
            logger.info("[Proactive] 主动回复未启用")

    def _load_registry(self):
        try:
            loaded = json.loads(self._registry_path.read_text("utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            logger.exception("[Proactive] Could not read the session registry")
            return
        if isinstance(loaded, dict):
            self._sessions = {
                key: entry for key, entry in loaded.items() if isinstance(entry, dict)
            }

    def _write_registry(self, text: str) -> None:
        temp = self._registry_path.with_suffix(".tmp")
        temp.write_text(text, "utf-8")
        temp.replace(self._registry_path)

    async def _save_registry(self) -> bool:
        async with self._registry_lock:
            revision = self._registry_revision
            text = json.dumps(self._sessions, ensure_ascii=False, indent=2)
            task = asyncio.create_task(asyncio.to_thread(self._write_registry, text))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # Keep the writer serialized until the filesystem operation finishes.
                await asyncio.gather(task, return_exceptions=True)
                raise
            except OSError:
                self._registry_dirty = True
                logger.exception("[Proactive] Could not persist the session registry")
                return False
            self._registry_dirty = self._registry_revision != revision
            return True

    def _mark_dirty(self):
        self._registry_revision += 1
        self._registry_dirty = True

    async def _flush_registry(self):
        """将脏数据立即写入磁盘；无变更时跳过。"""
        if self._registry_dirty:
            await self._save_registry()

    def _get_or_create_session(self, session_key: str, umo: str | None = None) -> dict:
        if session_key not in self._sessions:
            self._sessions[session_key] = {
                "umo": umo or "",
                "timeout_enabled": False,
                "round_enabled": False,
                "round_count": 0,
                "last_message_at": _shanghai_now_iso(),
                "consecutive_proactive_count": 0,
                "ai_judge_enabled": False,
                "ai_judge_count": 0,
                "ai_judge_cooldown_until": "",  # ISO 时间戳，空表示未冷却
            }
        else:
            if umo:
                self._sessions[session_key]["umo"] = umo
        return self._sessions[session_key]

    # 会话管理

    async def register_session(self, session_key: str, umo: str):
        """注册/更新会话（每次收到消息时调用）。

        注册表以调用方提供的 canonical key 为准，管理器不做任何键变换。
        """
        self._get_or_create_session(session_key, umo)
        self._sessions[session_key]["last_message_at"] = _shanghai_now_iso()
        self._mark_dirty()

    async def on_message(
        self, session_key: str, is_active: bool = False, *, observed: bool = False
    ):
        """收到消息时调用：更新活动时间戳 + 重置连续主动计数 + 递增通知代际
        + 检查 AI 判断/轮数触发。

        活动与触发分开表达：
        - 活动（时间戳刷新、连续主动计数清零、通知代际递增）对一切消息生效；
        - 触发（AI 判断/轮数计数）只对未触发普通回复的消息计数。

        Args:
            is_active: True 表示触发一次普通回复的消息（@bot/私聊，走 debounce
                或直连回复），AI 判断不应计数（避免与主动回复冲突）。
            observed: True 表示已记录到上下文的被动旁观群聊发言（未触发回复），
                判断计数委托 on_observed_message。生产推荐分开调用：
                被动记录前先 on_message(key, observed=False)（活动/代际/轮数，
                不受记录锁阻塞），实际持久化后再调 on_observed_message(key)
                （仅判断计数），避免重复通知。
        """
        session = self._sessions.get(session_key)
        if not session:
            return

        session["last_message_at"] = _shanghai_now_iso()

        # 用户主动发言 → 重置连续主动回复计数
        if session.get("consecutive_proactive_count", 0) != 0:
            session["consecutive_proactive_count"] = 0
            self._mark_dirty()

        # 新用户消息使在途的自动主动回复失效（普通回合优先于生成中的主动消息）
        self._bump_notification_generation(session_key)

        is_group = self._is_group_session(session_key, session.get("umo", ""))

        # AI 判断触发 — 兼容路径：observed=True 委托 on_observed_message
        # （仅累计判断计数；活动/代际/轮数仍由本方法的其余部分处理，
        # 与调用方直接分别调用两种入口的效果一致）
        if is_group and observed and not is_active:
            await self.on_observed_message(session_key)

        # 轮数触发 — 仅群聊（私聊每条都触发回复，无需轮数触发）
        if is_group and session.get("round_enabled"):
            interval = self._cfg_int("proactive_round_interval", 0)
            if interval > 0:
                session["round_count"] = session.get("round_count", 0) + 1
                if session["round_count"] >= interval:
                    reason = f"已收到 {interval} 条消息，触发轮数主动回复"
                    if not self._spawn_auto(
                        session_key,
                        self._auto_round_trigger(
                            session_key,
                            reason,
                            self._notification_generation_start(session_key),
                        ),
                    ):
                        # 已有自动任务在跑：保留累计计数，等下次消息重新触发
                        self._mark_dirty()
                        return
                    return

        self._mark_dirty()

    async def on_observed_message(self, session_key: str):
        """被动旁观消息已实际持久化后的通知：仅累计 AI 判断计数。

        与 on_message 分离的原因：被动记录在 context 会话锁内完成，而主动
        发送的投递段同样持有该锁——锁内/锁后才做活动通知，代际失效会被
        发送方阻塞到投递完成。活动类通知（时间戳、连续计数清零、通知代际
        递增、轮数计数）由调用方在被动记录前经 on_message(key, observed=False)
        提前完成；本方法只做触发类计数（判断窗口），不重复通知。

        Args:
            session_key: 调用方提供的 canonical 会话键。
        """
        session = self._sessions.get(session_key)
        if not session:
            return
        if not self._is_group_session(session_key, session.get("umo", "")):
            return
        if not session.get("ai_judge_enabled"):
            return
        interval = self._cfg_int("proactive_ai_judge_interval", 5)
        if interval <= 0:
            return
        session["ai_judge_count"] = session.get("ai_judge_count", 0) + 1
        self._mark_dirty()
        # 不立即判断：重置判断窗口，等消息消停后一次性判断（避免连发中途触发）
        self._schedule_judge_window(session_key)

    async def reset_round_count(self, session_key: str):
        """机器人回复后重置轮数计数器，使计数仅从上一次回复开始。"""
        session = self._sessions.get(session_key)
        if not session:
            return
        if session.get("round_count", 0) != 0:
            session["round_count"] = 0
            self._mark_dirty()

    async def reset_session_activity(self, session_key: str):
        """会话重置（/new、/switch、/clear 等）时调用：使在途主动回复失效并清零触发状态。

        - 递增通知代际：生成中的自动任务在下一次发送守卫处丢弃
        - 取消该会话的定时器与自动任务；cancel 后不等待——发送路径可能
          持有 context 会话锁，在重置方锁内等待会把彼此串行化甚至死锁，
          任务靠自身的守卫与清理收尾
        - 清零触发计数与冷却；保留 timeout/round/ai_judge 开关
        """
        session = self._sessions.get(session_key)
        if session is not None:
            session["round_count"] = 0
            session["ai_judge_count"] = 0
            session["ai_judge_cooldown_until"] = ""
            session["consecutive_proactive_count"] = 0
        self._bump_notification_generation(session_key)
        for table in (self._judge_window_tasks, self._cooldown_wakeup_tasks):
            task = table.pop(session_key, None)
            if task and not task.done():
                task.cancel()
        task = self._auto_tasks.pop(session_key, None)
        if task and not task.done():
            task.cancel()
        self._mark_dirty()

    # 会话设置

    async def _set_enabled(self, key: str, field: str, enabled: bool, resets: dict):
        async with self._settings_lock:
            session = self._get_or_create_session(key)
            before = {name: session.get(name) for name in (field, *resets)}
            session.update({field: enabled, **resets})
            self._bump_notification_generation(key)
            self._mark_dirty()
            if await self._save_registry() is False:
                # Restore just this rule, without replacing activity or routing state.
                for name, value in before.items():
                    session[name] = value
                self._mark_dirty()
                raise OSError("Could not save the proactive reply rule")

    async def set_timeout_enabled(self, session_key: str, enabled: bool):
        await self._set_enabled(session_key, "timeout_enabled", enabled, {})

    async def set_round_enabled(self, session_key: str, enabled: bool):
        await self._set_enabled(
            session_key, "round_enabled", enabled, {"round_count": 0}
        )

    async def set_ai_judge_enabled(self, session_key: str, enabled: bool):
        await self._set_enabled(
            session_key,
            "ai_judge_enabled",
            enabled,
            {"ai_judge_count": 0, "ai_judge_cooldown_until": ""},
        )

    def get_session_settings(self, session_key: str) -> dict:
        return self._sessions.get(session_key, {})

    async def list_sessions(self) -> list[dict]:
        result = []
        for key, s in self._sessions.items():
            result.append(
                {
                    "session_key": key,
                    **s,
                }
            )
        return result

    # 核心：生成并发送主动回复

    def _provider_for(self, umo: str):
        if self._scoped_provider_getter:
            return self._scoped_provider_getter(umo)
        return self._provider_getter() if self._provider_getter else None

    def _provider_candidates(self, umo: str) -> list:
        """Provider 候选列表：candidates_getter 优先，退回 scoped/global getter。"""
        if self._candidates_getter:
            try:
                candidates = list(self._candidates_getter(umo) or [])
            except Exception as e:
                logger.warning(f"[Proactive] 候选 Provider 获取失败: {e}")
                candidates = []
            return [p for p in candidates if p]
        provider = self._provider_for(umo)
        return [provider] if provider else []

    async def _call_llm(self, provider, *, prompt: str, system_prompt: str):
        """单发 LLM 调用（按超时预算，不重试）；超时/异常返回 None。

        CancelledError（外层任务取消）原样上抛，不落入候选回退。
        """
        name = getattr(provider, "name", "") or "provider"
        try:
            return await asyncio.wait_for(
                provider.text_chat(prompt=prompt, system_prompt=system_prompt),
                timeout=_PROACTIVE_LLM_TIMEOUT,
            )
        except TimeoutError:
            logger.warning(
                f"[Proactive] LLM 调用超时（>{_PROACTIVE_LLM_TIMEOUT:.0f}s），放弃候选 {name}"
            )
            return None
        except Exception as e:
            logger.warning(f"[Proactive] LLM 调用失败 ({name}): {e}")
            return None

    async def _is_quiet(self, umo: str) -> bool:
        if not self._quiet_hours or not umo:
            return False
        try:
            return await self._quiet_hours(umo)
        except Exception:
            logger.warning(
                "[Proactive] Could not read quiet hours; skipping automatic reply"
            )
            return True

    def _dispatch_blocker(self, session_key: str) -> str:
        """派发短检查：返回阻塞原因（busy/inflight），无阻塞返回空串。

        仅做无副作用的状态检查，不获取 in-flight 执行权——避免把普通
        消息挤进缓冲；派发仲裁由会话锁 + 投递前的代际复核承担。
        """
        if self._busy_check:
            try:
                if bool(self._busy_check(session_key)):
                    return "busy"
            except Exception:
                pass
        if self._context_mgr and hasattr(self._context_mgr, "inflight_mgr"):
            if self._context_mgr.inflight_mgr.is_inflight(session_key):
                return "inflight"
        return ""

    async def _send_proactive(
        self,
        session_key: str,
        reason: str,
        *,
        expected_umo: str | None = None,
        snapshot: str | None = None,
        gen: int | None = None,
    ) -> bool:
        """Generate and send only a validated proactive message.

        Args:
            session_key: The plugin session to use for context.
            reason: Trigger context, or an empty string after an AI judge decision.
            expected_umo: The destination when the trigger was scheduled.
            snapshot: Shared pure-text conversation snapshot (judge and
                generation must see the same view); loaded fresh when omitted.
            gen: Notification generation captured before judging; captured at
                generation start when omitted.

        Returns:
            Whether the full message was handed to the platform (send receipt).
        """
        session = self._sessions.get(session_key)
        if not session:
            logger.warning(f"[Proactive] 会话 {session_key} 未注册，跳过")
            return False

        umo = session.get("umo", "")
        row = self._begin_trace(session_key, umo)
        if self._closed or (
            gen is not None and self._notification_invalid(session_key, gen)
        ):
            self._note(row, "invalidated")
            return False
        # 需要先收到过至少一条消息才能获取真实的 UMO（平台实例 ID）
        if not umo:
            logger.debug(
                f"[Proactive] 会话 {session_key} 尚未收到过消息（UMO 为空），跳过主动回复"
            )
            self._note(row, "no_origin")
            return False

        # 目的地守卫：触发时的目的地必须仍是会话当前记录
        if expected_umo is not None and umo != expected_umo:
            self._note(row, "stale_scope")
            return False
        if await self._is_quiet(umo):
            self._note(row, "quiet")
            return False

        # 派发前短检查：普通回合待处理/进行中时不启动生成（不获取执行权，
        # 避免把普通消息挤进缓冲）；生成期间由会话锁与代际复核仲裁
        blocker = self._dispatch_blocker(session_key)
        if blocker:
            logger.debug(
                f"[Proactive] 会话 {session_key} 派发前检查未通过（{blocker}），跳过主动回复"
            )
            self._note(row, blocker)
            return False

        if gen is None:
            gen = self._notification_generation_start(session_key)

        try:
            # 1. 获取 Provider 候选（尚未发出内容，失败可逐个回退）
            candidates = self._provider_candidates(umo)
            if not candidates:
                logger.warning("[Proactive] 无可用 Provider，跳过主动回复")
                self._note(row, "no_provider")
                return False

            # 2. 构建系统 Prompt
            system_prompt = ""
            if self._persona_mgr:
                try:
                    system_prompt = await self._persona_mgr.get_system_prompt(umo)
                except Exception:
                    pass

            # 注入当前时间
            system_prompt = system_prompt or ""
            system_prompt = f"当前时间: {format_current_time()}\n\n" + system_prompt

            # 注入调用方提供的会话上下文前缀（如群信息缓存）
            if self._context_prefix:
                try:
                    prefix = self._context_prefix(session_key)
                    if prefix and prefix.strip():
                        system_prompt = f"{system_prompt}\n\n{prefix.strip()}"
                except Exception:
                    pass

            is_group = self._is_group_session(session_key, umo)
            system_prompt += (
                PROACTIVE_SYSTEM_SUFFIX_GROUP
                if is_group
                else PROACTIVE_SYSTEM_SUFFIX_PRIVATE
            )

            # 3. 会话快照：判断与生成共用同一份纯文本视图；为空时此处补取
            if snapshot is None:
                snapshot = await self._get_recent_context(session_key)

            # 记忆检索用对话内容而非触发原因（触发原因是内部状态描述，
            # 不构成有意义的语义查询）
            if self._memory_mgr and snapshot:
                try:
                    memory_text = await self._memory_mgr.get_memory_prompt(
                        session_key,
                        query=snapshot,
                    )
                    if memory_text:
                        system_prompt += f"\n\n{memory_text}"
                except Exception:
                    pass

            system_prompt += _PROACTIVE_OUTPUT_FORMAT

            # 4. 组装 Prompt（不把判断的内部决策当作聊天内容）
            prompt_parts = []
            if reason:
                prompt_parts.append(f"Trigger reason: {reason}")
            if snapshot:
                prompt_parts.append(f"Recent conversation:\n{snapshot}")
            prompt = "\n\n".join(prompt_parts)

            # 5. 调用 LLM（单发+超时预算；未发出内容前逐个回退候选 Provider。
            # 结构化 null 是有效决策：解析发生在回退之后，null 不会触发回退）
            response = None
            used_provider = None
            for provider in candidates:
                used_provider = provider
                response = await self._call_llm(
                    provider, prompt=prompt, system_prompt=system_prompt
                )
                if response and getattr(response, "role", None) != "err":
                    break
                response = None
            if response is None or used_provider is None:
                self._note(row, "model_failed")
                return False
            text = _parse_proactive_message(response.completion_text)
            if not text:
                logger.debug("[Proactive] No validated message to send")
                self._note(row, "silent")
                return False

            # 6. 文本清洗
            if self._clean_fn:
                text = self._clean_fn(text)

            if not text:
                self._note(row, "silent")
                return False

            # 7. 发送仲裁：会话锁内完成守卫复核 + 全部分段投递 + 历史写入，
            # 与普通回合/会话重置共用同一把锁串行化；锁不可用时退化为直接投递
            if self._context_mgr and hasattr(self._context_mgr, "get_session_lock"):
                async with self._context_mgr.get_session_lock(session_key):
                    return await self._dispatch_validated(
                        session_key, session, umo, gen, row, text, used_provider
                    )
            return await self._dispatch_validated(
                session_key, session, umo, gen, row, text, used_provider
            )

        except Exception as e:
            logger.error(f"[Proactive] 主动回复失败 [{session_key}]: {e}")
            self._note(row, "failed")
            return False

    async def _dispatch_validated(
        self,
        session_key: str,
        session: dict,
        umo: str,
        gen: int,
        row: dict | None,
        text: str,
        used_provider,
    ) -> bool:
        """守卫复核 + 分段投递 + 历史写入（调用方已持有会话锁或处于无锁形态）。

        首段与每段前都重新检查目的地/安静时段/通知代际/in-flight/忙碌；
        适配器异常只中断后续分段，已投递的分段照常保留并入库，
        回执只反映真实交到平台手里的文本。
        """
        from astrbot.core.message.components import Plain

        if self._split_fn:
            segments = self._split_fn(text)
        else:
            segments = [text]

        handed: list[str] = []
        if len(segments) > 1:
            logger.info(f"[Proactive] 分段发送: {len(segments)} 段")
        delay_ms = max(0, min(self._cfg_int("split_delay_ms", 800), 5000))
        for seg_idx, segment in enumerate(segments):
            # 首段与每段前复核（目的为捕获生成/等待锁期间发生的变化）
            if session.get("umo") != umo or await self._is_quiet(umo):
                self._note(row, "stale_scope")
                break
            if self._notification_invalid(session_key, gen):
                logger.info(
                    f"[Proactive] 投递前发现新用户消息，停止主动发送 [{session_key}]"
                )
                self._note(row, "invalidated")
                break
            blocker = self._dispatch_blocker(session_key)
            if blocker:
                logger.debug(
                    f"[Proactive] 投递前复核发现 {blocker}，停止主动发送 [{session_key}]"
                )
                self._note(row, blocker)
                break
            try:
                sent = await self._send_chain(umo, [Plain(segment)])
            except Exception as e:
                logger.warning(
                    f"[Proactive] 分段发送异常 ({seg_idx + 1}/{len(segments)}): {e}"
                )
                sent = False
            if not sent:
                logger.warning(
                    f"[Proactive] 分段发送失败 ({seg_idx + 1}/{len(segments)}): {session_key}"
                )
                break
            handed.append(segment)
            if seg_idx < len(segments) - 1:
                await asyncio.sleep(delay_ms / 1000)

        if not handed:
            self._note(row, "send_failed")
            return False

        fully_delivered = len(handed) == len(segments)
        self._note(row, "sent" if fully_delivered else "partial")

        # 只保存真正交到平台手里的文本，分段失败时不虚构未送达内容
        handed_text = "\n".join(handed)
        logger.info(
            f"[Proactive] 已发送主动回复到 {session_key}: {handed_text[:50]}..."
        )

        # 回执制计数：完整送达才重置轮数计数器（从零重新计数）
        if fully_delivered and not self._notification_invalid(session_key, gen):
            session["round_count"] = 0
            self._mark_dirty()
            await self._save_registry()

        # 保存到上下文（只存 assistant 回叙，不伪造 user 触发消息，
        # 避免 [Proactive Reply Trigger] 这类系统标记污染上下文、误导后续判断；
        # 前缀〔AI主动发言〕为插件可信元数据，区分主动插话与被动应答）
        if self._context_mgr:
            try:
                assistant_msg = {
                    "role": "assistant",
                    "content": f"〔AI主动发言〕{handed_text}",
                }
                await self._context_mgr.append_assistant_message(
                    session_key,
                    assistant_msg,
                    provider=used_provider,
                )
            except Exception as e:
                logger.warning(f"[Proactive] 保存主动回复到上下文失败: {e}")

        return fully_delivered

    async def _send_chain(self, umo: str, components: list) -> bool:
        """发送消息链：优先调用方提供的共享传输（与主发送路径一致），
        否则回退 StarContext.send_message（包装为 MessageChain）。"""
        if self._send_chain_fn is not None:
            try:
                return bool(await self._send_chain_fn(umo, components))
            except Exception as e:
                logger.warning(f"[Proactive] 共享发送通道失败: {e}")
                return False
        from astrbot.core.message.message_event_result import MessageChain

        return bool(await self._context.send_message(umo, MessageChain(components)))

    async def _load_context_snapshot(self, session_key: str) -> list[dict]:
        """取一份原始上下文快照（判断与生成共用的唯一读取点）。

        生产走 context_mgr.repo.get_context（原始仓库行，不做图片还原，
        快照保持轻量）；无 repo 的桩/旧形态退回 context_mgr.load_context。
        """
        context_mgr = self._context_mgr
        repo = getattr(context_mgr, "repo", None) if context_mgr else None
        if repo is not None and hasattr(repo, "get_context"):
            try:
                return list(await repo.get_context(session_key))
            except Exception as e:
                logger.warning(f"[Proactive] 上下文快照获取失败 [{session_key}]: {e}")
                return []
        if context_mgr is not None and hasattr(context_mgr, "load_context"):
            try:
                return list(await context_mgr.load_context(session_key))
            except Exception:
                return []
        return []

    def _render_context_rows(self, messages: list[dict], max_messages: int) -> str:
        """把原始上下文行渲染为统一的纯文本视图（判断与生成共用）。

        同时纳入 user / observed / assistant 三类消息：observed（被动旁观）
        与 user 统一标记为 user（都是群成员发言），被动身份由消息内嵌的
        可信元数据头（〔群聊旁观消息…〕，见 context/semantics.py）表达。
        判断插话与最终生成回复必须看到同一份视图，避免判断阶段依赖的
        消息在生成阶段不可见、两阶段对发言者理解不一致。
        """
        if max_messages <= 0:
            return ""
        recent = []
        for msg in reversed(messages):
            role = msg.get("role", "")
            if role not in ("user", "assistant", "observed"):
                continue
            content = msg.get("content", "")
            if isinstance(content, list):
                content = " ".join(
                    p.get("text", "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                )
            if not content:
                continue
            # assistant 保留原角色；user/observed 统一为 user（群成员发言）
            label = "assistant" if role == "assistant" else "user"
            # 为群成员消息注入 [msg:ID] 标记（assistant 主动发言无消息 ID）
            msg_id = msg.get("message_id", "")
            if label == "user" and msg_id and not msg.get("batch_members"):
                content = f"[msg:{msg_id}] {content}"
            recent.append(f"[{label}]: {content}")
            if len(recent) >= max_messages:
                break
        return "\n".join(reversed(recent))

    async def _render_recent_messages(self, session_key: str, max_messages: int) -> str:
        """渲染最近上下文的纯文本视图（判断与生成共用同一快照）。"""
        try:
            return self._render_context_rows(
                await self._load_context_snapshot(session_key), max_messages
            )
        except Exception:
            return ""

    async def _get_recent_context(self, session_key: str) -> str:
        """获取最近几轮对话的纯文本（与 AI 判断共用同一渲染视图）。"""
        return await self._render_recent_messages(
            session_key, self._cfg_int("proactive_ai_judge_context_messages", 10)
        )

    # AI 判断主动回复

    def _is_ai_judge_in_cooldown(self, session: dict, cooldown_sec: int) -> bool:
        """检查会话是否处于 AI 判断冷却中。cooldown_sec <= 0 视为无冷却。"""
        if cooldown_sec <= 0:
            return False
        until_str = session.get("ai_judge_cooldown_until", "")
        if not until_str:
            return False
        try:
            until = datetime.fromisoformat(until_str)
            if until.tzinfo is None:
                until = until.replace(tzinfo=_SHANGHAI_TZ)
            return datetime.now(_SHANGHAI_TZ) < until
        except Exception:
            return False

    async def _ai_judge_and_reply(self, session_key: str):
        """AI 判断入口：先轻量判断，YES 才生成回复并进入冷却；NO 仅记录日志。

        判断与生成共用同一份纯文本快照（一次性取自原始上下文库），
        通知代际在判断前捕获：判断或生成期间到达的新用户消息
        都会使本次主动回复失效。
        """
        session = self._sessions.get(session_key)
        if not session:
            return
        if not self._auto_trigger_allowed(session_key, session):
            return
        umo = session.get("umo", "")
        # 二次确认非冷却（防止外部重置计数后又攒满的极端竞态）
        cooldown_sec = self._cfg_int("proactive_ai_judge_cooldown", 300)
        if self._is_ai_judge_in_cooldown(session, cooldown_sec):
            return

        gen = self._notification_generation_start(session_key)
        row = self._begin_trace(session_key, umo)
        try:
            snapshot = await self._get_judge_context(session_key)
        except Exception as e:
            logger.error(f"[Proactive] AI 判断上下文获取失败 [{session_key}]: {e}")
            return

        try:
            should_reply = await self._judge_with_snapshot(session_key, umo, snapshot)
        except Exception as e:
            logger.error(f"[Proactive] AI 判断异常 [{session_key}]: {e}")
            should_reply = False

        if not should_reply:
            self._note(row, "judged_no")
            logger.info(f"[Proactive] AI 判断为 NO，不插话 [{session_key}]")
            return

        self._note(row, "judged_yes")
        # A positive judge result permits generation, not unconditional sending.
        sent = await self._send_proactive(
            session_key, "", expected_umo=umo, snapshot=snapshot, gen=gen
        )

        # 仅在真正发送成功（回执）后才进入冷却；生成失败/模型放弃/发送失败
        # 都不冷却，让下次攒够消息时重新判断，避免"没发消息还白白冷却"。
        session = self._sessions.get(session_key)
        if not session:
            return
        if not sent or self._notification_invalid(session_key, gen):
            logger.info(f"[Proactive] 回复未完成或已失效，不进入冷却 [{session_key}]")
            return
        if cooldown_sec > 0:
            until = datetime.now(_SHANGHAI_TZ) + timedelta(seconds=cooldown_sec)
            session["ai_judge_cooldown_until"] = until.isoformat()
            await self._save_registry()
            logger.info(
                f"[Proactive] AI 判断触发回复，进入冷却 {cooldown_sec}s [{session_key}]"
            )
            # 冷却到期主动唤醒：立即判断冷却期间累计的消息，不等下一条消息
            self._schedule_cooldown_wakeup(session_key, cooldown_sec)

    def _schedule_cooldown_wakeup(self, session_key: str, cooldown_sec: int):
        """安排冷却到期唤醒任务。取消同会话旧的唤醒任务，避免重复堆积。"""
        old = self._cooldown_wakeup_tasks.pop(session_key, None)
        if old and not old.done():
            old.cancel()
        if self._closed:
            return
        task = asyncio.create_task(
            self._ai_judge_cooldown_wakeup(session_key, cooldown_sec)
        )
        self._cooldown_wakeup_tasks[session_key] = task

    async def _ai_judge_cooldown_wakeup(self, session_key: str, cooldown_sec: int):
        """冷却到期唤醒：清空冷却标记，若累计消息够则立即触发一次判断。

        这样冷却一结束就一次性判断冷却期间累计的所有消息，无需等下一条消息驱动。
        """
        try:
            await asyncio.sleep(cooldown_sec)
        except asyncio.CancelledError:
            return
        finally:
            # 按任务身份清理：旧任务被取消时不得移除新任务的登记
            if self._cooldown_wakeup_tasks.get(session_key) is asyncio.current_task():
                self._cooldown_wakeup_tasks.pop(session_key, None)

        session = self._sessions.get(session_key)
        if not session or not session.get("ai_judge_enabled"):
            return

        # 冷却已到期：清空标记
        session["ai_judge_cooldown_until"] = ""

        interval = self._cfg_int("proactive_ai_judge_interval", 5)
        count = session.get("ai_judge_count", 0)
        if interval <= 0 or count < interval:
            # 冷却期间累计不足：等 on_message 继续攒
            self._mark_dirty()
            return

        # 累计够：立即触发一次判断（复用 _ai_judge_and_reply，YES 会重新进入冷却）
        if not self._spawn_auto(
            session_key, self._auto_judge_after_cooldown(session_key, count)
        ):
            # 已有自动任务在跑：保留累计计数，等下一次消息重新触发
            self._mark_dirty()
            return
        logger.info(
            f"[Proactive] 冷却到期，累计 {count} 条消息，立即触发判断 [{session_key}]"
        )

    def _schedule_judge_window(self, session_key: str):
        """重置判断窗口：每条新消息都重置，等消息消停（窗口到期）后一次性判断。

        类似消息防抖：连发期间窗口被反复重置，直到消息消停才触发判断，
        确保 AI 看到的是完整的一批消息而非中途割裂的片段。
        """
        window_ms = max(
            500, min(self._cfg_int("proactive_ai_judge_window_ms", 2000), 30000)
        )
        old = self._judge_window_tasks.pop(session_key, None)
        if old and not old.done():
            old.cancel()
        if self._closed:
            return
        task = asyncio.create_task(
            self._on_judge_window_expired(session_key, window_ms / 1000.0)
        )
        self._judge_window_tasks[session_key] = task

    async def _on_judge_window_expired(self, session_key: str, delay: float):
        """判断窗口到期回调：消息已消停，检查累计量并一次性触发判断。"""
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        finally:
            # 按任务身份清理：旧任务被取消时不得移除新任务的登记
            if self._judge_window_tasks.get(session_key) is asyncio.current_task():
                self._judge_window_tasks.pop(session_key, None)

        session = self._sessions.get(session_key)
        if not session or not session.get("ai_judge_enabled"):
            return
        if not self._auto_trigger_allowed(session_key, session):
            return

        interval = self._cfg_int("proactive_ai_judge_interval", 5)
        count = session.get("ai_judge_count", 0)
        if interval <= 0 or count < interval:
            # 累计不足：等后续消息继续攒
            return

        cooldown_sec = self._cfg_int("proactive_ai_judge_cooldown", 300)
        if self._is_ai_judge_in_cooldown(session, cooldown_sec):
            # 冷却中：保留累计计数，由冷却唤醒任务到期后处理
            return

        if not self._spawn_auto(
            session_key, self._auto_judge_from_window(session_key, count)
        ):
            # 已有自动任务在跑：保留累计计数，等下一次消息重新触发
            return
        logger.info(
            f"[Proactive] 消息消停，累计 {count} 条，一次性触发 AI 判断 [{session_key}]"
        )

    async def _auto_judge_from_window(self, session_key: str, count: int):
        """判断窗口触发的自动任务：先持久化计数清零，再执行判断与发送。"""
        session = self._sessions.get(session_key)
        if not session:
            return
        session["ai_judge_count"] = 0
        await self._save_registry()
        await self._ai_judge_and_reply(session_key)

    async def _auto_judge_after_cooldown(self, session_key: str, count: int):
        """冷却唤醒触发的自动任务：先持久化计数清零，再执行判断与发送。"""
        session = self._sessions.get(session_key)
        if not session:
            return
        session["ai_judge_count"] = 0
        await self._save_registry()
        await self._ai_judge_and_reply(session_key)

    async def _auto_round_trigger(self, session_key: str, reason: str, gen: int):
        session = self._sessions.get(session_key)
        if (
            not session
            or not session.get("round_enabled")
            or not self._auto_trigger_allowed(session_key, session)
            or self._notification_invalid(session_key, gen)
        ):
            return
        await self._send_proactive(
            session_key, reason, expected_umo=session.get("umo"), gen=gen
        )

    async def _auto_timeout_trigger(
        self,
        session_key: str,
        reason: str,
        expected_umo: str | None,
        gen: int | None = None,
    ):
        session = self._sessions.get(session_key)
        if not session:
            return
        if gen is not None and (
            not session.get("timeout_enabled")
            or self._notification_invalid(session_key, gen)
        ):
            return
        if not await self._send_proactive(
            session_key, reason, expected_umo=expected_umo, gen=gen
        ):
            return
        if gen is not None and self._notification_invalid(session_key, gen):
            return
        session["consecutive_proactive_count"] = (
            session.get("consecutive_proactive_count", 0) + 1
        )
        self._mark_dirty()
        await self._save_registry()

    async def _judge_should_reply(self, session_key: str) -> bool:
        """轻量 LLM 判断：当前群聊上下文是否适合主动插话。任何异常均保守返回 False。"""
        umo = self._sessions.get(session_key, {}).get("umo", "")
        recent_text = await self._get_judge_context(session_key)
        return await self._judge_with_snapshot(session_key, umo, recent_text)

    async def _judge_with_snapshot(
        self, session_key: str, umo: str, recent_text: str
    ) -> bool:
        """对给定纯文本快照执行判断（与生成共用同一份快照）。

        候选 Provider 单发+超时预算：错误/err/空含混回答回退下一候选；
        有效 NO 是明确决策，立即定论不回退。
        """
        if await self._is_quiet(umo):
            return False
        candidates = self._provider_candidates(umo)
        if not candidates:
            logger.warning("[Proactive] AI 判断无可用 Provider，跳过")
            return False
        if not recent_text:
            logger.debug(f"[Proactive] AI 判断无可用上下文 [{session_key}]")
            return False

        prompt = (
            "以下是群聊最近的对话记录（user 为群成员发言，其中〔群聊旁观消息〕"
            "头标注的是未触发回复的旁观发言；assistant 为你之前的回复，"
            "〔AI主动发言〕标注的是你主动插话的内容）。"
            "请判断现在是否适合你（机器人）主动插话：\n\n"
            f"{recent_text}\n\n"
            "只回答 YES 或 NO。"
        )
        for provider in candidates:
            response = await self._call_llm(
                provider, prompt=prompt, system_prompt=AI_JUDGE_SYSTEM_PROMPT
            )
            if not response or getattr(response, "role", None) == "err":
                continue
            decision = response.completion_text
            if not isinstance(decision, str):
                continue
            normalized = decision.strip().upper()
            if normalized == "YES":
                return True
            if normalized == "NO":
                return False
        return False

    async def _get_judge_context(self, session_key: str) -> str:
        """获取最近群聊上下文（含 observed 被动消息），用于 AI 判断。

        与 _get_recent_context 共用同一渲染视图（_render_recent_messages）：
        判断插话与生成回复看到的消息集合、发言者标注完全一致，
        判断阶段依赖的关键 observed 消息在生成阶段同样可见。
        observed 与 user 统一标记为 user（都是群成员发言），
        被动/旁观身份由消息内嵌的可信元数据头表达。
        """
        return await self._render_recent_messages(
            session_key, self._cfg_int("proactive_ai_judge_context_messages", 10)
        )

    # 后台超时监控

    async def _timeout_monitor(self):
        """每 60 秒检查一次超时触发，并顺便 flush 脏数据。

        不再 100% 触发，而是结合概率和回执制的最大连续次数：
        - proactive_timeout_probability: 每次超时的触发概率 (0.0~1.0, 默认 0.3)
        - proactive_timeout_max_consecutive: 连续主动（发送成功）最大次数
          (默认 2，0=不限)
        """
        while self._running:
            try:
                await asyncio.sleep(60)

                # 定期将脏数据写入磁盘（防抖核心：每 60 秒最多写一次）
                await self._flush_registry()

                timeout_min = self._cfg_int("proactive_timeout_minutes", 30)
                if timeout_min <= 0:
                    continue

                # 概率触发 (0~100, 默认 30)
                probability = self._cfg_int("proactive_timeout_probability", 30)
                probability = max(0, min(probability, 100)) / 100.0

                # 最大连续次数 (默认 2, 0=不限；按发送回执计数)
                max_consecutive = self._cfg_int("proactive_timeout_max_consecutive", 2)

                for key, session in list(self._sessions.items()):
                    try:
                        await self._timeout_tick(
                            key,
                            session,
                            timeout_min=timeout_min,
                            probability=probability,
                            max_consecutive=max_consecutive,
                        )
                    except Exception:
                        continue

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[Proactive] 超时监控异常: {e}")

    async def _timeout_tick(
        self,
        key: str,
        session: dict,
        *,
        timeout_min: int,
        probability: float,
        max_consecutive: int,
    ):
        """单个会话的一次超时检查；命中则派发该会话唯一的自动任务。

        触发时仅刷新时间戳（防止热循环重触发）并持久化；连续主动计数
        由 _auto_timeout_trigger 在发送回执后累加。
        """
        if not session.get("timeout_enabled"):
            return
        # 旧注册表条目不自动发送（见 _auto_trigger_allowed）
        if not self._auto_trigger_allowed(key, session):
            return

        # 连续次数已达上限 → 跳过，等用户发消息后重置
        if (
            max_consecutive > 0
            and session.get("consecutive_proactive_count", 0) >= max_consecutive
        ):
            return

        last_str = session.get("last_message_at", "")
        if not last_str:
            return

        try:
            last = datetime.fromisoformat(last_str)
            if last.tzinfo is None:
                last = last.replace(tzinfo=_SHANGHAI_TZ)
        except ValueError:
            return
        now = datetime.now(_SHANGHAI_TZ)
        elapsed_min = (now - last).total_seconds() / 60
        if elapsed_min < timeout_min:
            return

        if await self._is_quiet(session.get("umo", "")):
            return
        if (
            not session.get("timeout_enabled")
            or session.get("last_message_at") != last_str
        ):
            return

        # 概率判定：未命中则仅更新时间戳，不触发
        if random.random() > probability:
            session["last_message_at"] = _shanghai_now_iso()
            self._mark_dirty()
            return

        reason = (
            f"用户已 {int(elapsed_min)} 分钟未发消息（超时阈值 {timeout_min} 分钟）"
        )
        gen = self._notification_generation_start(key)
        if self._spawn_auto(
            key, self._auto_timeout_trigger(key, reason, session.get("umo"), gen)
        ):
            session["last_message_at"] = _shanghai_now_iso()
            self._mark_dirty()
            await self._save_registry()

    # 生命周期

    async def close(self):
        """关闭所有后台任务，等待其退出后最终 flush 脏数据。"""
        self._closed = True
        self._running = False
        pending: list[asyncio.Task] = []
        for task in self._cooldown_wakeup_tasks.values():
            task.cancel()
            pending.append(task)
        self._cooldown_wakeup_tasks.clear()
        for task in self._judge_window_tasks.values():
            task.cancel()
            pending.append(task)
        self._judge_window_tasks.clear()
        for task in self._auto_tasks.values():
            task.cancel()
            pending.append(task)
        self._auto_tasks.clear()
        if self._monitor_task and not self._monitor_task.done():
            self._monitor_task.cancel()
            pending.append(self._monitor_task)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self._flush_registry()
        logger.info("[Proactive] 已关闭")
