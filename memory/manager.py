"""Memory manager — coordinates short-term, long-term, and auto-summarization."""

import asyncio

from astrbot.api import logger

from ..utils.config import cfg_bool, cfg_float, cfg_int
from .errors import (
    MemoryOperationError,
    MemoryStoreUnavailableError,
    MemoryValidationError,
)
from .short_term import ShortTermMemoryStore
from .summarizer import MemorySummarizer
from .vector_store import LongTermMemoryStore

# 自动总结触发原因：
# - interval: 按轮数间隔触发，受 memory_summary_interval 间隔门控
# - compression: 上下文压缩后触发，不受间隔门控（压缩后必须总结）
SUMMARY_REASON_INTERVAL = "interval"
SUMMARY_REASON_COMPRESSION = "compression"

_VALID_MEM_TYPES = ("short_term", "long_term")


class MemoryManager:
    """记忆系统统一管理器 — 协调短期记忆、长期记忆和自动总结。"""

    def __init__(
        self,
        config: dict,
        data_dir: str,
        embedding_getter=None,
        rerank_getter=None,
        provider_getter=None,
    ):
        self.config = config
        self.data_dir = data_dir

        # 使用 getter 函数动态获取 provider
        # AstrBot 的插件加载先于 Provider 初始化，所以初始化时 provider 列表可能为空
        # 每次实际使用时通过 getter 获取最新的 provider 实例
        self._embedding_getter = embedding_getter
        self._rerank_getter = rerank_getter
        self._provider_getter = provider_getter

        self.short_term: ShortTermMemoryStore = None
        self.long_term: LongTermMemoryStore = None
        self.summarizer: MemorySummarizer = None
        # 每会话一把锁，防止同一会话的总结任务并发执行
        self._summary_locks: dict[str, asyncio.Lock] = {}
        # 总结触发合并（coalescing）：每会话同一时刻最多一个总结 worker 在跑；
        # 运行期间的新触发只记录 pending 原因，worker 跑完后最多补跑一次，
        # 避免 N 个排队任务各做一次完整 LLM 总结
        self._summary_running: set[str] = set()
        self._summary_pending: dict[str, str] = {}
        # 持有任务强引用，防止 create_task 结果被垃圾回收
        self._summary_tasks: set[asyncio.Task] = set()

    async def initialize(self):
        """初始化存储和总结器。"""
        self.short_term = ShortTermMemoryStore(self.data_dir)
        self.long_term = LongTermMemoryStore(
            self.data_dir,
            embedding_getter=self._embedding_getter,
            rerank_getter=self._rerank_getter,
        )
        self.summarizer = MemorySummarizer(self.config)

        # 注意：此时 AstrBot 的 Provider 可能尚未初始化
        # 长期记忆的实际可用性在第一次使用时动态检测
        logger.info("[Memory] 短期记忆: 已启用")
        logger.info("[Memory] 长期记忆: 延迟检测（首次使用时确认 EmbeddingProvider）")

    # 配置读取辅助

    def _cfg_int(self, key: str, default: int) -> int:
        return cfg_int(self.config, key, default)

    def _cfg_float(self, key: str, default: float) -> float:
        return cfg_float(self.config, key, default)

    def _cfg_bool(self, key: str, default: bool) -> bool:
        return cfg_bool(self.config, key, default)

    def _retrieval_params(self) -> dict:
        """长期记忆检索共享参数 — 单一来源。

        get_memory_prompt 注入检索、search_long_term 查询、LLM 搜索工具
        都走这里，避免三处各自复制 fetch_k/rerank/阈值默认值。
        """
        return {
            "fetch_k": self._cfg_int("long_term_fetch_k", 20),
            "enable_rerank": self._cfg_bool("long_term_enable_rerank", True),
            "similarity_threshold": self._cfg_float(
                "long_term_similarity_threshold", 0.3
            ),
        }

    def _validate_mem_type(self, mem_type: str) -> str:
        """校验记忆类型，非法时抛出 MemoryValidationError（不静默返回假结果）。"""
        if mem_type not in _VALID_MEM_TYPES:
            raise MemoryValidationError(
                f"Invalid memory type '{mem_type}'. "
                f"Must be 'short_term' or 'long_term'."
            )
        return mem_type

    def _normalize_content(self, content: str) -> str:
        """校验并规范化记忆内容：去首尾空白、拒绝空内容、按上限截断。"""
        content = (content or "").strip()
        if not content:
            raise MemoryValidationError("Memory content must not be empty.")
        max_chars = self._cfg_int("short_term_max_chars", 200)
        if len(content) > max_chars:
            content = content[:max_chars]
        return content

    # System Prompt 注入

    async def get_memory_prompt(
        self, session_key: str, query: str, *, hits: list[dict] | None = None
    ) -> str:
        """获取格式化的记忆文本用于注入 system prompt。

        Returns:
            格式化的记忆文本，无记忆时返回空字符串。
        """
        sections = []

        # 短期记忆 — 全量注入
        short_memories = await self.short_term.list_memories(session_key)
        if short_memories:
            lines = []
            for m in short_memories:
                lines.append(f"- [id:{m['id']}] {m['content']}")
            sections.append("### Short-Term Memory\n" + "\n".join(lines))
            if hits is not None:
                hits.extend(
                    {"id": m["id"], "kind": "short", "reason": "recent"}
                    for m in short_memories
                )
            logger.debug(f"[Memory] 注入 {len(short_memories)} 条短期记忆")

        # 长期记忆 — 置顶记忆（始终注入）+ 语义检索
        if self.long_term.available:
            pinned_ids: set[str] = set()

            # 置顶记忆：不依赖 query，每次都注入
            try:
                pinned = await self.long_term.list_pinned(session_key)
                if pinned:
                    lines = []
                    for m in pinned:
                        pinned_ids.add(m["id"])
                        lines.append(f"- [id:{m['id']}] {m['content']}")
                    sections.append(
                        "### Pinned Long-Term Memory (Always Active)\n"
                        + "\n".join(lines)
                    )
                    if hits is not None:
                        hits.extend(
                            {"id": m["id"], "kind": "long", "reason": "pinned"}
                            for m in pinned
                        )
                    logger.info(f"[Memory] 注入 {len(pinned)} 条置顶长期记忆")
            except Exception as e:
                logger.warning(f"[Memory] 获取置顶长期记忆失败: {e}")

            # 语义检索：根据 query 检索相关记忆
            if query:
                try:
                    results = await self.long_term.search(
                        session_key,
                        query=query,
                        top_k=self._cfg_int("long_term_retrieval_top_k", 5),
                        **self._retrieval_params(),
                    )
                    if results:
                        # 去重：排除已经作为置顶注入的
                        filtered = [r for r in results if r["id"] not in pinned_ids]
                        if filtered:
                            lines = []
                            for r in filtered:
                                lines.append(f"- [id:{r['id']}] {r['content']}")
                            sections.append(
                                "### Relevant Long-Term Memory\n" + "\n".join(lines)
                            )
                            if hits is not None:
                                hits.extend(
                                    {
                                        "id": m["id"],
                                        "kind": "long",
                                        "reason": "retrieved",
                                    }
                                    for m in filtered
                                )
                            logger.info(
                                f"[Memory] 检索到 {len(filtered)} 条相关长期记忆"
                            )
                    else:
                        logger.debug("[Memory] 未检索到相关长期记忆")
                except Exception as e:
                    logger.warning(f"[Memory] 检索长期记忆失败: {e}")

        if not sections:
            return ""

        return "## Memories\n\n" + "\n\n".join(sections)

    # CRUD 操作

    async def save_memory(
        self,
        session_key: str,
        content: str,
        mem_type: str,
        source: str = "tool",
        pinned: bool = False,
    ) -> str:
        """保存记忆，返回 ID。

        Raises:
            MemoryValidationError: mem_type 非法或内容为空。
            MemoryCapacityError: 对应存储已达容量上限。
            MemoryStoreUnavailableError: 长期记忆存储不可用（无 EmbeddingProvider）。
            MemoryOperationError: 存储层写入失败。
        """
        self._validate_mem_type(mem_type)
        content = self._normalize_content(content)

        if mem_type == "short_term":
            mid = await self.short_term.add(
                session_key,
                content,
                source=source,
                max_count=self._cfg_int("short_term_max_count", 30),
            )
        else:
            if not self.long_term.available:
                raise MemoryStoreUnavailableError(
                    "Long-term memory is not available "
                    "(no EmbeddingProvider configured)."
                )
            mid = await self.long_term.save(
                session_key,
                content,
                source=source,
                pinned=pinned,
                max_count=self._cfg_int("long_term_max_count", 200),
            )
        if not mid:
            raise MemoryOperationError("Failed to save memory (store returned no id).")
        return mid

    async def search_long_term(
        self, session_key: str, query: str, top_k: int = 5
    ) -> list[dict]:
        """搜索长期记忆（检索参数取共享配置）。"""
        return await self.long_term.search(
            session_key, query=query, top_k=top_k, **self._retrieval_params()
        )

    async def update_memory(
        self,
        session_key: str,
        mem_id: str,
        content: str,
        pinned: bool | None = None,
    ) -> bool:
        """更新记忆（自动查找短期/长期）。

        Returns:
            是否更新成功；两个存储中都不存在该 ID 时返回 False。
        Raises:
            MemoryValidationError: mem_id 或 content 为空。
        """
        mem_id = (mem_id or "").strip()
        if not mem_id:
            raise MemoryValidationError("Memory id must not be empty.")
        content = self._normalize_content(content)

        ok = await self.short_term.update(session_key, mem_id, content)
        if ok:
            return True
        return await self.long_term.update(session_key, mem_id, content, pinned=pinned)

    async def delete_memory(self, session_key: str, mem_id: str, mem_type: str) -> bool:
        """删除指定记忆。

        Returns:
            是否删除成功；ID 不存在时返回 False。
        Raises:
            MemoryValidationError: mem_type 非法。
        """
        self._validate_mem_type(mem_type)
        if mem_type == "short_term":
            return await self.short_term.delete(session_key, mem_id)
        return await self.long_term.delete(session_key, mem_id)

    # WebUI 列表

    async def list_short_term(self, session_key: str) -> list[dict]:
        return await self.short_term.list_memories(session_key)

    async def list_long_term(self, session_key: str) -> list[dict]:
        return await self.long_term.list_all(session_key)

    # 自动总结触发

    def _get_summary_lock(self, session_key: str) -> asyncio.Lock:
        """获取（或创建）指定会话的总结锁。"""
        lock = self._summary_locks.get(session_key)
        if lock is None:
            lock = asyncio.Lock()
            self._summary_locks[session_key] = lock
        return lock

    async def on_turn_complete(
        self, session_key: str, provider, persona_mgr, context_mgr, *, umo: str = ""
    ) -> None:
        """轮数 +1，检查是否需要触发自动总结（interval 原因）。"""
        if not self._cfg_bool("enable_auto_summary", True):
            return

        turn = await self.short_term.increment_turn(session_key)
        interval = self._cfg_int("memory_summary_interval", 5)
        if interval <= 0:
            return

        data = await self.short_term.load(session_key)
        last = data.get("last_summary_turn", 0)
        gap = turn - last

        if gap >= interval:
            logger.info(
                f"[Memory] 达到总结间隔 (gap={gap}>={interval}), "
                f"触发自动总结 (turn={turn})"
            )
            self._schedule_summary(
                session_key,
                SUMMARY_REASON_INTERVAL,
                provider,
                persona_mgr,
                context_mgr,
                umo=umo,
            )

    async def on_context_compressed(
        self,
        session_key: str,
        provider,
        persona_mgr,
        context_mgr,
        *,
        umo: str = "",
        snapshot: list[dict] | None = None,
    ) -> None:
        """上下文压缩触发时执行总结（compression 原因，不受间隔门控）。

        Args:
            snapshot: 压缩前的上下文行快照（可选，由调用方在压缩前取好）。
                传入后总结直接基于该快照提取纯文本，被压缩丢弃的行仍可
                被总结；None 时从 context_mgr 加载纯文本历史（旧行为）。
        """
        if not self._cfg_bool("enable_auto_summary", True):
            return
        logger.info("[Memory] 上下文压缩触发，执行记忆总结")
        self._schedule_summary(
            session_key,
            SUMMARY_REASON_COMPRESSION,
            provider,
            persona_mgr,
            context_mgr,
            umo=umo,
            snapshot=snapshot,
        )

    def _schedule_summary(
        self,
        session_key: str,
        reason: str,
        provider,
        persona_mgr,
        context_mgr,
        *,
        umo: str = "",
        snapshot: list[dict] | None = None,
    ) -> None:
        """调度一次总结（合并触发）。

        该会话已有 worker 在跑时只更新 pending（compression 优先级高于
        interval：compression 不受间隔门控，保留它才能保证压缩后必然
        总结；新的 compression 快照覆盖旧 pending，最新的丢弃行最相关），
        worker 完成后对 pending 最多补跑一次。
        """
        if session_key in self._summary_running:
            pending = self._summary_pending.get(session_key)
            if pending is None or pending["reason"] != SUMMARY_REASON_COMPRESSION:
                self._summary_pending[session_key] = {
                    "reason": reason,
                    "snapshot": snapshot,
                }
            elif reason == SUMMARY_REASON_COMPRESSION:
                pending["snapshot"] = snapshot
            return
        self._summary_running.add(session_key)
        task = asyncio.create_task(
            self._summary_worker(
                session_key,
                reason,
                provider,
                persona_mgr,
                context_mgr,
                umo=umo,
                snapshot=snapshot,
            )
        )
        self._summary_tasks.add(task)
        task.add_done_callback(self._summary_tasks.discard)

    async def _summary_worker(
        self,
        session_key: str,
        reason: str,
        provider,
        persona_mgr,
        context_mgr,
        *,
        umo: str = "",
        snapshot: list[dict] | None = None,
    ) -> None:
        """总结 worker：执行当前触发，结束后消费一次 pending（如有）。

        退出检查为纯同步段（无 await），与新触发的调度不会交错：
        先释放 running 再检查 pending，若取到 pending 则重新占位继续。
        """
        try:
            while True:
                await self._run_summary(
                    session_key,
                    provider,
                    persona_mgr,
                    context_mgr,
                    umo=umo,
                    reason=reason,
                    snapshot_rows=snapshot,
                )
                self._summary_running.discard(session_key)
                pending = self._summary_pending.pop(session_key, None)
                if pending is None:
                    return
                reason = pending["reason"]
                snapshot = pending.get("snapshot")
                self._summary_running.add(session_key)
        finally:
            self._summary_running.discard(session_key)
            self._summary_pending.pop(session_key, None)

    def _provider_for(self, umo: str):
        """获取总结用 Provider。

        getter 支持按 UMO 选择（接受位置参数）时优先传入 umo 取会话绑定的
        Provider；仅无参的全局 getter（旧调用方）在 TypeError 时回退为
        不带参调用。
        """
        if not self._provider_getter:
            return None
        try:
            return self._provider_getter(umo)
        except TypeError:
            try:
                return self._provider_getter()
            except Exception:
                return None
        except Exception:
            return None

    @staticmethod
    def _inflight_generation(context_mgr, session_key: str) -> int | None:
        """读取会话代际检查点；inflight_mgr 不可用时返回 None（不启用守卫）。"""
        inflight = getattr(context_mgr, "inflight_mgr", None) if context_mgr else None
        gen = getattr(inflight, "generation", None)
        if gen is None:
            return None
        try:
            return int(gen(session_key))
        except Exception:
            return None

    def _generation_changed(
        self, context_mgr, session_key: str, gen_before: int | None
    ) -> bool:
        """LLM 调用期间会话代际是否发生变化（/new 清空或恢复快照）。"""
        if gen_before is None:
            return False
        gen_after = self._inflight_generation(context_mgr, session_key)
        return gen_after is not None and gen_after != gen_before

    async def _run_summary(
        self,
        session_key: str,
        provider,
        persona_mgr,
        context_mgr,
        *,
        umo: str = "",
        reason: str = SUMMARY_REASON_INTERVAL,
        snapshot_rows: list[dict] | None = None,
    ) -> None:
        """执行一次自动总结。

        使用 per-session asyncio.Lock 保证互斥：同一会话同时只有一个总结任务
        在临界区内执行。触发原因决定间隔门控：
        - interval：锁内二次检查 gap >= interval（排队期间其他任务可能已完成）
        - compression：不检查间隔（上下文刚压缩，必须总结）

        检查点语义：checkpoint 取总结开始时的快照轮数，总结期间新增的轮次
        留给下一次总结，不会被错误标记为已覆盖。checkpoint 与 compaction
        在同一次锁内写入（replace_memories 的 summary_turn 参数）原子生效。
        """
        lock = self._get_summary_lock(session_key)

        async with lock:
            try:
                data = await self.short_term.load(session_key)
                checkpoint_turn = data.get("turn_count", 0)
                # 会话代际检查点：总结写入前记录，写入前校验（见下）
                gen_before = self._inflight_generation(context_mgr, session_key)

                # 间隔门控只作用于 interval 触发；compression 触发必须执行
                last = data.get("last_summary_turn", 0)
                interval = self._cfg_int("memory_summary_interval", 5)
                if (
                    reason == SUMMARY_REASON_INTERVAL
                    and interval > 0
                    and checkpoint_turn - last < interval
                ):
                    logger.debug(
                        f"[Memory] 总结已由其他任务完成，跳过 "
                        f"(reason={reason}, turn={checkpoint_turn}, "
                        f"gap={checkpoint_turn - last}<{interval})"
                    )
                    return

                memories = data.get("memories", [])
                if snapshot_rows is not None:
                    # 压缩前快照：被丢弃的行从这里提取，不再回读 context_mgr
                    recent_text = self._extract_recent_text(snapshot_rows or [])
                else:
                    recent_text = await self._get_recent_context(
                        session_key, context_mgr
                    )
                if not memories and not recent_text:
                    # 无内容可总结：同样推进 checkpoint，避免每轮空转重试
                    await self.short_term.set_last_summary_turn(
                        session_key, checkpoint_turn
                    )
                    logger.debug(
                        f"[Memory] 无记忆且无上下文，跳过总结 "
                        f"(reason={reason}, checkpoint={checkpoint_turn})"
                    )
                    return

                persona_prompt = ""
                if persona_mgr:
                    try:
                        persona_prompt = await persona_mgr.get_system_prompt(
                            umo, include_rules=False
                        )
                    except Exception:
                        pass

                _provider = provider
                if not _provider:
                    _provider = self._provider_for(umo)

                # 无可用 Provider：未发起总结，不推进 checkpoint（下轮可能可用）
                if not _provider:
                    logger.warning(
                        f"[Memory] 总结跳过: 无可用 Provider "
                        f"[{session_key}] (reason={reason})"
                    )
                    return

                result = await self.summarizer.summarize(
                    short_term_data=data,
                    recent_context_text=recent_text or "",
                    persona_prompt=persona_prompt,
                    provider=_provider,
                )

                # 代际守卫：LLM 调用期间会话被 /new 清空或恢复快照时，
                # 基于旧对话生成的总结直接作废——不清理保留的记忆，
                # 也不推进检查点（否则旧总结会污染新对话）
                if self._generation_changed(context_mgr, session_key, gen_before):
                    logger.info(
                        f"[Memory] 总结作废: 会话在总结期间被清空/恢复 "
                        f"[{session_key}] (reason={reason})"
                    )
                    return

                if result:
                    # 与 checkpoint 同一次锁内写入，原子生效
                    max_chars = self._cfg_int("short_term_max_chars", 200)
                    adds = [
                        str(a).strip()[:max_chars]
                        for a in result.get("add", [])
                        if str(a or "").strip()
                    ]
                    updates = {
                        mid: str(text)[:max_chars]
                        for mid, text in result.get("update", {}).items()
                    }
                    await self.short_term.replace_memories(
                        session_key,
                        keeps=result.get("keep", []),
                        deletes=result.get("delete", []),
                        adds=adds,
                        updates=updates,
                        summary_turn=checkpoint_turn,
                        max_count=self._cfg_int("short_term_max_count", 30),
                    )
                    logger.info(
                        f"[Memory] 总结完成并提交 (reason={reason}, "
                        f"checkpoint={checkpoint_turn})"
                    )
                else:
                    # LLM 已发起但无结果（失败/空响应）：推进 checkpoint，
                    # 避免每个新轮次都重试形成请求风暴
                    await self.short_term.set_last_summary_turn(
                        session_key, checkpoint_turn
                    )
                    logger.warning(
                        f"[Memory] 总结未产出结果，仅推进 checkpoint="
                        f"{checkpoint_turn} (reason={reason})"
                    )

            except Exception as e:
                logger.error(f"[Memory] 自动总结失败 [{session_key}]: {e}")

    def _extract_recent_text(self, messages: list[dict]) -> str:
        """从上下文行提取最近几轮的纯文本（不加载图片等媒体）。"""
        recent_turns = self._cfg_int("memory_summary_recent_turns", 5)
        if recent_turns <= 0 or not messages:
            return ""

        # 只取最近的 user/assistant 消息
        recent = []
        for msg in reversed(messages):
            role = msg.get("role", "")
            if role in ("user", "assistant"):
                content = msg.get("content", "")
                if isinstance(content, list):
                    # 只拼接 text 块；image / image_ref 等媒体块不加载
                    content = " ".join(
                        p.get("text", "")
                        for p in content
                        if isinstance(p, dict) and p.get("type") == "text"
                    )
                if isinstance(content, str) and content:
                    recent.append(f"[{role}]: {content}")
            if len(recent) >= recent_turns * 2:
                break

        return "\n".join(reversed(recent))

    async def _get_recent_context(self, session_key: str, context_mgr) -> str:
        """获取最近几轮对话的纯文本（不加载图片等媒体）。"""
        if not context_mgr:
            return ""
        try:
            # 直接读 repo 原始行，绕过 load_context 的 image_ref → data URL
            # 解析：总结只需纯文本，不应加载图片媒体
            repo = getattr(context_mgr, "repo", None)
            if repo is not None:
                messages = await repo.get_context(session_key)
            else:
                messages = await context_mgr.load_context(session_key)
        except Exception:
            return ""
        return self._extract_recent_text(messages or [])

    # 生命周期

    async def on_session_delete(self, session_key: str) -> None:
        """会话删除时，关闭该 session 的 FaissVecDB 实例（释放内存），但保留记忆数据。"""
        # 短期记忆：保留文件（不调用 delete_session）
        # 长期记忆：关闭实例但保留向量数据（不删除目录）
        await self.long_term.close(session_key)
        self._summary_locks.pop(session_key, None)
        self._summary_running.discard(session_key)
        self._summary_pending.pop(session_key, None)
        logger.info(f"[Memory] 会话 {session_key} 已关闭，记忆数据已保留")

    async def close(self) -> None:
        """关闭所有资源。"""
        if self.long_term:
            await self.long_term.close_all()
