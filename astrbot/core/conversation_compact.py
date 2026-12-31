"""Shared conversation compaction for manual and idle upkeep runs.

``/compact`` and the nightly idle-session job reuse the inlined request
compressor, so both paths produce the same summary shape and share one
concurrency gate. Compaction only writes back a history after the summary
succeeds; the pre-compression history is retained as a snapshot first.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, TypeGuard

from astrbot import logger
from astrbot.core.agent.context.compressor import LLMSummaryCompressor
from astrbot.core.agent.context.token_counter import EstimateTokenCounter
from astrbot.core.agent.message import (
    bind_checkpoint_messages,
    dump_messages_with_checkpoints,
)
from astrbot.core.conversation_mgr import load_sanitized_history
from astrbot.core.conversation_models import Conversation
from astrbot.core.utils.error_redaction import safe_error

if TYPE_CHECKING:
    from astrbot.core.agent.chat_model import ChatModel
    from astrbot.core.execution_context import CoreExecutionContext

COMPACTION_CONCURRENCY = 2
SNAPSHOT_RETENTION = 5
NIGHT_COMPACT_IDLE_SECONDS = 30 * 60
NIGHT_COMPACT_ACTIVE_WINDOW = timedelta(days=7)
_COMPACTION_SLOTS = asyncio.Semaphore(COMPACTION_CONCURRENCY)


@dataclass(frozen=True, slots=True)
class CompactionResult:
    """Outcome of one conversation compaction attempt."""

    status: Literal["compacted", "unchanged"]
    before_messages: int
    after_messages: int
    snapshot_id: int | None = None


class ConversationCompactionError(RuntimeError):
    """Raised when a conversation cannot be compacted.

    Attributes:
        reason: Stable reason code the command layer maps to localized text.
    """

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or reason)
        self.reason = reason


def _is_chat_model(value: object) -> TypeGuard[ChatModel]:
    """Return whether a provider exposes the complete chat capability."""
    return (
        isinstance(getattr(value, "provider_config", None), dict)
        and callable(getattr(value, "get_model", None))
        and callable(getattr(value, "meta", None))
        and callable(getattr(value, "text_chat", None))
        and callable(getattr(value, "text_chat_stream", None))
    )


def _local_runner_config(
    execution: CoreExecutionContext,
    umo: str,
) -> dict[str, Any]:
    """Return the local runner configuration for a session.

    Raises:
        ConversationCompactionError: When the session uses a third-party runner.
    """
    cfg = execution.astrbot_config_mgr.get_conf(umo)
    agent_runner = cfg.get("agent_runner") if isinstance(cfg, dict) else None
    if not isinstance(agent_runner, dict):
        return {}
    runner_type = agent_runner.get("runner_type", "local")
    if runner_type != "local":
        raise ConversationCompactionError("unsupported_runner")
    runner_config = agent_runner.get("config")
    return runner_config if isinstance(runner_config, dict) else {}


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _resolve_compression_provider(
    execution: CoreExecutionContext,
    umo: str,
    compression_config: dict[str, Any],
) -> ChatModel:
    """Return the model used to summarize one session's history."""
    provider_id = compression_config.get("provider_id")
    if isinstance(provider_id, str) and provider_id:
        provider = execution.get_provider_by_id(provider_id)
    else:
        try:
            provider = execution.get_using_provider(umo)
        except ValueError:
            provider = None
    if not _is_chat_model(provider):
        raise ConversationCompactionError("no_provider")
    return provider


def _resolve_max_context_tokens(
    execution: CoreExecutionContext,
    provider: ChatModel,
    compression_config: dict[str, Any],
) -> int:
    """Resolve the compression model's context window in tokens."""
    catalog = getattr(execution, "llm_metadata_catalog", None)
    model_info = catalog.get(provider.get_model()) if catalog is not None else None
    limit = model_info.get("limit") if isinstance(model_info, dict) else None
    for value in (
        provider.provider_config.get("max_context_tokens"),
        limit.get("context") if isinstance(limit, dict) else None,
        compression_config.get("fallback_max_tokens"),
    ):
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return 0


