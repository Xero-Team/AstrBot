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
# Only this many leading characters of one item are checked.
MAX_MODERATION_TEXT_CHARS = 4000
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

    async def check_text(
        self,
        text: str,
        *,
        truncate: bool = False,
    ) -> ModerationVerdict:
        """Check one text item under the hard timeout.

        Args:
            text: One model-visible text item.
            truncate: Check only the leading characters of a long tool result.

        Returns:
            The moderation verdict, with ``failed`` set when a strategy failed.
        """
        if not self.enabled:
            return ModerationVerdict(blocked=False)
        candidate = text[:MAX_MODERATION_TEXT_CHARS] if truncate else text
        try:
            ok, info = await asyncio.wait_for(
                self._selector.check(candidate),
                timeout=self._timeout,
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
        if ok:
            return ModerationVerdict(blocked=False)
        return ModerationVerdict(blocked=True, reason=str(info))

    async def filter_texts(
        self,
        texts: Sequence[str],
        *,
        truncate: bool = False,
    ) -> tuple[list[str | None], int]:
        """Check each text item independently, dropping blocked ones.

        Args:
            texts: Model-visible texts in display order.
            truncate: Check only the leading characters of each item.

        Returns:
            One slot per input (None for a removed item) and the removed count.
        """
        filtered: list[str | None] = []
        removed = 0
        for text in texts:
            verdict = await self.check_text(text, truncate=truncate)
            if verdict.blocked:
                removed += 1
                filtered.append(None)
                logger.info("Content safety removed item: %s", verdict.reason)
                continue
            filtered.append(text)
        return filtered, removed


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
