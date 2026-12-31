import asyncio
from typing import TYPE_CHECKING

from ..chat_model import ChatModel
from ..message import Message
from .modalities import (
    log_context_sanitize_stats,
    sanitize_contexts_by_modalities,
)
from .token_counter import EstimateTokenCounter

if TYPE_CHECKING:
    from astrbot import logger
else:
    try:
        from astrbot import logger
    except ImportError:
        import logging

        logger = logging.getLogger("astrbot")

from astrbot.core.utils.error_redaction import safe_error


def _extract_system_messages(messages: list[Message]) -> list[Message]:
    """Return the leading system messages from a message list."""
    result = []
    for msg in messages:
        if msg.role == "system":
            result.append(msg)
        else:
            break
    return result


def _is_durable_message(message: Message) -> bool:
    """Return whether a non-system message has persisted content to summarize."""
    if message._no_save:
        return False
    if isinstance(message.content, list):
        return bool(message.tool_calls) or any(
            not getattr(part, "_no_save", False) for part in message.content
        )
    return True


def _summary_context_messages(rounds: list[list[Message]]) -> list[Message]:
    """Return the durable summary request messages for the selected rounds."""
    result: list[Message] = []
    for rnd in rounds:
        for message in rnd:
            if message._no_save:
                continue
            if isinstance(message.content, list) and any(
                getattr(part, "_no_save", False) for part in message.content
            ):
                durable_parts = [
                    part
                    for part in message.content
                    if not getattr(part, "_no_save", False)
                ]
                if not durable_parts and not message.tool_calls:
                    continue
                if not durable_parts:
                    message = message.model_copy(update={"content": None})
                else:
                    message = message.model_copy(update={"content": durable_parts})
            result.append(message)
    return result


