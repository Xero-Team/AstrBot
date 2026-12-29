import asyncio
import threading
import weakref
from collections import defaultdict
from collections.abc import Callable
from contextlib import asynccontextmanager


class _PerLoopSessionLockManager:
    """Per-event-loop session lock manager; keeps original simple semantics."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._lock_count: dict[str, int] = defaultdict(int)
        self._waiters: dict[str, set[Callable[[], bool]]] = defaultdict(set)
        self._access_lock = asyncio.Lock()

    @asynccontextmanager
    async def acquire_lock(
        self,
        session_id: str,
        timeout_seconds: float | None,
        *,
        max_pending: int | None = None,
        should_abort: Callable[[], bool] | None = None,
    ):
        waiter = should_abort if max_pending is not None else None
        async with self._access_lock:
            if max_pending is not None:
                abandoned = sum(
                    1 for pending in self._waiters.get(session_id, ()) if pending()
                )
                # The active holder counts toward _lock_count, so total live
                # acquisitions above max_pending + 1 mean the waiting-turn
                # limit is full. Abandoned waiters release their slot before
                # the lock is released so a stopped turn cannot drop live ones.
                if self._lock_count.get(session_id, 0) - abandoned > max_pending:
                    raise asyncio.QueueFull
            lock = self._locks[session_id]
            if waiter is not None:
                self._waiters[session_id].add(waiter)
            self._lock_count[session_id] += 1

        try:
            try:
                await asyncio.wait_for(lock.acquire(), timeout_seconds)
            except TimeoutError as exc:
                raise TimeoutError("Session is busy. Please retry.") from exc
            if waiter is not None:
                self._waiters.get(session_id, set()).discard(waiter)
            try:
                yield
            finally:
                lock.release()
        finally:
            if waiter is not None:
                self._waiters.get(session_id, set()).discard(waiter)
            async with self._access_lock:
                self._lock_count[session_id] -= 1
                if self._lock_count[session_id] == 0:
                    self._locks.pop(session_id, None)
                    self._lock_count.pop(session_id, None)
                    self._waiters.pop(session_id, None)


class SessionLockManager:
    """Thread-safe session lock manager with per-event-loop isolation."""

    def __init__(self, *, acquisition_timeout: float | None = None) -> None:
        self._acquisition_timeout = acquisition_timeout
        self._state_guard = threading.Lock()
        self._loop_managers: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, _PerLoopSessionLockManager
        ] = weakref.WeakKeyDictionary()

    def _get_loop_manager(self) -> _PerLoopSessionLockManager:
        """Get the lock manager for the current event loop."""
        loop = asyncio.get_running_loop()
        with self._state_guard:
            return self._loop_managers.setdefault(loop, _PerLoopSessionLockManager())

    @asynccontextmanager
    async def acquire_lock(
        self,
        session_id: str,
        *,
        max_pending: int | None = None,
        should_abort: Callable[[], bool] | None = None,
    ):
        """Acquire a per-session lock, optionally bounding waiting turns.

        Args:
            session_id: Session lock identity.
            max_pending: Maximum number of waiting acquisitions allowed behind
                an active holder. ``None`` leaves waiters unbounded.
            should_abort: Optional predicate reporting whether a waiting
                acquisition was abandoned, for example because its event was
                stopped. Abandoned waiters do not consume the ``max_pending``
                limit; ignored when ``max_pending`` is ``None``.

        Raises:
            asyncio.QueueFull: If admission would exceed ``max_pending``.
        """
        manager = self._get_loop_manager()
        async with manager.acquire_lock(
            session_id,
            self._acquisition_timeout,
            max_pending=max_pending,
            should_abort=should_abort,
        ):
            yield
