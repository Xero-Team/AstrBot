from collections.abc import AsyncGenerator
from typing import Any

from .mcp_wire_types import CallToolResult
from .run_context import ContextWrapper
from .tool import FunctionTool


class BaseFunctionToolExecutor[TContext]:
    @classmethod
    def execute(
        cls,
        tool: FunctionTool,
        run_context: ContextWrapper[TContext],
        **tool_args: Any,
    ) -> AsyncGenerator[Any | CallToolResult]: ...