class LLMSummaryCompressor:
    """LLM-based summary compressor.
    Uses LLM to summarize old conversation history while keeping a recent token
    budget as exact context.
    """

    TASK_CONTINUATION_INSTRUCTION = (
        "If a task appears to be in progress, end the summary with the latest "
        "known result and the concrete next step to continue the task."
    )

    def __init__(
        self,
        provider: ChatModel,
        keep_recent_ratio: float = 0.15,
        instruction_text: str | None = None,
        compression_threshold: float = 0.82,
        token_counter: EstimateTokenCounter | None = None,
    ) -> None:
        """Initialize the LLM summary compressor.

        Args:
            provider: The chat model used to generate summaries.
            keep_recent_ratio: Ratio of current context tokens to keep as recent
                exact context. Clamped to 0-0.3.
            instruction_text: Custom instruction for summary generation.
            compression_threshold: The compression trigger threshold (default: 0.82).
        """
        self.provider = provider
        self.keep_recent_ratio = min(max(float(keep_recent_ratio), 0.0), 0.3)
        self.compression_threshold = compression_threshold
        self.token_counter = token_counter or EstimateTokenCounter()

        self.instruction_text = instruction_text or (
            "Based on our full conversation history, produce a concise summary of key takeaways and/or project progress.\n"
            "The primary goal of this summary is to enable seamless continuation of the work that follows.\n"
            "1. Systematically cover all core topics discussed and the final conclusion/outcome for each; clearly highlight the latest primary focus.\n"
            "2. If any tools were used, summarize tool usage (total call count) and extract the most valuable insights from tool outputs.\n"
            "3. If any materials (files, documents, code, references) were read during the conversation that may be helpful for subsequent work, list each one with its scope and path.\n"
            "4. If there was an initial user goal, state it first and describe the current progress/status.\n"
            "5. Write the summary in the user's language.\n"
        )

    def should_compress(
        self,
        messages: list[Message],
        current_tokens: int,
        max_tokens: int,
        *,
        hard_limit_only: bool = False,
    ) -> bool:
        """Check if compression is needed.

        Args:
            messages: The message list to evaluate.
            current_tokens: The current token count.
            max_tokens: The maximum allowed tokens.
            hard_limit_only: Only trigger when the hard token window is exceeded.

        Returns:
            True if compression is needed, False otherwise.
        """
        if max_tokens <= 0 or current_tokens <= 0:
            return False
        if hard_limit_only:
            return current_tokens > max_tokens
        usage_rate = current_tokens / max_tokens
        return usage_rate > self.compression_threshold

    def _split_recent_rounds_by_token_ratio(
        self,
        rounds: list[list[Message]],
        total_tokens: int,
    ) -> tuple[list[list[Message]], list[list[Message]]]:
        """Split rounds into summarised history and exact recent context.

        The token budget is computed from the current context token count and
        `keep_recent_ratio`, then floored by `int(...)`. Mapping that budget to
        rounds is round-granular: a positive ratio always preserves the latest
        whole round, even if that round itself exceeds the budget. Earlier
        rounds are added only while the accumulated recent rounds stay within
        the budget. No round is split.
        """
        if not rounds or self.keep_recent_ratio <= 0 or total_tokens <= 0:
            return rounds, []

        budget = max(1, int(total_tokens * self.keep_recent_ratio))
        used = 0
        recent_start = len(rounds)

        for idx in range(len(rounds) - 1, -1, -1):
            round_tokens = self.token_counter.count_tokens(rounds[idx])
            if used > 0 and used + round_tokens > budget:
                break
            used += round_tokens
            recent_start = idx

        return rounds[:recent_start], rounds[recent_start:]

    async def __call__(self, messages: list[Message]) -> list[Message]:
        """Use LLM to generate a summary of the conversation history.

        Uses round-based splitting to preserve user-assistant turn boundaries.

        Args:
            messages: Conversation history including the active request.

        Returns:
            The summary and retained context, or the input if there is no history to summarize.

        Raises:
            RuntimeError: If the model fails or returns no summary.
        """
        from .round_utils import split_into_rounds

        rounds = split_into_rounds(messages)
        message_rounds = [
            [seg for seg in rnd if isinstance(seg, Message)] for rnd in rounds
        ]
        total_tokens = self.token_counter.count_tokens(messages)
        old_rounds, recent_rounds = self._split_recent_rounds_by_token_ratio(
            message_rounds,
            total_tokens,
        )

        if not messages:
            return messages
        trailing = next(
            (
                m
                for m in reversed(messages)
                if not (m.role == "user" and m._turn_continuation)
            ),
            messages[-1],
        )
        is_tool_loop = trailing.role == "tool" or (
            trailing.role == "assistant" and bool(trailing.tool_calls)
        )
        if (
            (messages[-1].role == "user" or is_tool_loop)
            and old_rounds
            and old_rounds[-1]
            and old_rounds[-1][-1] is messages[-1]
        ):
            old_rounds, recent_rounds = (
                old_rounds[:-1],
                [old_rounds[-1], *recent_rounds],
            )

        def _has_summarizable(rnds: list[list[Message]]) -> bool:
            return any(
                m.role != "system" and _is_durable_message(m) for r in rnds for m in r
            )

        if not _has_summarizable(old_rounds) and len(recent_rounds) > 1:
            old_rounds, recent_rounds = (
                [*old_rounds, *recent_rounds[:-1]],
                recent_rounds[-1:],
            )

        if not _has_summarizable(old_rounds):
            if recent_rounds and messages[-1].role == "user" and not is_tool_loop:
                return messages
            active = recent_rounds[-1] if is_tool_loop and recent_rounds else []
            tail_start = next(
                (
                    i
                    for i in range(len(active) - 1, -1, -1)
                    if active[i].role == "assistant" and active[i].tool_calls
                ),
                0,
            )
            prefix = active[:tail_start]
            keep = [
                m
                for m in prefix
                if m.role == "user"
                and not (
                    m._turn_continuation
                    and isinstance(m.content, list)
                    and any(getattr(p, "type", None) != "text" for p in m.content)
                )
            ]
            if keep and any(
                m.role not in {"user", "system"} and _is_durable_message(m)
                for m in prefix
            ):
                old_rounds, recent_rounds = (
                    [*old_rounds, prefix],
                    [[*keep, *active[tail_start:]]],
                )
            elif active and active[-1] is not trailing:
                # Keep images, steering and budget notices that arrived after the
                # only tool batch. The chat model has not seen them yet.
                end = len(active)
                while end and active[end - 1] is not trailing:
                    end -= 1
                old_rounds = [*old_rounds, active[:end]]
                recent_rounds = [active[end:]]
            else:
                old_rounds, recent_rounds = message_rounds, []
            if not _has_summarizable(old_rounds):
                return messages

        summary_contexts = _summary_context_messages(old_rounds)
        if not any(msg.role != "system" for msg in summary_contexts):
            return messages

        if summary_contexts[-1].role != "assistant":
            summary_contexts.append(
                Message(
                    role="assistant",
                    content="Acknowledged.",
                )
            )
        summary_contexts.append(
            Message(
                role="user",
                content=(
                    "Generate a summary of our previous conversation history.\n"
                    f"<extra_instruction>\n{self.instruction_text}\n\n"
                    f"{self.TASK_CONTINUATION_INSTRUCTION}</extra_instruction>\n"
                    "Respond ONLY with the summary content, without any additional text or formatting."
                ),
            )
        )
        sanitized_summary_contexts, sanitize_stats = sanitize_contexts_by_modalities(
            summary_contexts,
            self.provider.provider_config.get("modalities", None),
        )
        log_context_sanitize_stats(sanitize_stats)

        try:
            response = await self.provider.text_chat(
                contexts=sanitized_summary_contexts,
                request_max_retries=1,
            )
            summary_content = (response.completion_text or "").strip()
            if response.role == "err":
                raise RuntimeError(summary_content or "Summary model returned an error")
            if not summary_content:
                raise RuntimeError("Summary model returned an empty summary")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error_message = safe_error("", exc)
            logger.error("Failed to generate summary: %s", error_message)
            raise RuntimeError(f"Context compression failed: {error_message}") from exc

        # Build result: system messages + summary pair + recent rounds
        result = _extract_system_messages(messages)

        result.append(
            Message(
                role="user",
                content=f"Our previous history conversation summary: {summary_content}",
            )
        )
        result.append(
            Message(
                role="assistant",
                content="Acknowledged the summary of our previous conversation history.",
            )
        )

        # Flatten recent rounds back to message list
        for rnd in recent_rounds:
            for seg in rnd:
                if isinstance(seg, Message):
                    result.append(seg)

        return result
