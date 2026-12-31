"""Sliding-window rate limits from permission rules.

A rule (permission group) may cap how many requests an account sends to the
agent, e.g. 10 per minute and 100 per day; every window must hold. Each request
a user addresses to the bot counts once, while scheduled task runs, background
task wake-ups and other synthetic cron events do not. Accounts are
``<platform id>:<sender id>``, so one person shares a single count across every
group and private chat on that platform. A sender whose matched rule has no
rate limits is not counted at all.

Uses are kept in SQLite (``permission_usage``), so a restart does not reset a
daily quota. A refused request is not counted, and the account is told once per
refusal period rather than on every message.
"""

from __future__ import annotations

import time
import weakref
from typing import TYPE_CHECKING, Any

from sqlalchemy import text

from astrbot import logger
from astrbot.core.auth.rules import (
    MAX_WINDOW_S,
    PermissionPolicy,
    policy_for_event,
)
from astrbot.core.utils.error_redaction import safe_error

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_REPLY = "请求太频繁了，请 {wait} 后再试（限制：{limit}）。"
# Reply when a matched quota cannot be checked; the request is refused instead
# of bypassing the configured limit.
UNAVAILABLE_REPLY = "请求频率限制暂时无法校验，请稍后再试。"
# How often uses older than the longest allowed window are deleted.
PRUNE_INTERVAL_S = 600.0
# Accounts remembered as already told about a refusal before a cleanup.
MAX_NOTIFIED = 4096


def format_duration(seconds: float) -> str:
    """Return a compact Chinese duration for user-facing notices."""
    seconds = max(1, int(seconds + 0.999))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} 天")
    if hours:
        parts.append(f"{hours} 小时")
    if minutes and not days:
        parts.append(f"{minutes} 分钟")
    if secs and not (days or hours):
        parts.append(f"{secs} 秒")
    return " ".join(parts)


def format_limit(window: int, count: int) -> str:
    """Return a user-facing description of one rate-limit window."""
    return f"每 {format_duration(window)} {count} 次"


class RateLimiter:
    """Counts accounts' uses in the database and refuses those over a limit."""

    def __init__(self, db: Any) -> None:
        self.db = db
        # (account, limit) -> time until which that refusal was announced.
        self._notified: dict[tuple[str, tuple[int, int]], float] = {}
        self._last_prune = 0.0

    async def acquire(
        self,
        account: str,
        limits: tuple[tuple[int, int], ...],
        *,
        now: float | None = None,
    ) -> tuple[int | None, tuple[float, tuple[int, int]] | None]:
        """Record one use, or refuse it.

        Check and record happen inside one SQLite write transaction, so
        concurrent messages cannot both take the last free slot.

        Args:
            account: Whose use this is.
            limits: (window seconds, max uses) pairs; all must hold.
            now: Current time (epoch seconds); for tests.

        Returns:
            (use id, None) when the use was recorded, else (None, refusal):
            the seconds until it would be allowed and the limit that is the
            last to clear.
        """
        if not limits:
            return None, None
        now = time.time() if now is None else now
        async with self.db.write_transaction() as session:
            counts = await self._counts(session, account, limits, now)
            waits: list[tuple[float, tuple[int, int]]] = []
            for (window, count), used in zip(limits, counts, strict=True):
                if used < count:
                    continue
                # The window frees a slot once enough of its oldest uses have
                # aged out.
                row = await session.execute(
                    text(
                        "SELECT used_at FROM permission_usage "
                        "WHERE account = :account AND used_at > :since "
                        "ORDER BY used_at ASC LIMIT 1 OFFSET :offset"
                    ),
                    {
                        "account": account,
                        "since": now - window,
                        "offset": used - count,
                    },
                )
                oldest = row.scalar()
                wait = (oldest + window - now) if oldest is not None else 1.0
                waits.append((max(wait, 1.0), (window, count)))
            if waits:
                return None, max(waits)
            await session.execute(
                text(
                    "INSERT INTO permission_usage (account, used_at) "
                    "VALUES (:account, :now)"
                ),
                {"account": account, "now": now},
            )
            row = await session.execute(text("SELECT last_insert_rowid()"))
            use_id = int(row.scalar_one())
            # Keep whatever any rule may count, in every config file.
            if now - self._last_prune >= PRUNE_INTERVAL_S:
                self._last_prune = now
                await session.execute(
                    text("DELETE FROM permission_usage WHERE used_at <= :before"),
                    {"before": now - MAX_WINDOW_S},
                )
        return use_id, None

    async def refund(self, use_id: int) -> None:
        """Give back a use whose request never reached the agent."""
        async with self.db.write_transaction() as session:
            await session.execute(
                text("DELETE FROM permission_usage WHERE id = :id"), {"id": use_id}
            )

    async def _counts(
        self,
        session: AsyncSession,
        account: str,
        limits: tuple[tuple[int, int], ...],
        now: float,
    ) -> list[int]:
        # Only bind parameter names are interpolated here; the window count
        # comes from parsed limits, never from user text.
        cases = ", ".join(
            f"COALESCE(SUM(CASE WHEN used_at > :since{i} THEN 1 ELSE 0 END), 0)"
            for i in range(len(limits))
        )
        params: dict[str, Any] = {
            f"since{i}": now - window for i, (window, _) in enumerate(limits)
        }
        params["account"] = account
        params["oldest"] = now - max(window for window, _ in limits)
        query = (
            f"SELECT {cases} FROM permission_usage "  # noqa: S608 - bind names only
            "WHERE account = :account AND used_at > :oldest"
        )
        row = await session.execute(text(query), params)
        return [int(value or 0) for value in row.one()]

    def should_notify(
        self,
        account: str,
        limit: tuple[int, int],
        wait: float,
        now: float | None = None,
    ) -> bool:
        """Whether to tell the account about this refusal.

        Each limit notifies at most once per refusal period, so a longer limit
        met in another chat is still told when its own period expires.
        """
        now = time.time() if now is None else now
        key = (account, limit)
        if self._notified.get(key, 0.0) > now:
            return False
        if len(self._notified) >= MAX_NOTIFIED:
            self._notified = {
                entry: expires
                for entry, expires in self._notified.items()
                if expires > now
            }
        self._notified[key] = now + wait
        return True


