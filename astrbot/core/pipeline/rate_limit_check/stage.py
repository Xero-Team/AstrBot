import asyncio
from collections import Counter, defaultdict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from time import monotonic
from weakref import WeakValueDictionary

from astrbot import logger
from astrbot.core.auth.permission_rate_limit import (
    RateLimiter,
    check_rate_limit,
    get_limiter,
)
from astrbot.core.config.astrbot_config import RateLimitStrategy
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.utils.error_redaction import safe_error

from ..context import PipelineContext
from ..stage import Stage
from ..turn_router import is_passthrough_notice_event


class RateLimitStage(Stage):
    """检查是否需要限制消息发送的限流器。

    使用 Fixed Window 算法。
    如果触发限流，将 stall 流水线，直到下一个时间窗口来临时自动唤醒。

    权限规则（`permission_rules`）中的按账号滑动窗口限额在执行会话固定窗口
    之前判断；被规则拒绝的请求不会计入。
    """

    def __init__(self) -> None:
        # 存储每个会话的请求时间队列
        self.event_timestamps: defaultdict[str, deque[float]] = defaultdict(deque)
        # 为每个会话设置一个锁，避免并发冲突
        self.locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._in_flight: Counter[str] = Counter()
        self._next_cleanup: float | None = None
        # 限流参数
        self.rate_limit_count: int = 0
        self.rate_limit_time: timedelta = timedelta(0)
        self.max_sessions: int = 10000
        self.ctx: PipelineContext | None = None
        self._rule_limiter: RateLimiter | None = None

    async def initialize(self, ctx: PipelineContext) -> None:
        """初始化限流器，根据配置设置限流参数。"""
        self.ctx = ctx
        self.rate_limit_count = ctx.astrbot_config["platform_settings"]["rate_limit"][
            "count"
        ]
        self.rate_limit_time = timedelta(
            seconds=ctx.astrbot_config["platform_settings"]["rate_limit"]["time"],
        )
        strategy = ctx.astrbot_config["platform_settings"]["rate_limit"]["strategy"]
        if strategy not in {
            RateLimitStrategy.STALL.value,
            RateLimitStrategy.DISCARD.value,
        }:
            logger.warning(
                "无效的限流策略 %r，回退到 stall",
                strategy,
            )
            strategy = RateLimitStrategy.STALL.value
        self.rl_strategy = strategy
        self.max_sessions = max(
            int(
                ctx.astrbot_config["platform_settings"]["rate_limit"].get(
                    "max_sessions",
                    10000,
                )
            ),
            1,
        )

    @asynccontextmanager
    async def _session_window(self, umo: str) -> AsyncIterator[deque[float]]:
        """Retire idle windows and keep one lock per session through handoffs."""
        now = monotonic()
        if self._next_cleanup is None or now >= self._next_cleanup:
            window = self.rate_limit_time.total_seconds()
            self._next_cleanup = now + window
            cutoff = now - window
            expired = [
                key
                for key, timestamps in self.event_timestamps.items()
                if key not in self._in_flight
                and (not timestamps or timestamps[-1] < cutoff)
            ]
            for key in expired:
                del self.event_timestamps[key]
                self.locks.pop(key, None)

        # A released lock can still have a waiter that has not resumed yet.
        self._in_flight[umo] += 1
        try:
            async with self._lock_for(umo):
                yield self.event_timestamps[umo]
        finally:
            self._in_flight[umo] -= 1
            if not self._in_flight[umo]:
                del self._in_flight[umo]

    async def process(
        self,
        event: AstrMessageEvent,
    ) -> None:
        """检查并处理限流逻辑。如果触发限流，流水线会 stall 并在窗口期后自动恢复。

        Args:
            event (AstrMessageEvent): 当前消息事件。
            ctx (PipelineContext): 流水线上下文。

        Returns:
            MessageEventResult: 继续或停止事件处理的结果。

        """
        if is_passthrough_notice_event(event):
            return
        umo = event.unified_msg_origin
        if await self._check_permission_rule_limit(event, umo):
            return
        if self.rate_limit_count <= 0:
            return

        async with self._session_window(umo) as timestamps:
            # 检查并处理限流，可能需要多次检查直到满足条件
            while True:
                now = monotonic()
                self._remove_expired_timestamps(timestamps, now)
                self._prune_idle_sessions(now, active_session_id=umo)

                if self.rate_limit_count <= 0:
                    break
                if len(timestamps) < self.rate_limit_count:
                    timestamps.append(now)
                    break
                next_window_time = timestamps[0] + self.rate_limit_time.total_seconds()
                stall_duration = next_window_time - now + 0.3

                match self.rl_strategy:
                    case RateLimitStrategy.STALL.value:
                        logger.info(
                            f"会话 {umo} 被限流。根据限流策略，此会话处理将被暂停 {stall_duration:.2f} 秒。",
                        )
                        await asyncio.sleep(stall_duration)
                    case RateLimitStrategy.DISCARD.value:
                        logger.info(
                            f"会话 {umo} 被限流。根据限流策略，此请求已被丢弃，直到限额于 {stall_duration:.2f} 秒后重置。",
                        )
                        return event.stop_event()
                    case _:
                        logger.warning(
                            "无效的限流策略 %r，跳过本次限流等待",
                            self.rl_strategy,
                        )
                        break

    async def _check_permission_rule_limit(
        self, event: AstrMessageEvent, umo: str
    ) -> bool:
        """Apply sender-scoped rule rate limits; return True when refused.

        A matched limit must never be bypassed when the runtime database or
        configuration lookup is unavailable: the limiter is omitted so
        ``check_rate_limit`` can fail closed.
        """
        ctx = getattr(self, "ctx", None)
        config: object = getattr(ctx, "astrbot_config", None)
        db = None
        if ctx is not None:
            execution_context = getattr(ctx, "execution_context", None)
            db = getattr(execution_context, "database", None)
            get_config = getattr(execution_context, "get_config", None)
            if callable(get_config):
                try:
                    routed = get_config(umo=umo)
                except Exception as exc:  # noqa: BLE001 - snapshot policy still applies
                    logger.warning(
                        "Permission rule config lookup failed: %s", safe_error("", exc)
                    )
                else:
                    if isinstance(routed, dict):
                        config = routed
        limiter = None
        if db is not None:
            limiter = self._rule_limiter
            if limiter is None or limiter.db is not db:
                limiter = self._rule_limiter = get_limiter(db)
        allowed, reply = await check_rate_limit(event, config, limiter)
        if allowed:
            return False
        if reply:
            result = MessageEventResult().message(reply)
            event.set_result(result)
            event.stop_event()
            await event.send(result)
            event.clear_result()
        else:
            event.stop_event()
        return True

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        lock = self.locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self.locks[session_id] = lock
        return lock

    def _session_is_locked(self, session_id: str) -> bool:
        """Return whether another task currently owns this session's lock."""
        lock = self.locks.get(session_id)
        return lock is not None and lock.locked()

    def _prune_idle_sessions(
        self,
        now: float,
        *,
        active_session_id: str | None = None,
    ) -> None:
        def _busy(session_id: str) -> bool:
            return session_id in self._in_flight or self._session_is_locked(session_id)

        if len(self.event_timestamps) <= self.max_sessions:
            empty_sessions = [
                session_id
                for session_id, timestamps in self.event_timestamps.items()
                if not timestamps
                and session_id != active_session_id
                and not _busy(session_id)
            ]
            for session_id in empty_sessions:
                self.event_timestamps.pop(session_id, None)
            return

        idle_sessions = [
            session_id
            for session_id, timestamps in self.event_timestamps.items()
            if not timestamps
            and session_id != active_session_id
            and not _busy(session_id)
        ]
        for session_id in idle_sessions:
            self.event_timestamps.pop(session_id, None)
            if len(self.event_timestamps) <= self.max_sessions:
                return

        sessions_by_last_seen = sorted(
            (
                (timestamps[-1], session_id)
                for session_id, timestamps in self.event_timestamps.items()
                if timestamps
            ),
        )
        window = self.rate_limit_time.total_seconds()
        while len(self.event_timestamps) > self.max_sessions and sessions_by_last_seen:
            _, session_id = sessions_by_last_seen.pop(0)
            if _busy(session_id):
                continue
            timestamps = self.event_timestamps.get(session_id)
            if timestamps and now - timestamps[-1] > window:
                self.event_timestamps.pop(session_id, None)

    def _remove_expired_timestamps(
        self,
        timestamps: deque[float],
        now: float,
    ) -> None:
        """Drop requests older than one window in monotonic seconds."""
        expiry_threshold = now - self.rate_limit_time.total_seconds()
        while timestamps and timestamps[0] < expiry_threshold:
            timestamps.popleft()
