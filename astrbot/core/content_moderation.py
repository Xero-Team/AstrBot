"""Shared content-safety moderation for model-visible content.

The inbound pipeline stage blocks an unsafe inbound message or model response as
a whole. Content that later enters the model context (persisted group history
and tool results) is moderated per item instead, so only the unsafe item is
dropped and the model is told how many items were removed. Every check runs
under a hard timeout and applies an explicit fail-closed policy when a strategy
fails, times out, or is unavailable.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from astrbot import logger

# Hard timeout for one moderation check so a slow strategy cannot stall the
# tool loop or group-history lookup.
MODERATION_TIMEOUT_SECONDS = 3.0
# Longest text sent to a moderation strategy per request. Longer items are
# checked in bounded, overlapping chunks so no suffix goes unchecked.
MAX_MODERATION_TEXT_CHARS = 4000
MODERATION_CHUNK_OVERLAP_CHARS = 256
# Explicit failure policy: a failed, timed-out, or unavailable check treats the
# content as unsafe instead of letting unmoderated content reach the model.
FAIL_CLOSED_ON_ERROR = True
MAX_CACHED_MODERATORS = 8

TOOL_RESULT_REMOVED_NOTICE = (
    "[content safety] Removed {count} unsafe content part(s) from this tool result."
)
GROUP_HISTORY_REMOVED_NOTICE = (
    "content_safety=Removed {count} unsafe group history message(s)."
)


@dataclass(frozen=True)
class ModerationVerdict:
    """Outcome of one content-safety check."""

    blocked: bool
    reason: str = ""
    failed: bool = False


class ContentModerator:
    """Per-configuration moderation facade with explicit timeout handling."""

    def __init__(
        self,
        selector: Any,
        *,
        timeout: float = MODERATION_TIMEOUT_SECONDS,
    ) -> None:
        """Store the strategy selector and the per-check timeout.

        Args:
            selector: A ``StrategySelector`` assembled from the live config.
            timeout: Hard timeout in seconds for one moderation check.
        """
        self._selector = selector
        self._timeout = timeout

    @property
    def enabled(self) -> bool:
        """Return whether any strategy or the unavailable gate needs checking."""
        strategies = getattr(self._selector, "enabled_strategies", None)
        # A selector double without the attribute is assumed enabled.
        if strategies is None:
            return True
        return bool(strategies or getattr(self._selector, "unavailable", False))

    async def check_text(self, text: str) -> ModerationVerdict:
        """Check one text item under the hard timeout.

        Long items are split into bounded, overlapping chunks and every chunk
        must pass before the item is kept, so an unsafe suffix cannot slip
        past a safe prefix. The timeout covers the whole item.

        Args:
            text: One model-visible text item.

        Returns:
            The moderation verdict, with ``failed`` set when a strategy failed.
        """
        if not self.enabled:
            return ModerationVerdict(blocked=False)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        for chunk in _moderation_chunks(text):
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning(
                    "Content safety check timed out; applying fail-closed policy."
                )
                return ModerationVerdict(
                    blocked=FAIL_CLOSED_ON_ERROR,
                    reason="content safety check timed out",
                    failed=True,
                )
            try:
                ok, info = await asyncio.wait_for(
                    self._selector.check(chunk),
                    timeout=remaining,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Content safety check failed; applying fail-closed policy.",
                    exc_info=True,
                )
                return ModerationVerdict(
                    blocked=FAIL_CLOSED_ON_ERROR,
                    reason="content safety check failed",
                    failed=True,
                )
            if not ok:
                return ModerationVerdict(blocked=True, reason=str(info))
        return ModerationVerdict(blocked=False)

    async def filter_texts(self, texts: Sequence[str]) -> tuple[list[str | None], int]:
        """Check each text item independently, dropping blocked ones.

        Args:
            texts: Model-visible texts in display order.

        Returns:
            One slot per input (None for a removed item) and the removed count.
        """
        filtered: list[str | None] = []
        removed = 0
        for text in texts:
            verdict = await self.check_text(text)
            if verdict.blocked:
                removed += 1
                filtered.append(None)
                logger.info("Content safety removed item: %s", verdict.reason)
                continue
            filtered.append(text)
        return filtered, removed


def _moderation_chunks(text: str) -> tuple[str, ...]:
    """Split a long text into overlapping bounded moderation chunks."""
    if len(text) <= MAX_MODERATION_TEXT_CHARS:
        return (text,)
    step = MAX_MODERATION_TEXT_CHARS - MODERATION_CHUNK_OVERLAP_CHARS
    chunks: list[str] = []
    start = 0
    while True:
        end = start + MAX_MODERATION_TEXT_CHARS
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start += step
    return tuple(chunks)


_moderator_cache: dict[tuple[Any, ...], ContentModerator] = {}


def _content_safety_key(config: dict[str, Any]) -> tuple[Any, ...] | None:
    internal = config.get("internal_keywords")
    baidu = config.get("baidu_aip")
    if not isinstance(internal, dict) or not isinstance(baidu, dict):
        return None
    keywords = internal.get("extra_keywords")
    keywords_key = (
        tuple(str(item) for item in keywords) if isinstance(keywords, list) else ()
    )
    return (
        bool(internal.get("enable")),
        keywords_key,
        bool(baidu.get("enable")),
        str(baidu.get("app_id", "")),
        str(baidu.get("api_key", "")),
        str(baidu.get("secret_key", "")),
    )


def get_content_moderator(config: dict[str, Any] | None) -> ContentModerator | None:
    """Return the moderator for one configuration snapshot.

    Args:
        config: The full runtime configuration, or a session profile.

    Returns:
        A cached moderator, or None when the snapshot has no content_safety
        section.
    """
    if not isinstance(config, dict):
        return None
    content_safety = config.get("content_safety")
    if not isinstance(content_safety, dict):
        return None
    key = _content_safety_key(content_safety)
    if key is None:
        return None
    cached = _moderator_cache.get(key)
    if cached is not None:
        return cached

    from astrbot.core.pipeline.content_safety_check.strategies.strategy import (
        StrategySelector,
    )

    moderator = ContentModerator(StrategySelector(content_safety))
    if len(_moderator_cache) >= MAX_CACHED_MODERATORS:
        _moderator_cache.pop(next(iter(_moderator_cache)))
    _moderator_cache[key] = moderator
    return moderator