_limiters: weakref.WeakKeyDictionary[Any, RateLimiter] = weakref.WeakKeyDictionary()


def get_limiter(db: Any) -> RateLimiter:
    """Return the shared limiter for one database instance."""
    limiter = _limiters.get(db)
    if limiter is None:
        limiter = RateLimiter(db)
        _limiters[db] = limiter
    return limiter


def account_of(event: Any) -> str:
    """Return the cross-session rate-limit account key of an event."""
    sender_method = getattr(event, "get_sender_id", None)
    sender = str(sender_method() or "") if callable(sender_method) else ""
    if not sender:
        return ""
    platform_method = getattr(event, "get_platform_id", None)
    platform = str(platform_method() or "") if callable(platform_method) else ""
    if not platform:
        platform_meta = getattr(event, "platform_meta", None)
        platform = str(getattr(platform_meta, "id", "") or "")
    return f"{platform}:{sender}"


def is_counted(event: Any) -> bool:
    """Whether a user asked for this request.

    Scheduled and background-task wake-ups are synthetic and do not count.
    """
    from astrbot.core.cron.events import CronMessageEvent

    return not isinstance(event, CronMessageEvent)


async def check_rate_limit(
    event: Any, config: object, limiter: RateLimiter | None = None
) -> tuple[bool, str]:
    """Count this request against the sender's rule, or refuse it.

    Args:
        event: The inbound message event.
        config: The matched config profile, or its mapping-like value.
        limiter: Shared limiter for the runtime database.

    Returns:
        (allowed, reply). When allowed is False, reply is the notice to send
        or an empty string when the account was already told during this
        refusal period. A matched limit whose counter is unavailable fails
        closed: the request is refused with the generic unavailable notice.
    """
    if not is_counted(event):
        return True, ""
    policy: PermissionPolicy = policy_for_event(event, config)
    account = account_of(event)
    if not policy.rate_limits or not account:
        return True, ""
    if limiter is None:
        logger.warning(
            "Permission rate limit limiter unavailable for %s; refusing request.",
            account,
        )
        return False, UNAVAILABLE_REPLY
    try:
        _use_id, refused = await limiter.acquire(account, policy.rate_limits)
    except Exception as exc:  # noqa: BLE001 - fail closed on counter failure
        logger.warning(
            "Permission rate limit check failed for %s: %s",
            account,
            safe_error("", exc),
        )
        return False, UNAVAILABLE_REPLY
    if refused is None:
        return True, ""
    wait, (window, count) = refused
    logger.info(
        "Rate limited %s (rule %s): %d per %ds, retry in %.0fs",
        account,
        policy.rule_id or "-",
        count,
        window,
        wait,
    )
    if not limiter.should_notify(account, (window, count), wait):
        return False, ""
    template = policy.rate_limit_reply or DEFAULT_REPLY
    try:
        return False, template.format(
            wait=format_duration(wait), limit=format_limit(window, count)
        )
    except Exception:  # noqa: BLE001 - a malformed template is sent as is
        return False, template


__all__ = [
    "DEFAULT_REPLY",
    "MAX_NOTIFIED",
    "PRUNE_INTERVAL_S",
    "RateLimiter",
    "UNAVAILABLE_REPLY",
    "account_of",
    "check_rate_limit",
    "format_duration",
    "format_limit",
    "get_limiter",
    "is_counted",
]
