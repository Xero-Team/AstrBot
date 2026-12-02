"""Sub-agent handoff tool registration."""

from typing import TYPE_CHECKING

from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.tool import ToolSet

if TYPE_CHECKING:
    from astrbot.core.execution_context import CoreExecutionContext


def _add_subagent_tools(
    req: ProviderRequest,
    plugin_context: CoreExecutionContext,
    tool_manager,
) -> None:
    orchestrator_config = plugin_context.get_config().get("subagent_orchestrator", {})
    orchestrator = plugin_context.subagent_orchestrator
    if not orchestrator_config.get("main_enable", False) or not orchestrator:
        return

    assigned_tools: set[str] = set()
    agents = orchestrator_config.get("agents", [])
    if isinstance(agents, list):
        for agent in agents:
            if not isinstance(agent, dict) or agent.get("enabled", True) is False:
                continue
            prompt_tools = None
            if prompt_id := agent.get("prompt_id"):
                prompt = plugin_context.prompt_manager.get_runtime_prompt_by_id(
                    prompt_id
                )
                if prompt is not None:
                    prompt_tools = prompt.get("tools")
            tools = prompt_tools if prompt_tools is not None else agent.get("tools", [])
            if tools is None:
                assigned_tools.update(
                    tool.name
                    for tool in tool_manager.func_list
                    if not isinstance(tool, HandoffTool)
                )
            elif isinstance(tools, list):
                assigned_tools.update(
                    name for tool in tools if (name := str(tool).strip())
                )

    if req.func_tool is None:
        req.func_tool = ToolSet()
    for tool in orchestrator.handoffs:
        req.func_tool.add_tool(tool)

    if orchestrator_config.get("remove_main_duplicate_tools", False):
        handoff_names = {tool.name for tool in orchestrator.handoffs}
        for tool_name in assigned_tools - handoff_names:
            req.func_tool.remove_tool(tool_name)

    if router_prompt := str(
        orchestrator_config.get("router_system_prompt", "")
    ).strip():
        req.system_prompt += f"\n{router_prompt}\n"
