"""记忆子系统一致性测试。

覆盖 memory/ 的统一 CRUD 校验与真实错误上报、锁内容量检查、
共享检索参数、自动总结的 interval/compression 区分、触发合并
（coalescing）、快照检查点语义、仅短期记忆压缩、以及总结取
纯文本历史不加载媒体。

全部离线运行：不依赖 AstrBot 框架（logger 由 conftest 桩注入），
长期记忆用假 FaissVecDB 替身，不触碰 faiss。
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from astrbot_plugin_chat_engine.memory.errors import (
    MemoryCapacityError,
    MemoryStoreUnavailableError,
    MemoryValidationError,
)
from astrbot_plugin_chat_engine.memory.manager import (
    SUMMARY_REASON_COMPRESSION,
    SUMMARY_REASON_INTERVAL,
    MemoryManager,
)
from astrbot_plugin_chat_engine.memory.vector_store import LongTermMemoryStore


def make_config(**overrides) -> dict:
    cfg = {
        "enable_auto_summary": True,
        "memory_summary_interval": 5,
        "memory_summary_recent_turns": 5,
        "short_term_max_count": 30,
        "short_term_max_chars": 200,
        "long_term_max_count": 200,
        "long_term_retrieval_top_k": 5,
        "long_term_fetch_k": 20,
        "long_term_enable_rerank": True,
        "long_term_similarity_threshold": 0.3,
    }
    cfg.update(overrides)
    return cfg


async def init_manager(tmp_path, **overrides) -> MemoryManager:
    mgr = MemoryManager(make_config(**overrides), str(tmp_path / "memdata"))
    await mgr.initialize()
    return mgr


class FakeProvider:
    """可编程 LLM Provider 替身。"""

    def __init__(self, text: str = "ADD: 默认总结事实", fail: bool = False):
        self.text = text
        self.fail = fail
        self.calls = 0
        self.prompts = []

    async def text_chat(self, prompt="", system_prompt="", **kwargs):
        self.calls += 1
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("simulated llm failure")
        return SimpleNamespace(completion_text=self.text)


class BlockingProvider:
    """在 LLM 调用中阻塞的 Provider 替身（用 release 事件放行）。"""

    def __init__(self, text: str = "ADD: 阻塞总结事实"):
        self.text = text
        self.calls = 0
        self.prompts = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def text_chat(self, prompt="", system_prompt="", **kwargs):
        self.calls += 1
        self.prompts.append(prompt)
        self.entered.set()
        await asyncio.wait_for(self.release.wait(), timeout=5)
        return SimpleNamespace(completion_text=self.text)


class FakeRepo:
    def __init__(self, rows):
        self.rows = rows
        self.get_context_calls = 0

    async def get_context(self, session_key):
        self.get_context_calls += 1
        return [dict(r) for r in self.rows]


class FakeContextMgr:
    """带 repo 的上下文管理器替身 — load_context 被调用即视为加载媒体。"""

    def __init__(self, rows=None):
        self.repo = FakeRepo(rows or [])
        self.load_context_calls = 0

    async def load_context(self, session_key):
        self.load_context_calls += 1
        return []


class NoRepoContextMgr:
    """无 repo 属性的替身 — 验证回退路径仍是纯文本提取。"""

    def __init__(self, rows=None):
        self.rows = rows or []
        self.load_context_calls = 0

    async def load_context(self, session_key):
        self.load_context_calls += 1
        return [dict(r) for r in self.rows]


class RecordingLongTerm:
    """长期记忆替身 — 记录所有调用，验证总结不触碰长期存储。"""

    def __init__(self):
        self.available = True
        self.saved = []
        self.deleted = []
        self.updated = []
        self.search_calls = []

    async def save(
        self, session_key, content, source="tool", pinned=False, max_count=None
    ):
        self.saved.append(content)
        return "fake-long-id"

    async def delete(self, session_key, doc_id):
        self.deleted.append(doc_id)
        return True

    async def update(self, session_key, doc_id, content, pinned=None):
        self.updated.append((doc_id, content))
        return True

    async def search(
        self,
        session_key,
        query="",
        top_k=5,
        fetch_k=20,
        enable_rerank=True,
        similarity_threshold=0.3,
    ):
        self.search_calls.append(
            {
                "top_k": top_k,
                "fetch_k": fetch_k,
                "enable_rerank": enable_rerank,
                "similarity_threshold": similarity_threshold,
            }
        )
        return []

    async def list_all(self, session_key):
        return []

    async def list_pinned(self, session_key):
        return []

    async def close(self, session_key):
        pass

    async def close_all(self):
        pass


class FakeDocStorage:
    def __init__(self, docs):
        self._docs = docs

    async def get_documents(self, metadata_filters=None):
        flt = metadata_filters or {}
        out = []
        for d in self._docs.values():
            if flt.get("id"):
                meta = (
                    json.loads(d["metadata"])
                    if isinstance(d["metadata"], str)
                    else d["metadata"]
                )
                if meta.get("id") != flt["id"]:
                    continue
            out.append(d)
        return out


class FakeVecDb:
    """FaissVecDB 替身 — 满足 LongTermMemoryStore 用到的最小接口。"""

    def __init__(self, existing=None):
        self.docs = {}
        for doc_id, content in existing or []:
            self.docs[doc_id] = {
                "doc_id": doc_id,
                "text": content,
                "metadata": json.dumps(
                    {
                        "id": doc_id,
                        "source": "tool",
                        "session_key": "s",
                        "pinned": False,
                        "created_at": "",
                        "updated_at": "",
                    }
                ),
            }
        self.deleted = []
        self.inserted = []

    async def insert(self, content, metadata, id):
        self.docs[id] = {
            "doc_id": id,
            "text": content,
            "metadata": json.dumps(metadata),
        }
        self.inserted.append((content, metadata, id))

    async def delete(self, doc_id):
        self.deleted.append(doc_id)
        self.docs.pop(doc_id, None)

    @property
    def document_storage(self):
        return FakeDocStorage(self.docs)


def make_long_store(tmp_path, existing=None):
    """构建可离线运行的 LongTermMemoryStore（get_or_create 返回假实例）。"""
    store = LongTermMemoryStore(
        str(tmp_path / "lt"), embedding_getter=lambda: [object()]
    )
    db = FakeVecDb(existing)

    async def fake_get_or_create(session_key):
        return db

    store.get_or_create = fake_get_or_create
    return store, db


async def wait_summary_done(mgr: MemoryManager, timeout: float = 2.0) -> None:
    """等待该 manager 的所有总结 worker 跑完。

    worker 只会在消费完 pending 后退出，直接等待其任务即可，
    无需轮询内部状态。
    """
    if not mgr._summary_tasks:
        return
    await asyncio.wait_for(
        asyncio.gather(*list(mgr._summary_tasks), return_exceptions=True), timeout
    )


# ---------------------------------------------------------------------------
# 统一 CRUD 校验与真实错误上报
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_memory_returns_real_id(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    mid = await mgr.save_memory(key, "用户喜欢辣", "short_term", source="manual")
    assert mid
    items = await mgr.list_short_term(key)
    assert [m["id"] for m in items] == [mid]
    assert items[0]["content"] == "用户喜欢辣"


@pytest.mark.asyncio
async def test_save_memory_rejects_invalid_type_and_empty_content(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    with pytest.raises(MemoryValidationError):
        await mgr.save_memory(key, "内容", "mid_term")
    # 长期记忆未配置 EmbeddingProvider：报"不可用"而非返回假 ID
    with pytest.raises(MemoryStoreUnavailableError):
        await mgr.save_memory(key, "内容", "long_term")
    with pytest.raises(MemoryValidationError):
        await mgr.save_memory(key, "", "short_term")
    with pytest.raises(MemoryValidationError):
        await mgr.save_memory(key, "   ", "short_term")
    with pytest.raises(MemoryValidationError):
        await mgr.delete_memory(key, "whatever", "not_a_type")


@pytest.mark.asyncio
async def test_save_memory_strips_and_truncates_content(tmp_path):
    mgr = await init_manager(tmp_path, short_term_max_chars=5)
    mid = await mgr.save_memory("plat:1", "  hello world  ", "short_term")
    items = await mgr.list_short_term("plat:1")
    assert items[0]["content"] == "hello"
    assert items[0]["id"] == mid


@pytest.mark.asyncio
async def test_save_memory_long_term_unavailable_raises(tmp_path):
    # 未配置 embedding_getter → 长期记忆不可用，必须报错而非返回假 ID
    mgr = await init_manager(tmp_path)
    with pytest.raises(MemoryStoreUnavailableError):
        await mgr.save_memory("plat:1", "内容", "long_term")


@pytest.mark.asyncio
async def test_update_memory_validation_and_not_found(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    with pytest.raises(MemoryValidationError):
        await mgr.update_memory(key, "", "内容")
    with pytest.raises(MemoryValidationError):
        await mgr.update_memory(key, "some-id", "  ")
    assert await mgr.update_memory(key, "missing-id", "内容") is False
    mid = await mgr.save_memory(key, "旧内容", "short_term")
    assert await mgr.update_memory(key, mid, "新内容") is True
    items = await mgr.list_short_term(key)
    assert items[0]["content"] == "新内容"


@pytest.mark.asyncio
async def test_delete_memory_honest_false_for_missing(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    assert await mgr.delete_memory(key, "missing-id", "short_term") is False
    mid = await mgr.save_memory(key, "内容", "short_term")
    assert await mgr.delete_memory(key, mid, "short_term") is True
    assert await mgr.list_short_term(key) == []


# ---------------------------------------------------------------------------
# 锁内容量检查
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_short_term_capacity_rejects_when_full(tmp_path):
    mgr = await init_manager(tmp_path, short_term_max_count=2)
    key = "plat:1"
    await mgr.save_memory(key, "一", "short_term")
    await mgr.save_memory(key, "二", "short_term")
    with pytest.raises(MemoryCapacityError):
        await mgr.save_memory(key, "三", "short_term")
    assert len(await mgr.list_short_term(key)) == 2


@pytest.mark.asyncio
async def test_short_term_capacity_is_lock_scoped(tmp_path):
    # 并发写入不超限：容量检查与写入在同一把会话锁内
    mgr = await init_manager(tmp_path, short_term_max_count=2)
    key = "plat:1"
    results = await asyncio.gather(
        *(mgr.save_memory(key, f"内容{i}", "short_term") for i in range(5)),
        return_exceptions=True,
    )
    ok = [r for r in results if not isinstance(r, Exception)]
    full = [r for r in results if isinstance(r, MemoryCapacityError)]
    assert len(ok) == 2
    assert len(full) == 3
    assert len(await mgr.list_short_term(key)) == 2


@pytest.mark.asyncio
async def test_long_term_capacity_check_in_store(tmp_path):
    store, db = make_long_store(tmp_path, existing=[("a", "1"), ("b", "2")])
    with pytest.raises(MemoryCapacityError):
        await store.save("s", "第三条", max_count=2)
    assert db.inserted == []
    mid = await store.save("s", "第三条", max_count=3)
    assert mid in db.docs


# ---------------------------------------------------------------------------
# 共享检索参数
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retrieval_settings_shared_between_paths(tmp_path):
    mgr = await init_manager(
        tmp_path,
        long_term_fetch_k=7,
        long_term_enable_rerank=False,
        long_term_similarity_threshold=0.55,
    )
    rec = RecordingLongTerm()
    mgr.long_term = rec
    key = "plat:1"

    await mgr.search_long_term(key, "查询", top_k=3)
    hits = []
    await mgr.get_memory_prompt(key, "查询", hits=hits)

    expected = {
        "top_k": 3,
        "fetch_k": 7,
        "enable_rerank": False,
        "similarity_threshold": 0.55,
    }
    assert rec.search_calls[0] == expected
    assert rec.search_calls[1]["fetch_k"] == 7
    assert rec.search_calls[1]["enable_rerank"] is False
    assert rec.search_calls[1]["similarity_threshold"] == 0.55

    # 配置变更后两条路径同步生效（同一参数来源）
    mgr.config["long_term_fetch_k"] = 42
    await mgr.search_long_term(key, "查询", top_k=3)
    await mgr.get_memory_prompt(key, "查询")
    assert rec.search_calls[2]["fetch_k"] == 42
    assert rec.search_calls[3]["fetch_k"] == 42


@pytest.mark.asyncio
async def test_memory_search_tool_uses_shared_settings(tmp_path):
    from astrbot_plugin_chat_engine.memory.tools import search_memory_tool

    mgr = await init_manager(tmp_path, long_term_fetch_k=9)
    rec = RecordingLongTerm()
    mgr.long_term = rec

    result = await search_memory_tool(mgr, "plat:1", "查询", 4)
    assert result == "No relevant memories found."
    assert rec.search_calls[0]["top_k"] == 4
    assert rec.search_calls[0]["fetch_k"] == 9


# ---------------------------------------------------------------------------
# 自动总结：interval 与 compression 区分
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interval_reason_gated_by_gap_compression_not_gated(tmp_path):
    mgr = await init_manager(tmp_path, memory_summary_interval=5)
    key = "plat:1"
    await mgr.short_term.add(key, "已有事实")
    await mgr.short_term.increment_turn(key)  # gap = 1 < 5

    p_interval = FakeProvider("ADD: x")
    await mgr._run_summary(key, p_interval, None, None, reason=SUMMARY_REASON_INTERVAL)
    assert p_interval.calls == 0  # interval 触发受间隔门控

    p_comp = FakeProvider("ADD: y")
    await mgr._run_summary(key, p_comp, None, None, reason=SUMMARY_REASON_COMPRESSION)
    assert p_comp.calls == 1  # compression 触发不受间隔门控


@pytest.mark.asyncio
async def test_no_provider_keeps_checkpoint_pending(tmp_path):
    mgr = MemoryManager(make_config(), str(tmp_path / "m2"))
    await mgr.initialize()
    key = "plat:1"
    await mgr.short_term.add(key, "事实")
    await mgr.short_term.increment_turn(key)
    # 无 provider（getter 也没有）：未发起总结，checkpoint 不推进
    await mgr._run_summary(key, None, None, None, reason=SUMMARY_REASON_COMPRESSION)
    data = await mgr.short_term.load(key)
    assert data["last_summary_turn"] == 0


@pytest.mark.asyncio
async def test_failed_llm_attempt_advances_checkpoint(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    await mgr.short_term.add(key, "事实")
    await mgr.short_term.increment_turn(key)
    # LLM 已发起但失败：推进 checkpoint，避免每轮重试风暴
    p = FakeProvider(fail=True)
    await mgr._run_summary(key, p, None, None, reason=SUMMARY_REASON_COMPRESSION)
    data = await mgr.short_term.load(key)
    assert data["last_summary_turn"] == 1


@pytest.mark.asyncio
async def test_empty_content_skips_and_advances_checkpoint(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    await mgr.short_term.increment_turn(key)
    await mgr.short_term.increment_turn(key)  # turn=2，无记忆无上下文
    await mgr._run_summary(
        key, FakeProvider(), None, None, reason=SUMMARY_REASON_COMPRESSION
    )
    data = await mgr.short_term.load(key)
    assert data["last_summary_turn"] == 2


@pytest.mark.asyncio
async def test_on_turn_complete_schedules_by_interval(tmp_path):
    mgr = await init_manager(tmp_path, memory_summary_interval=1)
    key = "plat:1"
    await mgr.short_term.add(key, "事实")

    provider = FakeProvider("ADD: 轮次触发")
    await mgr.on_turn_complete(key, provider, None, None, umo="umo")
    await wait_summary_done(mgr)
    assert provider.calls == 1
    data = await mgr.short_term.load(key)
    assert data["last_summary_turn"] == 1

    # interval <= 0 时不触发
    mgr.config["memory_summary_interval"] = 0
    provider2 = FakeProvider()
    await mgr.on_turn_complete(key, provider2, None, None, umo="umo")
    await wait_summary_done(mgr)
    assert provider2.calls == 0


# ---------------------------------------------------------------------------
# 触发合并（coalescing）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_summary_triggers_coalesce_into_one_followup(tmp_path):
    mgr = await init_manager(tmp_path, memory_summary_interval=1)
    key = "plat:1"
    await mgr.short_term.add(key, "已有记忆")
    await mgr.short_term.increment_turn(key)

    blocker = BlockingProvider()
    mgr._schedule_summary(key, SUMMARY_REASON_INTERVAL, blocker, None, None, umo="u")
    await asyncio.wait_for(blocker.entered.wait(), 2)

    # 运行期间再触发多次：合并为一次 pending（compression 优先保留）
    mgr._schedule_summary(key, SUMMARY_REASON_COMPRESSION, blocker, None, None, umo="u")
    mgr._schedule_summary(key, SUMMARY_REASON_INTERVAL, blocker, None, None, umo="u")
    mgr._schedule_summary(key, SUMMARY_REASON_INTERVAL, blocker, None, None, umo="u")
    assert mgr._summary_running == {key}

    blocker.release.set()
    await wait_summary_done(mgr)

    # 首次 + 合并后补跑一次，不会为每个触发各跑一次完整总结
    assert blocker.calls == 2
    assert not mgr._summary_running
    assert not mgr._summary_pending


# ---------------------------------------------------------------------------
# 快照与检查点
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_summary_checkpoint_uses_snapshot_turn(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    await mgr.short_term.add(key, "事实一")
    await mgr.short_term.increment_turn(key)  # turn=1（快照）

    blocker = BlockingProvider("ADD: 总结新事实")
    task = asyncio.create_task(
        mgr._run_summary(key, blocker, None, None, reason=SUMMARY_REASON_COMPRESSION)
    )
    await asyncio.wait_for(blocker.entered.wait(), 2)

    # 总结（LLM 调用）期间的新轮次与记忆写入
    await mgr.short_term.increment_turn(key)  # turn=2
    await mgr.short_term.add(key, "总结期间新增")

    blocker.release.set()
    await task

    data = await mgr.short_term.load(key)
    # 检查点 = 快照轮数；总结期间的新轮次留给下一次总结
    assert data["last_summary_turn"] == 1
    contents = {m["content"] for m in data["memories"]}
    assert "总结期间新增" in contents  # 并发写入不丢
    assert "总结新事实" in contents


@pytest.mark.asyncio
async def test_replace_memories_atomic_checkpoint_and_stale_ops(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    m1 = await mgr.short_term.add(key, "一")
    m2 = await mgr.short_term.add(key, "二")

    # 快照派生的 DELETE/UPDATE 按当前状态校验：已不存在的 ID 静默跳过
    await mgr.short_term.replace_memories(
        key,
        keeps=[],
        deletes=[m1, "gone-id"],
        adds=["三"],
        updates={"gone-id": "不会生效", m2: "二更新"},
        summary_turn=7,
        max_count=10,
    )
    data = await mgr.short_term.load(key)
    assert data["last_summary_turn"] == 7  # checkpoint 与变更同一次写入
    items = {m["id"]: m["content"] for m in data["memories"]}
    assert m1 not in items
    assert items[m2] == "二更新"
    assert len([c for c in items.values() if c == "三"]) == 1


@pytest.mark.asyncio
async def test_summary_applies_llm_ops_short_term_only(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    m1 = await mgr.short_term.add(key, "待删除")
    m2 = await mgr.short_term.add(key, "待更新")
    await mgr.short_term.increment_turn(key)

    rec = RecordingLongTerm()
    mgr.long_term = rec

    text = f"DELETE: {m1}\nUPDATE: {m2} | 已更新\nADD: 新总结事实"
    provider = FakeProvider(text)
    await mgr._run_summary(key, provider, None, None, reason=SUMMARY_REASON_COMPRESSION)

    data = await mgr.short_term.load(key)
    contents = {m["content"] for m in data["memories"]}
    assert contents == {"已更新", "新总结事实"}
    assert data["last_summary_turn"] == 1
    # 总结只压缩短期记忆，不写/不删长期记忆
    assert rec.saved == []
    assert rec.deleted == []
    assert rec.updated == []


# ---------------------------------------------------------------------------
# 实际的短期记忆压缩（compaction）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_summary_compaction_enforces_capacity_oldest_first(tmp_path):
    mgr = await init_manager(tmp_path, short_term_max_count=3)
    key = "plat:1"
    await mgr.short_term.add(key, "最旧")
    await mgr.short_term.add(key, "中间")
    await mgr.short_term.add(key, "最新")

    provider = FakeProvider("ADD: 超限新事实")
    await mgr._run_summary(key, provider, None, None, reason=SUMMARY_REASON_COMPRESSION)

    data = await mgr.short_term.load(key)
    contents = [m["content"] for m in data["memories"]]
    assert len(contents) == 3
    assert contents == ["中间", "最新", "超限新事实"]  # 最旧的被清理


@pytest.mark.asyncio
async def test_replace_memories_evicts_oldest_beyond_capacity(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    for c in ("一", "二", "三", "四"):
        await mgr.short_term.add(key, c)
    await mgr.short_term.replace_memories(
        key, keeps=[], deletes=[], adds=["五"], updates={}, max_count=3
    )
    data = await mgr.short_term.load(key)
    contents = [m["content"] for m in data["memories"]]
    assert contents == ["三", "四", "五"]


# ---------------------------------------------------------------------------
# 纯文本历史（不加载媒体）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recent_context_uses_repo_and_skips_media(tmp_path):
    mgr = await init_manager(tmp_path)
    rows = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "今晚吃火锅"},
                {"type": "image_ref", "ref": "sha256:abc"},
            ],
        },
        {"role": "assistant", "content": "好的，那就火锅"},
        {"role": "observed", "content": "路人甲：我也去"},
    ]
    ctx = FakeContextMgr(rows)
    text = await mgr._get_recent_context("plat:1", ctx)
    # 走 repo 原始行，不触发 load_context（媒体解析路径）
    assert ctx.load_context_calls == 0
    assert "今晚吃火锅" in text
    assert "好的，那就火锅" in text
    assert "路人甲" not in text  # observed 不参与总结
    assert "sha256:abc" not in text  # 媒体引用不进 prompt


@pytest.mark.asyncio
async def test_recent_context_fallback_is_text_only(tmp_path):
    mgr = await init_manager(tmp_path)
    rows = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "纯文本内容"},
                {"type": "image", "url": "data:image/png;base64,AAAA"},
            ],
        },
    ]
    ctx = NoRepoContextMgr(rows)
    text = await mgr._get_recent_context("plat:1", ctx)
    assert ctx.load_context_calls == 1
    assert "纯文本内容" in text
    assert "data:image/png" not in text


@pytest.mark.asyncio
async def test_recent_context_guards_bad_recent_turns(tmp_path):
    mgr = await init_manager(tmp_path, memory_summary_recent_turns=0)
    ctx = FakeContextMgr([{"role": "user", "content": "内容"}])
    assert await mgr._get_recent_context("plat:1", ctx) == ""
    mgr.config["memory_summary_recent_turns"] = -3
    assert await mgr._get_recent_context("plat:1", ctx) == ""
    assert await mgr._get_recent_context("plat:1", None) == ""


# ---------------------------------------------------------------------------
# 长期记忆删除的真实性
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_long_term_delete_reports_missing_honestly(tmp_path):
    store, db = make_long_store(tmp_path, existing=[("id1", "内容")])
    assert await store.delete("s", "id1") is True
    assert db.deleted == ["id1"]
    # 再次删除：ID 已不存在，返回 False 而非伪造成功
    assert await store.delete("s", "id1") is False
    assert db.deleted == ["id1"]


@pytest.mark.asyncio
async def test_long_term_list_and_pin_roundtrip(tmp_path):
    store, _ = make_long_store(tmp_path)
    mid = await store.save("s", "持久事实", source="manual", pinned=True)
    assert mid
    all_items = await store.list_all("s")
    assert len(all_items) == 1
    assert all_items[0]["id"] == mid
    assert all_items[0]["pinned"] is True
    assert [m["id"] for m in await store.list_pinned("s")] == [mid]


# ---------------------------------------------------------------------------
# 压缩前快照（on_context_compressed snapshot=）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_context_compressed_uses_pre_compression_snapshot(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"

    # 压缩后的库内状态已不含被丢弃的行
    post_rows = [{"role": "user", "content": "压缩后的开场"}]
    ctx = FakeContextMgr(post_rows)
    snapshot_rows = [
        {"role": "user", "content": "被丢弃的行：周五去爬山"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "好，记得带水"},
                {"type": "image_ref", "ref": "sha256:xyz"},
            ],
        },
    ]

    provider = FakeProvider("ADD: 快照总结事实")
    await mgr.on_context_compressed(
        key, provider, None, ctx, umo="umo", snapshot=snapshot_rows
    )
    await wait_summary_done(mgr)

    # 总结基于压缩前快照：被丢弃的行可被总结，且不回读 context_mgr
    assert provider.prompts[0].find("周五去爬山") != -1
    assert provider.prompts[0].find("带水") != -1
    assert provider.prompts[0].find("压缩后的开场") == -1
    assert ctx.repo.get_context_calls == 0
    assert ctx.load_context_calls == 0
    assert "sha256:xyz" not in provider.prompts[0]


@pytest.mark.asyncio
async def test_context_compressed_without_snapshot_loads_from_context(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    ctx = FakeContextMgr([{"role": "user", "content": "普通历史"}])
    provider = FakeProvider()
    await mgr.on_context_compressed(key, provider, None, ctx, umo="umo")
    await wait_summary_done(mgr)
    # 旧行为保持：无快照时从 context_mgr 读纯文本
    assert ctx.repo.get_context_calls == 1
    assert provider.prompts[0].find("普通历史") != -1


@pytest.mark.asyncio
async def test_coalesced_pending_keeps_snapshot_rows(tmp_path):
    mgr = await init_manager(tmp_path, memory_summary_interval=1)
    key = "plat:1"
    await mgr.short_term.add(key, "已有记忆")
    await mgr.short_term.increment_turn(key)

    blocker = BlockingProvider()
    mgr._schedule_summary(key, SUMMARY_REASON_INTERVAL, blocker, None, None, umo="u")
    await asyncio.wait_for(blocker.entered.wait(), 2)

    # 运行期间来的 compression 快照合并进 pending，补跑时仍可用
    snapshot_rows = [{"role": "user", "content": "排队快照里的行"}]
    mgr._schedule_summary(
        key,
        SUMMARY_REASON_COMPRESSION,
        blocker,
        None,
        None,
        umo="u",
        snapshot=snapshot_rows,
    )
    blocker.release.set()
    await wait_summary_done(mgr)

    assert blocker.calls == 2
    assert blocker.prompts[1].find("排队快照里的行") != -1


# ---------------------------------------------------------------------------
# Provider getter：优先按 UMO 取，回退全局
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provider_getter_prefers_umo_when_supported(tmp_path):
    calls = []

    def getter(umo=None):
        calls.append(umo)
        return FakeProvider("ADD: 会话 Provider 总结")

    mgr = MemoryManager(make_config(), str(tmp_path / "m3"), provider_getter=getter)
    await mgr.initialize()
    key = "plat:1"
    await mgr.short_term.add(key, "事实")
    await mgr.short_term.increment_turn(key)

    await mgr._run_summary(key, None, None, None, umo="umo-abc", reason="compression")
    assert calls == ["umo-abc"]  # 按会话 UMO 取 Provider


@pytest.mark.asyncio
async def test_provider_getter_falls_back_to_global(tmp_path):
    calls = []

    def getter():
        calls.append("global")
        return FakeProvider("ADD: 全局 Provider 总结")

    mgr = MemoryManager(make_config(), str(tmp_path / "m4"), provider_getter=getter)
    await mgr.initialize()
    key = "plat:1"
    await mgr.short_term.add(key, "事实")
    await mgr.short_term.increment_turn(key)

    await mgr._run_summary(key, None, None, None, umo="umo-abc", reason="compression")
    assert calls == ["global"]  # 无参 getter 回退为全局获取
    data = await mgr.short_term.load(key)
    assert data["last_summary_turn"] == 1  # Provider 可用，总结完成并推进检查点


# ---------------------------------------------------------------------------
# 会话代际守卫（inflight generation）
# ---------------------------------------------------------------------------


class FakeInflightMgr:
    """InflightManager 替身 — generation 可手动递增模拟 /new 清空。"""

    def __init__(self, gen: int = 1):
        self.gen = gen

    def generation(self, session_key):
        return self.gen

    async def reset_session(self, session_key):
        self.gen += 1
        return self.gen


@pytest.mark.asyncio
async def test_summary_invalidated_by_generation_change(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    await mgr.short_term.add(key, "保留的旧记忆")
    await mgr.short_term.increment_turn(key)

    ctx = FakeContextMgr([{"role": "user", "content": "旧对话"}])
    ctx.inflight_mgr = FakeInflightMgr(gen=1)

    blocker = BlockingProvider("ADD: 旧对话的总结")
    task = asyncio.create_task(
        mgr._run_summary(key, blocker, None, ctx, reason=SUMMARY_REASON_COMPRESSION)
    )
    await asyncio.wait_for(blocker.entered.wait(), 2)

    # 总结期间会话被 /new 清空（代际 +1）
    await ctx.inflight_mgr.reset_session(key)

    blocker.release.set()
    await task

    data = await mgr.short_term.load(key)
    # 旧对话上生成的总结作废：保留的记忆不被清理，检查点不推进
    contents = [m["content"] for m in data["memories"]]
    assert contents == ["保留的旧记忆"]
    assert data["last_summary_turn"] == 0


@pytest.mark.asyncio
async def test_summary_applies_when_generation_stable(tmp_path):
    mgr = await init_manager(tmp_path)
    key = "plat:1"
    await mgr.short_term.add(key, "已有记忆")
    await mgr.short_term.increment_turn(key)

    ctx = FakeContextMgr([{"role": "user", "content": "当前对话"}])
    ctx.inflight_mgr = FakeInflightMgr(gen=5)

    provider = FakeProvider("ADD: 正常提交的总结")
    await mgr._run_summary(key, provider, None, ctx, reason=SUMMARY_REASON_COMPRESSION)

    data = await mgr.short_term.load(key)
    contents = {m["content"] for m in data["memories"]}
    assert "正常提交的总结" in contents
    assert data["last_summary_turn"] == 1  # 代际未变，正常写入并推进检查点
