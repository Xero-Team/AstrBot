"""Resolved session settings for one main-agent build."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from astrbot.core.llm_error_messages import (
    LLM_ERROR_MESSAGE_EXTRA_KEY as LLM_ERROR_MESSAGE_EXTRA_KEY,
)


@dataclass(slots=True)
class MainAgentBuildConfig:
    """The main agent build configuration.
    Most of the configs can be found in the cmd_config.json"""

    tool_call_timeout: int
    """The timeout (in seconds) for a tool call.
    When the tool call exceeds this time,
    a timeout error as a tool result will be returned.
    """
    tool_schema_mode: str = "full"
    """The tool schema mode, can be 'full' or 'skills-like'."""
    streaming_response: bool = True
    """Whether to use streaming response."""
    sanitize_context_by_modalities: bool = False
    """Whether to sanitize the context based on the provider's supported modalities.
    This will remove unsupported message types(e.g. image) from the context to prevent issues."""
    kb_agentic_mode: bool = False
    """Whether to use agentic mode for knowledge base retrieval.
    This will inject the knowledge base query tool into the main agent's toolset to allow dynamic querying."""
    context_limit_reached_strategy: str = "llm_compress"
    """The strategy to handle context length limit reached."""
    llm_compress_instruction: str = ""
    """The instruction for compression in llm_compress strategy."""
    llm_compress_keep_recent_ratio: float = 0.15
    """Percent of current context tokens to keep as exact recent context during llm_compress strategy."""
    llm_compress_provider_id: str = ""
    """The provider ID for the LLM used in context compression."""
    max_context_length: int = 50
    """The maximum number of turns to keep in context. -1 means no limit.
    This enforce max turns before compression"""
    dequeue_context_length: int = 10
    """The number of oldest turns to remove when context length limit is reached."""
    fallback_max_context_tokens: int = 128000
    """Fallback context limit when the runtime metadata catalog has no model entry."""
    llm_safety_mode: bool = True
    """This will inject healthy and safe system prompt into the main agent,
    to prevent LLM output harmful information"""
    safety_mode_strategy: str = "system_prompt"
    computer_use_runtime: str = "none"
    """The runtime for agent computer use: none or local."""
    allow_computer_tools: bool = True
    """Whether request tools may include computer capabilities."""
    add_cron_tools: bool = True
    """This will add cron job management tools to the main agent for proactive cron job execution."""
    provider_settings: dict = field(default_factory=dict)
    provider_id_override: str = ""
    """Preferred chat provider for this request, read from persisted config.

    A preference, not a requirement: an id that no longer resolves to a chat
    model is skipped with a warning, and selection continues with the request's
    own provider choice and then the session/profile default. This is set by
    the BTW loop models. A provider chosen for the request itself arrives as
    ``selected_provider`` instead, and that one fails loudly.
    """
    fallback_provider_ids: list[str] = field(default_factory=list)
    request_max_retries: int = 5
    subagent_orchestrator: dict = field(default_factory=dict)
    timezone: str | None = None
    max_quoted_fallback_images: int = 20
    """Maximum number of images injected from quoted-message fallback extraction."""


def _mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}
