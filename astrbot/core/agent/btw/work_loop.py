"""The BTW work-loop prototype backed by the existing Agent tool loop."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from typing import Protocol

from astrbot import logger
from astrbot.core.agent.run_state import (
    ACK_DELIVERY_RECEIPT_EXTRA,
    ACK_HISTORY_PROJECTION_EXTRA,
)
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.platform.astr_message_event import AstrMessageEvent, event_context
from astrbot.core.utils.active_event_registry import ActiveEventControl
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.session_lock import SessionLockManager
from astrbot.core.utils.task_utils import create_tracked_task
from astrbot.core.utils.trace import TraceSpan, trace_execution

from . import i18n as work_i18n
from .types import (
    WorkSession,
    WorkSessionStatus,
    resolve_run_status,
    stop_requested,
)
from .work_sessions import WorkSessionManager


class AgentRequestExecutor(Protocol):
    """The existing Agent request path required by the work loop."""

    def process(self, event: AstrMessageEvent) -> AsyncGenerator[None]:
        """Yield pipeline progress markers for one event."""
        ...


ResultDispatcher = Callable[[AstrMessageEvent], Awaitable[None]]
ResultReporter = Callable[[AstrMessageEvent, str], Awaitable[None]]
EventFinalizer = Callable[[AstrMessageEvent], Awaitable[None]]


class WorkLoop:
    """Run classified work with the current Agent and tool infrastructure."""

    def __init__(
        self,
        executor: AgentRequestExecutor,
        sessions: WorkSessionManager,
        *,
        max_concurrent: int = 2,
    ) -> None:
        self.executor = executor
        self.sessions = sessions
        self._origin_locks = SessionLockManager()
        self._semaphore = asyncio.Semaphore(max(1, max_concurrent))
        self._background_tasks: set[asyncio.Task] | None = None
        self._active_event_registry: ActiveEventControl | None = None
        self._result_dispatcher: ResultDispatcher | None = None
        self._result_reporter: ResultReporter | None = None
        self._event_finalizer: EventFinalizer | None = None
        self._tasks: dict[asyncio.Task, tuple[AstrMessageEvent, str]] = {}
        self._closed = False

    def configure_detached_execution(
        self,
        *,
        background_tasks: set[asyncio.Task],
        result_dispatcher: ResultDispatcher,
        event_finalizer: EventFinalizer,
        result_reporter: ResultReporter | None = None,
        active_event_registry: ActiveEventControl | None = None,
    ) -> None:
        """Attach runtime-owned background execution services.

        Args:
            background_tasks: Runtime task registry cancelled during shutdown.
            result_dispatcher: Delivers a generated work result through the
                configured result-decorate and response stages.
            event_finalizer: Releases the event after detached work finishes.
            result_reporter: Delivers a work result through the conversation
                loop, which owns what the user is told about a task.  Without
                one, results go straight out through ``result_dispatcher``.
            active_event_registry: Lets stop and platform teardown drain work
                even while it is queued.
        """
        self._background_tasks = background_tasks
        self._active_event_registry = active_event_registry
        self._result_dispatcher = result_dispatcher
        self._event_finalizer = event_finalizer
        self._result_reporter = result_reporter

    async def process(self, event: AstrMessageEvent) -> AsyncGenerator[None]:
        """Execute one work-loop request inline.

        Args:
            event: The classified message event.

        Yields:
            Pipeline progress markers emitted by the existing Agent executor.
        """
        session = await self.sessions.create(
            event.unified_msg_origin, event.message_str
        )
        self._prepare_event(event, session.id)
        async for progress in self._execute(event, session):
            yield progress

    async def submit(self, event: AstrMessageEvent) -> AsyncGenerator[None]:
        """Acknowledge work, then run it without retaining the request pipeline.

        Falls back to inline execution when no runtime task registry is
        attached, which keeps the primitive usable in isolated tests.
        """
        if self._closed:
            event.set_result(
                MessageEventResult().message(
                    work_i18n.text(
                        work_i18n.resolve_event_locale(event),
                        "btw.work.status.cancelled",
                    )
                )
            )
            yield
            return
        if (
            self._background_tasks is None
            or self._result_dispatcher is None
            or self._event_finalizer is None
        ):
            async for progress in self.process(event):
                yield progress
            return

        session = await self.sessions.create(
            event.unified_msg_origin, event.message_str
        )
        self._prepare_event(event, session.id)
        event.set_result(
            MessageEventResult().message(
                work_i18n.text(
                    work_i18n.resolve_event_locale(event), "btw.work.started"
                )
            )
        )
        handed_off = False
        try:
            yield

            if self._closed:
                return

            # The first yield returns only after the normal response stages
            # deliver the acknowledgement.  Marking it here prevents the
            # scheduler from releasing event-owned temporary files before the
            # worker needs them.  Losing this race to a concurrent close() only
            # skips the work.
            handed_off = self._schedule_detached(event, session)
        finally:
            # Nothing owns the queued session until the background run is
            # registered.  A generator closed first -- a later stage stops the
            # event, or the request is cancelled -- would otherwise leave a
            # queued task that expires only on reload.
            if not handed_off:
                await self.sessions.cancel_if_pending(session.id)

    async def schedule(self, event: AstrMessageEvent) -> WorkSession:
        """Run one work task detached, without delivering its result here.

        This is how the work loop acts as a tool for the conversation loop: the
        caller has already put the complete task in ``event.message_str``, the
        work run executes in the background, and its result is delivered
        through the normal response stages when it finishes.

        Args:
            event: The prepared work event carrying the task to run.

        Returns:
            The created work session.

        Raises:
            RuntimeError: The loop is closed or has no runtime services
                attached, so it cannot run work in the background.
        """
        if not self._detached_ready():
            raise RuntimeError("Work loop cannot run detached work")
        session = await self.sessions.create(
            event.unified_msg_origin, event.message_str
        )
        self._prepare_event(event, session.id)
        if not self._schedule_detached(event, session):
            await self._finalize_session(session, WorkSessionStatus.CANCELLED)
            raise RuntimeError("Work loop cannot run detached work")
        return session

    def _detached_ready(self) -> bool:
        """Return whether this loop owns the services detached work needs."""
        return (
            not self._closed
            and self._background_tasks is not None
            and self._result_dispatcher is not None
            and self._event_finalizer is not None
        )

    def _schedule_detached(self, event: AstrMessageEvent, session: WorkSession) -> bool:
        """Hand one prepared work event to the runtime's background registry.

        Returns:
            Whether the work run was registered; ``False`` when the loop has no
            services to run it, which happens only while shutting down.
        """
        if not self._detached_ready():
            return False
        assert self._background_tasks is not None
        self._take_acknowledgement_delivery(event)
        event.set_extra("btw_detached_work", True)
        # Establish the cleanup scope before the registry can cancel the task.
        task = create_tracked_task(
            self._background_tasks,
            self._run_detached(event, session),
            name=f"btw_work:{session.id}",
            eager_start=True,
        )
        self._tasks[task] = (event, session.id)
        task.add_done_callback(lambda done: self._tasks.pop(done, None))
        if self._active_event_registry is not None:
            self._active_event_registry.register_background_task(event, task)
        return True

    async def close(self) -> None:
        """Cancel and finalize this profile's work, including unstarted tasks."""
        self._closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _prepare_event(event: AstrMessageEvent, session_id: str) -> None:
        """Mark an event so Agent assembly uses the work-loop policy."""
        event.set_extra("btw_work_session_id", session_id)
        event.set_extra("btw_loop", "work")
        event.set_extra("btw_agent_lock_key", f"{event.unified_msg_origin}:work")

    async def _finalize_session(
        self,
        session: WorkSession,
        status: WorkSessionStatus,
        *,
        error: str | None = None,
    ) -> None:
        """Record one terminal status for a work session still in flight."""
        if session.status not in {
            WorkSessionStatus.PENDING,
            WorkSessionStatus.RUNNING,
        }:
            return
        await self.sessions.update_status(session.id, status, error=error)

    @staticmethod
    def _take_acknowledgement_delivery(event: AstrMessageEvent) -> None:
        """Keep the request acknowledgement receipt, clearing it for work.

        Detached work reuses the request event, so its own result receipt must
        start empty.  The accepted acknowledgement stays available to the
        request's pending assistant history under dedicated extras until the
        work run reaches its executor.
        """
        for extra, preserved in (
            ("delivery_receipt", ACK_DELIVERY_RECEIPT_EXTRA),
            ("history_projection", ACK_HISTORY_PROJECTION_EXTRA),
        ):
            value = event.get_extra(extra)
            if value is not None:
                event.set_extra(preserved, value)
            event.set_extra(extra, None)

    @staticmethod
    def _open_trace(event: AstrMessageEvent) -> tuple[TraceSpan, str]:
        """Create the detached work trace linked to its request trace."""
        parent_id = event.get_extra("btw_parent_trace_id")
        if parent_id is not None:
            # A synthetic work event already owns an independent root.
            return event.trace, parent_id
        # The request trace belongs to the acknowledgement pipeline.
        parent_trace = getattr(event, "trace", None)
        return (
            TraceSpan("BTW work", umo=event.unified_msg_origin),
            getattr(parent_trace, "trace_id", ""),
        )

    async def _execute(
        self,
        event: AstrMessageEvent,
        session: WorkSession,
    ) -> AsyncGenerator[None]:
        """Run one already-created work session and update its lifecycle."""
        produced = False
        try:
            # The Agent serializes work per origin. Wait for that turn before
            # taking a profile slot, so other origins can still make progress.
            async with (
                self._origin_locks.acquire_lock(event.unified_msg_origin),
                self._semaphore,
            ):
                if stop_requested(event):
                    # The request was stopped while this run waited its turn, so
                    # it never starts work the user already withdrew.
                    await self._finalize_session(
                        session,
                        WorkSessionStatus.CANCELLED,
                    )
                    return
                if session.status is not WorkSessionStatus.PENDING:
                    return
                await self.sessions.update_status(
                    session.id,
                    WorkSessionStatus.RUNNING,
                )
                # The request acknowledgement is no longer in scope once the
                # work run reaches its executor.
                event.set_extra(ACK_DELIVERY_RECEIPT_EXTRA, None)
                event.set_extra(ACK_HISTORY_PROJECTION_EXTRA, None)
                async with aclosing(self.executor.process(event)) as progress_iter:
                    async for progress in progress_iter:
                        produced = True
                        yield progress
        except asyncio.CancelledError:
            await self._finalize_session(
                session,
                WorkSessionStatus.CANCELLED,
            )
            raise
        except Exception:
            await self._finalize_session(
                session,
                WorkSessionStatus.FAILED,
                error="Work task failed.",
            )
            raise
        else:
            status = resolve_run_status(event, produced=produced)
            await self._finalize_session(
                session,
                status,
                error="Work task failed."
                if status is WorkSessionStatus.FAILED
                else None,
            )

    async def _run_detached(
        self, event: AstrMessageEvent, session: WorkSession
    ) -> None:
        """Give each detached run its own trace and cleanup scope."""
        assert self._event_finalizer is not None
        caught_error = False
        cancelled = False
        escaped_error = False
        finalized = False

        def end_fields() -> dict[str, str | None]:
            fields: dict[str, str | None] = {
                "work_status": session.status.value,
                "delivery_status": getattr(
                    event.get_extra("delivery_receipt"), "status", None
                ),
            }
            if escaped_error:
                return fields
            if cancelled or session.status is WorkSessionStatus.CANCELLED:
                fields["status"] = "cancelled"
                fields["error"] = None
            elif caught_error or session.status is WorkSessionStatus.FAILED:
                fields["status"] = "error"
            elif session.status is WorkSessionStatus.COMPLETED:
                fields["status"] = "success"
            return fields

        try:
            try:
                trace, parent_id = self._open_trace(event)
            except asyncio.CancelledError:
                cancelled = True
                await self._finalize_session(session, WorkSessionStatus.CANCELLED)
                raise
            except Exception as exc:
                caught_error = True
                await self._finalize_session(
                    session, WorkSessionStatus.FAILED, error="Work task failed."
                )
                # Do not send provider details to the background exception log.
                logger.error("BTW work task failed: %s", safe_error("", exc))
                return

            with trace_execution(trace, end_fields=end_fields):
                try:
                    trace.record(
                        "event_received",
                        parent_trace_id=parent_id,
                        work_session_id=session.id,
                    )
                    # Yield the eager start back to the acknowledgement pipeline.
                    await asyncio.sleep(0)
                    event.trace = event.span = trace
                    with event_context(event):
                        await self._execute_and_deliver(event, session)
                except asyncio.CancelledError:
                    cancelled = True
                    await self._finalize_session(session, WorkSessionStatus.CANCELLED)
                    raise
                except Exception as exc:
                    caught_error = True
                    await self._finalize_session(
                        session, WorkSessionStatus.FAILED, error="Work task failed."
                    )
                    # Do not send provider details to the background exception log.
                    logger.error("BTW work task failed: %s", safe_error("", exc))
                finally:
                    finalized = True
                    try:
                        await self._event_finalizer(event)
                    except BaseException:
                        escaped_error = True
                        raise
        finally:
            if not finalized:
                await self._event_finalizer(event)

    async def _execute_and_deliver(
        self, event: AstrMessageEvent, session: WorkSession
    ) -> None:
        """Close a stopped executor before it emits any further results."""
        async with aclosing(self._execute(event, session)) as execution:
            async for _ in execution:
                if stop_requested(event):
                    await self._finalize_session(session, WorkSessionStatus.CANCELLED)
                    return
                await self._deliver(event, session.id)
        await self._record_delivery_outcome(event, session.id)

    async def _deliver(self, event: AstrMessageEvent, session_id: str) -> None:
        """Deliver one work result through whoever owns the user-facing report.

        The conversation loop owns what the user hears about a task, so a work
        run hands its result there when a reporter is attached.  Without one,
        the result goes straight out through the runtime's own dispatcher.
        """
        if self._result_reporter is None:
            assert self._result_dispatcher is not None
            await self._result_dispatcher(event)
            return
        await self._result_reporter(event, session_id)

    async def _record_delivery_outcome(
        self, event: AstrMessageEvent, session_id: str
    ) -> None:
        """Fold the platform's answer about the result into the work status.

        The response stage turns a refused or unconfirmed send into a delivery
        receipt rather than raising, so a run whose result never reached the
        user still ends here successfully.  Only a completed run is adjusted:
        a failed or cancelled one already has the stronger answer.

        Args:
            event: The finished work event carrying the delivery receipt.
            session_id: The work session that produced the result.
        """
        receipt_status = getattr(event.get_extra("delivery_receipt"), "status", None)
        if receipt_status == "failed":
            await self.sessions.update_status_if(
                session_id,
                WorkSessionStatus.COMPLETED,
                WorkSessionStatus.FAILED,
                error="Work result was not delivered.",
            )
        elif receipt_status in {"partial", "unknown"}:
            await self.sessions.update_status_if(
                session_id,
                WorkSessionStatus.COMPLETED,
                WorkSessionStatus.UNCONFIRMED,
                error="Work result was only partially delivered."
                if receipt_status == "partial"
                else None,
            )