def _resolve_threshold_max_tokens(
    execution: CoreExecutionContext,
    umo: str,
    compression_config: dict[str, Any],
    compression_provider: ChatModel,
) -> int:
    """Resolve the active chat model's window for the nightly threshold.

    The threshold compares history size with the chat model that will consume
    the conversation, not with an optional smaller summary model.
    """
    try:
        chat_provider = execution.get_using_provider(umo)
    except ValueError:
        chat_provider = None
    for candidate in (chat_provider, compression_provider):
        if not _is_chat_model(candidate):
            continue
        tokens = _resolve_max_context_tokens(execution, candidate, compression_config)
        if tokens > 0:
            return tokens
    return 0


def _keep_recent_ratio(compression_config: dict[str, Any]) -> float:
    raw = compression_config.get("keep_recent_ratio", 0.15)
    try:
        ratio = float(raw)
    except TypeError, ValueError:
        ratio = 0.15
    if not math.isfinite(ratio):
        ratio = 0.15
    return min(0.3, max(0.0, ratio))


async def compact_conversation(
    execution: CoreExecutionContext,
    *,
    umo: str,
    conversation_id: str,
    source: str = "manual",
    minimum_ratio: float = 0.0,
) -> CompactionResult:
    """Summarize one conversation and persist the result.

    Args:
        execution: Core execution context owning the conversation runtime.
        umo: Unified message origin that owns the conversation.
        conversation_id: Conversation to compact.
        source: Snapshot origin label, ``manual`` or ``night``.
        minimum_ratio: Optional fraction of the context window that must be
            used before compaction runs; ``0`` always compacts.

    Returns:
        The compaction outcome.

    Raises:
        ConversationCompactionError: When the session, model, or summary is
            unavailable; the stored history is left unchanged.
    """
    runner_config = _local_runner_config(execution, umo)
    conversation = await execution.conversation_manager.get_conversation(
        umo,
        conversation_id,
    )
    if conversation is None or conversation.user_id != umo:
        raise ConversationCompactionError("no_conversation")

    history = load_sanitized_history(conversation.history)
    messages = bind_checkpoint_messages(history)
    if not messages:
        raise ConversationCompactionError("empty_history")

    compression_config = _mapping(runner_config.get("compression"))
    provider = _resolve_compression_provider(execution, umo, compression_config)
    token_counter = EstimateTokenCounter()
    threshold_tokens = (
        _resolve_threshold_max_tokens(execution, umo, compression_config, provider)
        if minimum_ratio > 0
        else 0
    )
    if minimum_ratio > 0:
        if threshold_tokens <= 0:
            # An unknown context window cannot prove the ratio threshold met;
            # automatic compression treats the same unknown state as disabled.
            return CompactionResult(
                status="unchanged",
                before_messages=len(messages),
                after_messages=len(messages),
            )
        used_tokens = token_counter.count_tokens(messages)
        if used_tokens < threshold_tokens * minimum_ratio:
            return CompactionResult(
                status="unchanged",
                before_messages=len(messages),
                after_messages=len(messages),
            )

    compressor = LLMSummaryCompressor(
        provider=provider,
        keep_recent_ratio=_keep_recent_ratio(compression_config),
        instruction_text=str(compression_config.get("instruction") or "") or None,
        token_counter=token_counter,
    )
    async with _COMPACTION_SLOTS:
        try:
            compacted = await compressor(messages)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error_message = safe_error("", exc)
            logger.warning(
                "Conversation compaction failed for %s: %s",
                conversation_id,
                error_message,
            )
            raise ConversationCompactionError("failed", error_message) from exc

    if compacted is messages:
        return CompactionResult(
            status="unchanged",
            before_messages=len(messages),
            after_messages=len(messages),
        )

    async with execution.conversation_manager.history_lock(conversation_id):
        latest = await execution.conversation_manager.get_conversation(
            umo,
            conversation_id,
        )
        if latest is None or load_sanitized_history(latest.history) != history:
            raise ConversationCompactionError("conflict")

        new_history = dump_messages_with_checkpoints(compacted)
        snapshot = await execution.database.save_conversation_compression_snapshot(
            conversation_id=conversation_id,
            user_id=umo,
            history=history,
            source=source,
            retain=SNAPSHOT_RETENTION,
        )
        await execution.conversation_manager.update_conversation(
            umo,
            conversation_id,
            new_history,
            # The cached occupancy counted the replaced history, so the
            # compacted history has to estimate its context again.
            token_usage=0,
        )
        committer = getattr(execution, "assistant_history_committer", None)
        remember = getattr(committer, "remember_history", None)
        if callable(remember):
            remember(conversation_id, new_history)
    return CompactionResult(
        status="compacted",
        before_messages=len(messages),
        after_messages=len(compacted),
        snapshot_id=snapshot.id,
    )


