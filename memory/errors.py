"""Memory subsystem exceptions — explicit failure contract for CRUD operations.

统一错误契约：CRUD 不再返回伪造的 ID / 假成功，
输入非法、容量已满、存储不可用、写入失败分别抛出对应异常，
由上层（LLM 工具 / WebUI API）映射为可读的错误信息。
"""

from __future__ import annotations


class MemoryStoreError(Exception):
    """记忆子系统错误基类。"""


class MemoryValidationError(MemoryStoreError, ValueError):
    """输入非法：mem_type 不支持、内容为空、记忆 ID 为空等。"""


class MemoryCapacityError(MemoryStoreError, RuntimeError):
    """记忆容量已满，拒绝写入。"""


class MemoryStoreUnavailableError(MemoryStoreError, RuntimeError):
    """长期记忆存储不可用（无 EmbeddingProvider）。"""


class MemoryOperationError(MemoryStoreError, RuntimeError):
    """存储层写入/更新操作失败。"""
