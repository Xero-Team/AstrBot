from dataclasses import dataclass

from ..chat_model import ChatModel


@dataclass
class ContextConfig:
    """Context configuration class."""

    max_context_tokens: int = 0
    """Maximum number of context tokens. <= 0 means no limit."""
    llm_compress_instruction: str | None = None
    """Instruction prompt for LLM-based compression."""
    llm_compress_keep_recent_ratio: float = 0.15
    """Percent of current context tokens to keep as exact recent context during LLM-based compression."""
    llm_compress_provider: ChatModel | None = None
    """Chat model used for compression tasks. The runner defaults to the chat model."""
    compress_old_turns: bool = False
    """Whether to drop old-turn tool chains and historical reasoning."""
    compress_keep_recent_turns: int = 3
    """Number of recent rounds kept untouched by old-turn compression."""
    compress_batch_size: int = 5
    """Staircase step size for the old-turn compression boundary."""
