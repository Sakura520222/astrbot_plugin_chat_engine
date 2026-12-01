"""Tool scanner — enumerate all registered tools from AstrBot's tool system.
Scans plugin-registered tools and MCP tools via FunctionToolManager.func_list.

同名工具去重优先级与框架保持一致（astrbot.core.agent.tool.ToolSet.add_tool
与 astrbot.core.provider.func_tool_manager.FunctionToolManager.get_func）：
优先保留 active=True 的注册；active 状态相同时保留后注册者。

可用性分层标记（describe_tool 返回值逐层可见，避免语义混淆）：
- ``active``: 工具层开关（FunctionTool.active，AstrBot 停用工具/插件时置 False）
- ``plugin_activated``: 插件层开关（star_map activated；MCP 工具无所属插件为 None）
- ``available``: 运行期综合可用（active 且所属插件已激活）
"""

from collections.abc import Callable
from copy import deepcopy

from astrbot.api import logger
from astrbot.core.agent.tool import ToolSet
from astrbot.core.star.star import star_map


class ToolScanner:
    """工具扫描器 — 扫描所有已注册的 Tools"""

    def __init__(self, llm_tool_manager):
        """
        Args:
            llm_tool_manager: FunctionToolManager instance from
                              self.context.get_llm_tool_manager()
        """
        self.manager = llm_tool_manager

    @staticmethod
    def _resolve_module_path(tool) -> str | None:
        """解析工具所属插件模块路径。

        FunctionToolManager.spec_to_func 创建的工具不带 handler_module_path
        （注册早于插件加载完成），框架随后在两处补写：star_manager 装载
        生命周期按 handler.__module__ 匹配回填，Context.add_llm_tools 运行期
        注册路径即时解析。补写前扫描到该工具时，此处回退 handler.__module__；
        仅当该模块命中 star_map 时才视为插件工具——MCP 工具（无 handler 或
        handler.__module__ 指向框架模块）与包装/临时工具不会被误判。
        """
        module_path = getattr(tool, "handler_module_path", None)
        if module_path:
            return module_path
        handler_module = getattr(getattr(tool, "handler", None), "__module__", None)
        if handler_module and handler_module in star_map:
            return handler_module
        return None

    @staticmethod
    def is_tool_available(tool) -> bool:
        """判断工具当前是否可用（active 且所属插件已激活）。

        需同时满足两个条件：
        1. tool.active 为 True — AstrBot 在插件被禁用（turn_off_plugin）
           或工具被单独停用时置为 False
        2. 所属插件已激活 — AstrBot 重启后仅按 inactivated_llm_tools 恢复
           active 标志，被禁用插件的工具仍以 active=True 注册在 func_list，
           需通过 star_map 的 activated 状态兜底判断

        MCP 工具无所属插件（handler_module_path 为空），仅检查 active。
        插件归属按 _resolve_module_path 解析（字段缺失时回退
        handler.__module__）。
        """
        if not getattr(tool, "active", True):
            return False
        module_path = ToolScanner._resolve_module_path(tool)
        if module_path:
            plugin_meta = star_map.get(module_path)
            if plugin_meta is not None and not getattr(plugin_meta, "activated", False):
                return False
        return True

    @staticmethod
    def _prefer_tool(current, candidate):
        """同名工具去重规则，与框架 ToolSet.add_tool / get_func 一致。

        优先保留 active=True 的注册；active 状态相同时保留后注册者。
        """
        if current is None:
            return candidate
        current_active = bool(getattr(current, "active", True))
        candidate_active = bool(getattr(candidate, "active", True))
        if candidate_active or not current_active:
            return candidate
        return current

    def _iter_func_list(self) -> list:
        """读取 manager.func_list；管理器不可用时视为空，不阻断构建。"""
        try:
            return list(self.manager.func_list)
        except Exception as e:
            logger.warning(f"[ChatEngine] 读取工具列表失败: {e}")
            return []

    def scan_all_tools(self) -> list[dict]:
        """扫描所有注册的工具 (plugin + MCP)

        当前 AstrBot 的 FunctionToolManager 只维护 func_list（插件注册 +
        MCP 工具），没有管理器级 builtin 工具注册表。同名工具按框架
        优先级去重（见 _prefer_tool），每个名称只输出一条有效记录。

        Returns:
            list[dict]: 工具信息列表，每项包含 name, description, parameters, source, available
        """
        effective: dict[str, object] = {}
        for tool in self._iter_func_list():
            effective[tool.name] = self._prefer_tool(effective.get(tool.name), tool)

        tools = []
        for tool in effective.values():
            source = "mcp" if getattr(tool, "mcp_server_name", None) else "plugin"
            tools.append(self._tool_to_info(tool, source))
        return tools

    def _tool_to_info(self, tool, source: str) -> dict:
        """将 FunctionTool 转为信息字典"""
        return {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": tool.parameters if isinstance(tool.parameters, dict) else {},
            "source": source,
            "available": self.is_tool_available(tool),
        }

    def build_active_tool_set(
        self,
        enabled_names: set[str],
        eligible: Callable[[object], bool] | None = None,
    ) -> ToolSet:
        """构建只包含已启用工具的 ToolSet

        Args:
            enabled_names: 已启用的工具名称集合
            eligible: 可选谓词 (tool -> bool)。返回 False 的工具即使名称已启用
                也被剔除，用于运行期开关（如按配置隐藏 Chat Engine 自带工具）。
                谓词抛异常时按不通过处理（fail closed）。

        Returns:
            ToolSet: 可传递给 provider.text_chat(func_tool=...) 的工具集。
                同名工具的去重交给 ToolSet.add_tool，与框架下发行为一致。
        """
        tool_set = ToolSet()

        for tool in self._iter_func_list():
            if tool.name not in enabled_names:
                continue
            if not self.is_tool_available(tool):
                continue
            if eligible is not None:
                try:
                    if not eligible(tool):
                        continue
                except Exception:
                    continue
            # 同名冲突（含 active 优先级）由 ToolSet.add_tool 按框架语义裁决
            tool_set.add_tool(tool)

        return tool_set

    @staticmethod
    def describe_tool(tool) -> dict:
        """单个工具的有效快照：描述与真实 schema 同源。

        Returns:
            dict: 含 name / description / parameters(deepcopy) / source /
            active / plugin_activated / available / handler_module_path。
            handler_module_path 为解析值：字段缺失时按 _resolve_module_path
            回退 handler.__module__（仅 star_map 命中时）。
        """
        module_path = ToolScanner._resolve_module_path(tool)
        plugin_meta = star_map.get(module_path) if module_path else None
        plugin_activated = (
            None
            if plugin_meta is None
            else bool(getattr(plugin_meta, "activated", False))
        )
        return {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": deepcopy(tool.parameters)
            if isinstance(tool.parameters, dict)
            else {},
            "source": "mcp" if getattr(tool, "mcp_server_name", None) else "plugin",
            "active": bool(getattr(tool, "active", True)),
            "plugin_activated": plugin_activated,
            "available": ToolScanner.is_tool_available(tool),
            "handler_module_path": module_path,
        }

    def describe_tool_set(self, tool_set) -> list[dict]:
        """对 ToolSet 内的工具生成有效快照（同步）。

        这是"描述与 schema 的单一事实来源"：system prompt 文本与传给
        Provider 的 func_tool 由同一批工具对象生成，二者不会漂移。

        Returns:
            list[dict]: 逐项 describe_tool 的结果；tool_set 不可用时为空列表。
        """
        try:
            tools = list(tool_set.tools)
        except Exception:
            return []
        return [self.describe_tool(tool) for tool in tools]

    def build_tool_description_text(
        self, tools_info: list[dict], enabled_names: set[str]
    ) -> str:
        """构建工具描述文本 (用于写入 system prompt)

        只包含已启用的工具。格式便于 LLM 理解。
        """
        lines = []
        for info in tools_info:
            if info["name"] not in enabled_names:
                continue
            # 所属插件未启用 / 工具已被 AstrBot 停用的工具不暴露给 LLM
            if not info.get("available", True):
                continue
            desc = info["description"] or "无描述"
            params = info.get("parameters", {})
            param_str = ""
            if params and params.get("properties"):
                param_parts = []
                props = params["properties"]
                required = params.get("required", [])
                for pname, pinfo in props.items():
                    ptype = pinfo.get("type", "any")
                    pdesc = pinfo.get("description", "")
                    req = " (必填)" if pname in required else ""
                    param_parts.append(f"  - {pname} ({ptype}){req}: {pdesc}")
                if param_parts:
                    param_str = "\n参数:\n" + "\n".join(param_parts)

            lines.append(f"- **{info['name']}**: {desc}{param_str}")

        if not lines:
            return ""
        return "你可以使用以下工具:\n\n" + "\n\n".join(lines)
