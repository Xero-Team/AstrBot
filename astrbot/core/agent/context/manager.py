from astrbot import logger
from astrbot.core.utils.error_redaction import safe_error

from ..message import Message
from .compressor import LLMSummaryCompressor, TruncateByTurnsCompressor
from .config import ContextConfig
from .round_utils import split_into_rounds
from .token_counter import EstimateTokenCounter
from .truncator import ContextTruncator


class ContextManager:
    """Context compression manager."""

    def __init__(
        self,
        config: ContextConfig,
    ) -> None:
        """Initialize the context manager.

        There are two strategies to handle context limit reached:
        1. Truncate by turns: remove older messages by turns.
        2. LLM-based compression: use LLM to summarize old messages.

        Args:
            config: The context configuration.
        """
        self.config = config

        self.token_counter = EstimateTokenCounter()
        self.truncator = ContextTruncator()

        if config.llm_compress_provider:
            self.compressor = LLMSummaryCompressor(
                provider=config.llm_compress_provider,
                keep_recent_ratio=config.llm_compress_keep_recent_ratio,
                instruction_text=config.llm_compress_instruction,
                token_counter=self.token_counter,
            )
        else:
            self.compressor = TruncateByTurnsCompressor(
                truncate_turns=config.truncate_turns
            )

    async def process(
        self, messages: list[Message], trusted_token_usage: int = 0
    ) -> list[Message]:
        """Process the messages.

        Args:
            messages: The original message list.

        Returns:
            The processed message list.
        """
        result = messages
        try:
            # 1. 基于轮次的截断 (Enforce max turns)
            if self.config.enforce_max_turns != -1:
                result = self.truncator.truncate_by_turns(
                    result,
                    keep_most_recent_turns=self.config.enforce_max_turns,
                    drop_turns=self.config.truncate_turns,
                )

            if result is not messages and trusted_token_usage > 0:
                before = self.token_counter.count_tokens(messages)
                trusted_token_usage = (
                    int(
                        trusted_token_usage
                        * self.token_counter.count_tokens(result)
                        / before
                    )
                    if before > 0
                    else 0
                )

            # 2. 基于 token 的压缩
            if self.config.max_context_tokens > 0:
                total_tokens = self.token_counter.count_tokens(
                    result, trusted_token_usage
                )

                if self.compressor.should_compress(
                    result, total_tokens, self.config.max_context_tokens
                ):
                    result = await self._run_compression(result, total_tokens)

            return result
        except Exception as e:
            logger.error(f"Error during context processing: {e}", exc_info=True)
            return result

    async def _run_compression(
        self, messages: list[Message], prev_tokens: int
    ) -> list[Message]:
        """Compress or truncate messages to fit the context limit.

        If compression leaves the context too large, drop whole oldest rounds
        until it fits. Preserve the latest round even when it alone exceeds the
        limit so the active request is never discarded.

        Args:
            messages: The original message list.
            prev_tokens: The token count before compression.

        Returns:
            The compressed/truncated message list.
        """
        logger.debug("Compress triggered, starting compression...")

        original_messages = list(messages)
        try:
            messages = await self.compressor(list(original_messages))
        except Exception as e:
            messages = original_messages
            logger.error(
                "Context compression failed, dropping the oldest rounds instead: %s",
                safe_error("", e),
                exc_info=True,
            )

        # double check
        local_tokens = self.token_counter.count_tokens(messages)
        unchanged = messages == original_messages
        scale = (
            prev_tokens / local_tokens
            if unchanged and prev_tokens > local_tokens > 0
            else 1.0
        )
        tokens_after_summary = (
            prev_tokens if unchanged and prev_tokens > local_tokens else local_tokens
        )

        # calculate compress rate
        compress_rate = (tokens_after_summary / self.config.max_context_tokens) * 100
        logger.info(
            f"Compress completed."
            f" {prev_tokens} -> {tokens_after_summary} tokens,"
            f" compression rate: {compress_rate:.2f}%.",
        )

        if not self.compressor.should_compress(
            messages, tokens_after_summary, self.config.max_context_tokens
        ):
            return messages

        logger.info(
            "Context still exceeds max tokens after compression, dropping the oldest rounds..."
        )
        # Drop whole rounds, oldest first, so that tool calls stay with their
        # results. Always keep the latest round, which is the current request.
        first_non_system = next(
            (
                index
                for index, message in enumerate(messages)
                if message.role != "system"
            ),
            len(messages),
        )
        system_messages = messages[:first_non_system]
        rounds = [
            [segment for segment in round_ if isinstance(segment, Message)]
            for round_ in split_into_rounds(messages[first_non_system:])
        ]
        remaining_local = local_tokens
        tokens = tokens_after_summary
        dropped_rounds = 0
        # Built-in estimates are additive and compression checks only use tokens.
        # Custom implementations need updated messages and a full recount.
        incremental_tokens = type(self.token_counter) is EstimateTokenCounter and type(
            self.compressor
        ) in (TruncateByTurnsCompressor, LLMSummaryCompressor)
        while len(rounds) - dropped_rounds > 1 and self.compressor.should_compress(
            messages, tokens, self.config.max_context_tokens
        ):
            dropped_round = rounds[dropped_rounds]
            dropped_rounds += 1
            if incremental_tokens:
                remaining_local = max(
                    0, remaining_local - self.token_counter.count_tokens(dropped_round)
                )
            else:
                messages = system_messages + [
                    message for round_ in rounds[dropped_rounds:] for message in round_
                ]
                remaining_local = self.token_counter.count_tokens(messages)
            if scale > 1.0:
                tokens = int(remaining_local * scale)
            elif unchanged and prev_tokens > local_tokens == 0:
                tokens = int(prev_tokens * (len(rounds) - dropped_rounds) / len(rounds))
            else:
                tokens = remaining_local
        if incremental_tokens and dropped_rounds:
            messages = system_messages + [
                message for round_ in rounds[dropped_rounds:] for message in round_
            ]

        logger.info("Dropped %s oldest round(s).", dropped_rounds)
        if self.compressor.should_compress(
            messages, tokens, self.config.max_context_tokens
        ):
            logger.warning(
                "Context still exceeds max tokens with only the latest round left; "
                "sending it as is."
            )

        return messages
