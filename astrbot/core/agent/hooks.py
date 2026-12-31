from dataclasses import dataclass

from astrbot.core.agent.tool import FunctionTool

from .llm_types import LLMResponse
from .mcp_wire_types import CallToolResult
from .run_context import ContextWrapper


@dataclass(frozen=True, slots=True)
class LLMCallInfo:
    """Privacy-trimmed metadata for one model request.

    ``latest_user_text`` is redacted and length-limited so hooks can log or
    sample without capturing credentials or the whole conversation.
    """

    session_id: str = ""
    provider_id: str = ""
    model: str = ""
    latest_user_text: str = ""


class BaseAgentRunHooks[TContext]:
    async def on_agent_begin(self, run_context: ContextWrapper[TContext]) -> None: ...
    async def on_llm_start(
        self,
        run_context: ContextWrapper[TContext],
        call: LLMCallInfo,
    ) -> None: ...
    async def on_llm_end(
        self,
        run_context: ContextWrapper[TContext],
        llm_response: LLMResponse,
        call: LLMCallInfo,
    ) -> None: ...
    async def on_tool_start(
        self,
        run_context: ContextWrapper[TContext],
        tool: FunctionTool,
        tool_args: dict | None,
    ) -> None: ...
    async def on_tool_end(
        self,
        run_context: ContextWrapper[TContext],
        tool: FunctionTool,
        tool_args: dict | None,
        tool_result: CallToolResult | None,
    ) -> None: ...
    async def on_agent_done(
        self,
        run_context: ContextWrapper[TContext],
        llm_response: LLMResponse,
    ) -> None: ...
