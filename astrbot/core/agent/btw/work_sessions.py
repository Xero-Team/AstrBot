"""In-memory runtime ownership for BTW work sessions."""

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from astrbot.core.agent.loop_policy import MAX_BTW_INTEGER

from .types import WorkDelegation, WorkSession, WorkSessionStatus


class WorkSessionManager:
    """Own active and recent work-loop session state for one pipeline.

    ``get_for_origin`` returns the *latest* session per origin: a new task
    replaces the previous session's status-query target, while older
    sessions stay addressable by id until they expire.  Work-loop
    concurrency is bounded by the work loop's semaphore, not here.
    """

    def __init__(self, *, max_age_seconds: int = 3600) -> None:
        self._by_origin: dict[str, WorkSession] = {}
        self._by_id: dict[str, WorkSession] = {}
        self._lock = asyncio.Lock()
        self.set_max_age_seconds(max_age_seconds)

    def set_max_age_seconds(self, value: int) -> None:
        """Set the retention period for terminal sessions.

        Args:
            value: Number of seconds to keep a completed, failed, or cancelled
                session before a later manager operation removes it.
        """
        self._max_age_seconds = (
            min(MAX_BTW_INTEGER, max(1, value)) if type(value) is int else 3600
        )
        self._retention = timedelta(seconds=self._max_age_seconds)
        self._next_expiry: datetime | None = None

    async def create(self, origin: str, request: str) -> WorkSession:
        """Create and register a work session.

        Args:
            origin: The unified message origin that owns the work.
            request: The user request being processed.

        Returns:
            The newly created work session.
        """
        session = WorkSession(origin=origin, request=request)
        async with self._lock:
            self._cleanup_expired_locked()
            self._by_origin[origin] = session
            self._by_id[session.id] = session
        return session

    async def get_for_origin(self, origin: str) -> WorkSession | None:
        """Return the most recent work session for an origin."""
        async with self._lock:
            self._cleanup_expired_locked(self._by_origin.get(origin))
            return self._by_origin.get(origin)

    async def get_by_id(self, session_id: str) -> WorkSession | None:
        """Return a recent work session by its identifier.

        Args:
            session_id: The generated work-session identifier.

        Returns:
            The matching session, or ``None`` after it has expired.
        """
        async with self._lock:
            self._cleanup_expired_locked(self._by_id.get(session_id))
            return self._by_id.get(session_id)

    async def update_status(
        self,
        session_id: str,
        status: WorkSessionStatus,
        *,
        error: str | None = None,
    ) -> WorkSession | None:
        """Transition one known work session.

        Args:
            session_id: The work-session identifier.
            status: The new lifecycle status.
            error: A safe failure message, when applicable.

        Returns:
            The updated session, or ``None`` when it has expired.
        """
        async with self._lock:
            self._cleanup_expired_locked()
            session = self._by_id.get(session_id)
            if session is not None:
                session.update_status(status, error=error)
            return session

    async def update_status_if(
        self,
        session_id: str,
        expected: WorkSessionStatus,
        status: WorkSessionStatus,
        *,
        error: str | None = None,
    ) -> bool:
        """Transition one session only while it still holds the expected status.

        More than one owner can report the same run's outcome -- the executor,
        the scheduler that ends its event, and the delivery that follows it --
        so a report that must not overwrite a stronger one names the state it
        replaces.

        Args:
            session_id: The work-session identifier.
            expected: The status the session must still hold.
            status: The new lifecycle status.
            error: A safe failure message, when applicable.

        Returns:
            Whether this call performed the transition.
        """
        async with self._lock:
            self._cleanup_expired_locked()
            session = self._by_id.get(session_id)
            if session is None or session.status is not expected:
                return False
            session.update_status(status, error=error)
            return True

    async def record_artifacts(self, session_id: str, paths: Sequence[str]) -> bool:
        """Add the paths a delegated run produced to one work session.

        The work loop reports its result before it records the session's final
        status, so the artifacts a delegated coding agent produced have to be
        attached while the run is still going.

        Args:
            session_id: The work-session identifier.
            paths: Root-relative artifact paths, in report order.

        Returns:
            Whether the session was still known and the paths were recorded.
        """
        async with self._lock:
            self._cleanup_expired_locked()
            session = self._by_id.get(session_id)
            if session is None:
                return False
            known = set(session.artifacts)
            for path in paths:
                if isinstance(path, str) and path and path not in known:
                    known.add(path)
                    session.artifacts.append(path)
            session.updated_at = datetime.now(UTC)
            return True

    async def list_sessions(self) -> list[WorkSession]:
        """Return retained sessions, newest first, after expiry cleanup."""
        async with self._lock:
            self._cleanup_expired_locked()
            return sorted(
                self._by_id.values(),
                key=lambda session: session.created_at,
                reverse=True,
            )

    async def start_delegation(
        self, session_id: str, delegation: WorkDelegation
    ) -> bool:
        """Attach a newly started coding-agent run to one work session."""
        async with self._lock:
            self._cleanup_expired_locked()
            session = self._by_id.get(session_id)
            if session is None:
                return False
            session.delegations.append(delegation)
            session.updated_at = datetime.now(UTC)
            return True

    async def record_delegation_event(
        self,
        session_id: str,
        run_id: str,
        *,
        event_type: str,
        summary: str,
        tool: str = "",
        call_id: str = "",
        status: str = "",
        usage: dict[str, int | float] | None = None,
    ) -> bool:
        """Fold one normalized coding-agent event into a work session."""
        async with self._lock:
            self._cleanup_expired_locked()
            session = self._by_id.get(session_id)
            delegation = self._delegation_locked(session, run_id)
            if delegation is None or session is None:
                return False
            delegation.record_event(
                event_type=event_type,
                summary=summary,
                tool=tool,
                call_id=call_id,
                status=status,
                usage=usage,
            )
            session.updated_at = delegation.updated_at
            return True

    async def finish_delegation(
        self,
        session_id: str,
        run_id: str,
        *,
        status: str,
        exit_code: int | None,
        artifacts: Sequence[str],
        detail: str = "",
        latest_action: str = "",
        usage: dict[str, int | float] | None = None,
    ) -> bool:
        """Mark one coding-agent run terminal inside its work session."""
        async with self._lock:
            self._cleanup_expired_locked()
            session = self._by_id.get(session_id)
            delegation = self._delegation_locked(session, run_id)
            if delegation is None or session is None:
                return False
            delegation.finish(
                status=status,
                exit_code=exit_code,
                artifacts=list(artifacts),
                detail=detail,
                latest_action=latest_action,
                usage=usage,
            )
            session.updated_at = delegation.updated_at
            return True

    @staticmethod
    def _delegation_locked(
        session: WorkSession | None, run_id: str
    ) -> WorkDelegation | None:
        if session is None:
            return None
        for delegation in reversed(session.delegations):
            if delegation.run_id == run_id:
                return delegation
        return None

    async def cancel_if_pending(self, session_id: str) -> bool:
        """Cancel one session that has not started running yet.

        A work submission can be reclaimed from more than one place -- the
        generator that owns it and the scheduler that ends its event -- so the
        transition itself decides which caller performs it.

        Args:
            session_id: The work-session identifier.

        Returns:
            Whether this call cancelled the session.  A session that is missing,
            already running, or already terminal reports ``False``.
        """
        return await self.update_status_if(
            session_id,
            WorkSessionStatus.PENDING,
            WorkSessionStatus.CANCELLED,
        )

    def _cleanup_expired_locked(self, lookup: WorkSession | None = None) -> None:
        """Sweep only when a terminal session can expire, or a lookup is stale."""
        now = datetime.now(UTC)
        if (
            self._next_expiry is not None
            and now < self._next_expiry
            and (
                lookup is None
                or lookup.status
                in {WorkSessionStatus.PENDING, WorkSessionStatus.RUNNING}
                or now - lookup.updated_at <= self._retention
            )
        ):
            return
        cutoff = now - self._retention
        # A newly finished run cannot expire before now + retention. Refreshing
        # an existing run can only postpone its expiry, so early sweeps are safe.
        oldest = now
        expired_ids = []
        for session_id, session in self._by_id.items():
            if session.status in {WorkSessionStatus.PENDING, WorkSessionStatus.RUNNING}:
                continue
            if session.updated_at < cutoff:
                expired_ids.append(session_id)
            else:
                oldest = min(oldest, session.updated_at)
        self._next_expiry = oldest + self._retention
        for session_id in expired_ids:
            session = self._by_id.pop(session_id)
            if self._by_origin.get(session.origin) is session:
                self._by_origin.pop(session.origin, None)