def _upkeep_config(execution: CoreExecutionContext, umo: str) -> dict[str, Any]:
    """Return the night compaction configuration for one session."""
    try:
        runner_config = _local_runner_config(execution, umo)
    except ConversationCompactionError:
        return {}
    return _mapping(_mapping(runner_config.get("upkeep")).get("night_compact"))


def _is_idle_candidate(
    conversation: Conversation,
    now: datetime,
) -> bool:
    """Return whether a conversation is recently active but currently idle."""
    updated_at = conversation.updated_at
    if isinstance(updated_at, datetime):
        updated_at = updated_at.timestamp()
    if not isinstance(updated_at, int | float) or isinstance(updated_at, bool):
        return False
    age = now.timestamp() - float(updated_at)
    if age < NIGHT_COMPACT_IDLE_SECONDS:
        return False
    return age <= NIGHT_COMPACT_ACTIVE_WINDOW.total_seconds()


async def _list_conversations(
    execution: CoreExecutionContext,
    page_size: int = 100,
) -> list[Conversation]:
    """Return every conversation with paged reads through the manager."""
    conversations: list[Conversation] = []
    page = 1
    while True:
        batch, total = await execution.conversation_manager.get_filtered_conversations(
            page=page,
            page_size=page_size,
            include_history=False,
        )
        conversations.extend(batch)
        if not batch or len(conversations) >= total:
            return conversations
        page += 1


async def run_night_compact(
    execution: CoreExecutionContext,
    *,
    now: datetime | None = None,
) -> int:
    """Compact idle conversations whose session configured this hour.

    Args:
        execution: Core execution context.
        now: Current local time; defaults to ``datetime.now()``.

    Returns:
        The number of conversations compacted.
    """
    current = now or datetime.now()
    local_now = current.astimezone()
    compacted_count = 0
    configs: dict[str, dict[str, Any]] = {}
    for conversation in await _list_conversations(execution):
        if not _is_idle_candidate(conversation, local_now):
            continue
        config = configs.get(conversation.user_id)
        if config is None:
            config = _upkeep_config(execution, conversation.user_id)
            configs[conversation.user_id] = config
        if not config.get("enable"):
            continue
        hour = config.get("hour", 3)
        if (
            isinstance(hour, bool)
            or not isinstance(hour, int)
            or hour != local_now.hour
        ):
            continue
        threshold_ratio = config.get("threshold_ratio", 0.8)
        if not isinstance(threshold_ratio, int | float) or isinstance(
            threshold_ratio,
            bool,
        ):
            threshold_ratio = 0.8
        try:
            result = await compact_conversation(
                execution,
                umo=conversation.user_id,
                conversation_id=conversation.cid,
                source="night",
                minimum_ratio=float(threshold_ratio),
            )
        except ConversationCompactionError as exc:
            logger.warning(
                "Night compaction skipped conversation %s: %s",
                conversation.cid,
                exc,
            )
            continue
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Night compaction failed for conversation %s",
                conversation.cid,
            )
            continue
        if result.status == "compacted":
            compacted_count += 1
    return compacted_count


def _next_hour_boundary(started_at: datetime) -> datetime:
    """Return the first wall-clock hour boundary after a scan started."""
    return started_at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


async def night_compact_loop(execution: CoreExecutionContext) -> None:
    """Run the idle conversation compaction scan on each wall-clock hour.

    Args:
        execution: Core execution context.
    """
    while True:
        started_at = datetime.now().astimezone()
        try:
            await run_night_compact(execution)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Night conversation compaction scan failed")
        delay = (
            _next_hour_boundary(started_at) - datetime.now().astimezone()
        ).total_seconds()
        await asyncio.sleep(max(0.0, delay))
