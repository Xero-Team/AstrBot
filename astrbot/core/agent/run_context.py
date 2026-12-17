from typing import Generic

from pydantic import Field
from pydantic.dataclasses import dataclass

from .message import Message
from .tool import TContext as TContext
from .tool import ToolSet


@dataclass
class ContextWrapper(Generic[TContext]):  # noqa: UP046  # public TypeVar is re-exported
    """A context for running an agent, which can be used to pass additional data or state."""

    context: TContext
    messages: list[Message] = Field(default_factory=list)
    """This field stores the llm message context for the agent run, agent runners will maintain this field automatically."""
    tool_call_timeout: int = 120  # Default tool call timeout in seconds
    tools: ToolSet | None = None
    """The executable tools available to this run."""


NoContext = ContextWrapper[None]
