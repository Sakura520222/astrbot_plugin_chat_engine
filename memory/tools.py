"""Memory tool implementations — called from @llm_tool methods in main.py.

工具层只做参数整形与错误信息映射；CRUD 校验、容量检查、检索参数
统一由 MemoryManager 承担，避免与 manager 各自复制一份逻辑。
"""

from .errors import MemoryStoreError


async def save_memory_tool(
    memory_mgr,
    session_key: str,
    content: str,
    mem_type: str,
    source: str = "tool",
    pinned: bool = False,
) -> str:
    """保存一条记忆。"""
    try:
        mid = await memory_mgr.save_memory(
            session_key, content, mem_type, source=source, pinned=pinned
        )
    except MemoryStoreError as e:
        return str(e)
    label = "short-term" if mem_type == "short_term" else "long-term"
    status = ", pinned" if mem_type == "long_term" and pinned else ""
    return f"Saved to {label} memory (id: {mid}{status})"


async def search_memory_tool(
    memory_mgr, session_key: str, query: str, top_k: int = 5
) -> str:
    """搜索长期记忆。"""
    if not memory_mgr.long_term.available:
        return "Long-term memory is not available (no EmbeddingProvider configured)."

    # 限制 top_k 范围
    top_k = max(1, min(top_k, 20))

    results = await memory_mgr.search_long_term(session_key, query, top_k=top_k)

    if not results:
        return "No relevant memories found."

    lines = []
    for r in results:
        lines.append(f"[id:{r['id']}] (similarity: {r['similarity']}) {r['content']}")
    return "\n".join(lines)


async def update_memory_tool(
    memory_mgr, session_key: str, mem_id: str, content: str
) -> str:
    """更新一条记忆（自动查找短期/长期）。"""
    try:
        ok = await memory_mgr.update_memory(session_key, mem_id, content)
    except MemoryStoreError as e:
        return str(e)
    if ok:
        return "Memory updated."
    return "Memory not found."


async def delete_memory_tool(
    memory_mgr, session_key: str, mem_id: str, mem_type: str
) -> str:
    """删除一条记忆。"""
    try:
        ok = await memory_mgr.delete_memory(session_key, mem_id, mem_type)
    except MemoryStoreError as e:
        return str(e)
    if ok:
        return "Memory deleted."
    return "Memory not found."
