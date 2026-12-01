"""Tool state manager — tracks enabled/disabled tools using the database."""

from collections.abc import Callable

from astrbot.api import logger
from astrbot.core.agent.tool import ToolSet

from ..db.tool_config_repo import ToolConfigRepository
from .scanner import ToolScanner


class ChatToolManager:
    """工具管理器 — 管理工具的启用/禁用状态和扫描同步"""

    def __init__(self, scanner: ToolScanner, config_repo: ToolConfigRepository):
        self.scanner = scanner
        self.repo = config_repo
        self._cached_disabled: set[str] | None = None

    async def refresh_tools(self) -> list[dict]:
        """扫描并同步工具列表到数据库。返回所有工具信息。"""
        tools_info = self.scanner.scan_all_tools()
        try:
            await self.repo.sync_tools(tools_info)
        except Exception as e:
            logger.error(f"[ChatEngine] 同步工具配置失败: {e}")

        # 刷新缓存
        self._cached_disabled = None
        return tools_info

    async def _get_disabled_tools_cached(self) -> set[str]:
        """获取数据库中的用户禁用偏好 (带缓存，仅 enable/disable 时变化)"""
        if self._cached_disabled is None:
            self._cached_disabled = await self.repo.get_disabled_tools()
        return self._cached_disabled

    async def get_enabled_names(self) -> set[str]:
        """获取已启用且当前可用的工具名称集合。

        用户禁用偏好来自数据库（带缓存）；工具可用性（所属插件已启用、
        工具未被 AstrBot 停用）每次实时扫描，插件启停后立即生效。
        """
        disabled = await self._get_disabled_tools_cached()
        all_tools = self.scanner.scan_all_tools()
        available_names = {t["name"] for t in all_tools if t.get("available", True)}
        return available_names - disabled

    async def get_all_tools_info(self) -> list[dict]:
        """获取所有工具信息 (含启用状态)"""
        tools_info = self.scanner.scan_all_tools()
        disabled = await self.repo.get_disabled_tools()
        for info in tools_info:
            info["enabled"] = info["name"] not in disabled
        return tools_info

    async def enable_tool(self, tool_name: str) -> None:
        """启用工具"""
        await self.repo.set_tool_enabled(tool_name, True)
        self._cached_disabled = None

    async def disable_tool(self, tool_name: str) -> None:
        """禁用工具"""
        await self.repo.set_tool_enabled(tool_name, False)
        self._cached_disabled = None

    async def build_active_tool_set(
        self, eligible: Callable[[object], bool] | None = None
    ):
        """构建已启用工具的 ToolSet。

        Args:
            eligible: 可选谓词 (tool -> bool)。返回 False 的工具在数据库启用
                状态下仍被剔除，用于运行期开关（如按配置隐藏 Chat Engine
                自带工具）。谓词抛异常时按不通过处理（fail closed）。

        Returns:
            ToolSet: 同名工具按框架 ToolSet.add_tool 语义去重后的有效工具集。
        """
        enabled = await self.get_enabled_names()
        return self.scanner.build_active_tool_set(enabled, eligible=eligible)

    async def can_execute(self, tool) -> bool:
        """执行前防御性守卫：数据库未禁用 且 真实可用。

        用于工具实际执行前复核（如拦截其他插件经 hook 注入的、与本地已
        禁用工具同名的提案）。判定 fail closed：tool 为空或检查抛异常
        时返回 False。

        DB 禁用偏好复用缓存（缓存仅经本管理器的 enable/disable/refresh
        变化）；可用性（active / 所属插件激活）实时检查。
        """
        try:
            if tool is None:
                return False
            if tool.name in await self._get_disabled_tools_cached():
                return False
            return self.scanner.is_tool_available(tool)
        except Exception as e:
            logger.warning(f"[ChatEngine] 工具执行守卫检查失败: {e}")
            return False

    async def filter_tool_set(
        self, tool_set, eligible: Callable[[object], bool] | None = None
    ) -> ToolSet:
        """过滤（可能被 hook 增补过的）工具集，返回新 ToolSet。

        规则：
        - 名称在数据库中被禁用的工具一律剔除——包括 hook 注入的同名
          临时工具，防止以同名提案绕过本地禁用偏好；
        - 真实可用性不通过（active=False 或所属插件已停用）的工具剔除；
        - eligible 谓词不通过的工具剔除，语义与 build_active_tool_set 一致
          （返回 False 或抛异常均按不通过处理，fail closed）；
        - 其余不在 func_list 中的 hook 临时工具原样保留。

        同名冲突交给 ToolSet.add_tool 按框架语义裁决。
        """
        filtered = ToolSet()
        if tool_set is None:
            return filtered
        try:
            tools = list(tool_set.tools)
        except Exception:
            return filtered

        disabled = await self._get_disabled_tools_cached()
        for tool in tools:
            try:
                if tool.name in disabled:
                    continue
                if not self.scanner.is_tool_available(tool):
                    continue
                if eligible is not None and not eligible(tool):
                    continue
            except Exception:
                continue
            filtered.add_tool(tool)
        return filtered

    def describe_tool_set(self, tool_set) -> list[dict]:
        """同步生成工具集的有效快照 — 描述与实际下发 schema 同源。

        上层可基于同一快照渲染 system prompt 文本与做数据库同步，
        保证描述不会与真正传给 Provider 的工具 schema 漂移。

        Returns:
            list[dict]: 每项含 name / description / parameters(deepcopy) /
            source / active / plugin_activated / available / handler_module_path。
            分层标记语义见 ToolScanner 模块 docstring。
        """
        return self.scanner.describe_tool_set(tool_set)

    async def build_tool_description_text(
        self, eligible: Callable[[object], bool] | None = None
    ) -> str:
        """构建已启用工具的描述文本。

        文本由与 build_active_tool_set 相同规则产出的工具集渲染，
        保证 prompt 描述与实际下发给 Provider 的工具 schema 一致。
        """
        tool_set = await self.build_active_tool_set(eligible=eligible)
        snapshot = self.scanner.describe_tool_set(tool_set)
        names = {info["name"] for info in snapshot}
        return self.scanner.build_tool_description_text(snapshot, names)
