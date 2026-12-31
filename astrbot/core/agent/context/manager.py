from ..message import Message
from .compressor import LLMSummaryCompressor
from .config import ContextConfig
from .token_counter import EstimateTokenCounter
from .turn_compactor import compress_old_turns


class ContextManager:
    """Compress conversation history when the token budget is reached."""

    def __init__(self, config: ContextConfig) -> None:
        self.config = config
        self.token_counter = EstimateTokenCounter()
        self.compressor = None
        if config.llm_compress_provider is not None:
            self.compressor = LLMSummaryCompressor(
                provider=config.llm_compress_provider,
                keep_recent_ratio=config.llm_compress_keep_recent_ratio,
                instruction_text=config.llm_compress_instruction,
                token_counter=self.token_counter,
            )

    async def process(
        self,
        messages: list[Message],
        trusted_token_usage: int = 0,
        *,
        tool_token_usage: int = 0,
        hard_limit_only: bool = False,
    ) -> list[Message]:
        """Summarize history without discarding turns on overflow or failure.

        Args:
            messages: Original conversation including the current request.
            trusted_token_usage: Token count reported by the model, if available.
            tool_token_usage: Fixed token estimate for the request tool schemas.
                It is added when the usage must be estimated locally; a model
                reported usage already covers the request's tools.
            hard_limit_only: Only compress when the estimated usage exceeds the
                hard context window instead of the soft threshold.

        Returns:
            Compressed history or the original messages if no summary is needed.

        Raises:
            RuntimeError: If the summary model fails.
        """
        if self.config.compress_old_turns:
            projected = compress_old_turns(
                messages,
                keep_recent_turns=self.config.compress_keep_recent_turns,
                batch_size=self.config.compress_batch_size,
            )
            if projected != messages:
                # The reported usage measured the pre-projection context.
                trusted_token_usage = 0
            messages = projected
        limit = self.config.max_context_tokens
        if limit <= 0 or self.compressor is None:
            return messages

        tokens = self.token_counter.count_tokens(messages, trusted_token_usage)
        if trusted_token_usage <= 0:
            tokens += max(0, tool_token_usage)
        if not self.compressor.should_compress(
            messages,
            tokens,
            limit,
            hard_limit_only=hard_limit_only,
        ):
            return messages

        return await self.compressor(list(messages))
