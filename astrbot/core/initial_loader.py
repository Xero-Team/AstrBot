"""Application-level supervision for the core lifecycle and Dashboard."""

from __future__ import annotations

import asyncio
import signal
import traceback
from collections.abc import Awaitable

from astrbot import logger
from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
from astrbot.core.log import LogBroker
from astrbot.core.runtime_services import RuntimeServices
from astrbot.core.utils.error_redaction import redact_sensitive_text, safe_error
from astrbot.core.utils.task_utils import await_first_terminal_task
from astrbot.dashboard.server import AstrBotDashboard

# Keep stop plus dashboard shutdown below Docker's 10-second SIGKILL grace period.
STOP_TIMEOUT = 5
DASHBOARD_SHUTDOWN_TIMEOUT = 3


def _ignore_signal() -> None:
    """Keep repeated signals from interrupting an in-progress shutdown."""


class InitialLoader:
    """Start one initialized core runtime and supervise its process tasks."""

    def __init__(
        self,
        services: RuntimeServices,
        log_broker: LogBroker,
        *,
        webui_dir: str | None = None,
    ) -> None:
        self.services = services
        self.logger = logger
        self.log_broker = log_broker
        self.webui_dir = webui_dir
        self.core_lifecycle: AstrBotCoreLifecycle | None = None
        self.dashboard_server: AstrBotDashboard | None = None

    async def _stop_lifecycle(self, lifecycle: AstrBotCoreLifecycle) -> None:
        """Stop once without hiding the task failure that triggered shutdown."""
        try:
            await lifecycle.stop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Failed to stop AstrBot core: %s", safe_error("", exc))

    @staticmethod
    async def _wait_for_runtime_tasks(tasks: list[asyncio.Task[None]]) -> None:
        """Wait until a runtime task completes or surface its failure."""
        await await_first_terminal_task(tasks)

    @staticmethod
    async def _cancel_and_join(tasks: list[asyncio.Task[None]]) -> None:
        """Cancel unfinished sibling tasks and wait for them to settle."""
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _dashboard_shutdown_event(
        lifecycle: AstrBotCoreLifecycle,
    ) -> asyncio.Event | None:
        event = getattr(lifecycle, "dashboard_shutdown_event", None)
        if isinstance(event, asyncio.Event):
            return event
        runtime = getattr(lifecycle, "runtime", None)
        event = getattr(runtime, "dashboard_shutdown_event", None)
        return event if isinstance(event, asyncio.Event) else None

    async def _stop_lifecycle_with_timeout(
        self,
        lifecycle: AstrBotCoreLifecycle,
    ) -> None:
        """Stop the lifecycle without letting a stuck teardown block exit."""
        stop_task = asyncio.create_task(self._stop_lifecycle(lifecycle))
        try:
            done, _pending = await asyncio.wait({stop_task}, timeout=STOP_TIMEOUT)
        except asyncio.CancelledError:
            stop_task.cancel()
            raise
        if not done:
            logger.error("Stopping AstrBot timed out after %s seconds.", STOP_TIMEOUT)
            stop_task.cancel()
            return
        if not stop_task.cancelled() and (exc := stop_task.exception()) is not None:
            logger.error("Failed to stop AstrBot: %s", safe_error("", exc))

    @staticmethod
    async def _settle_runtime_tasks(tasks: list[asyncio.Task[None]]) -> None:
        """Let the Dashboard finish draining, then cancel what remains."""
        if not tasks:
            return
        done, pending = await asyncio.wait(tasks, timeout=DASHBOARD_SHUTDOWN_TIMEOUT)
        finished = set(done)
        if pending:
            for task in pending:
                task.cancel()
            settled, stuck = await asyncio.wait(
                pending,
                timeout=DASHBOARD_SHUTDOWN_TIMEOUT,
            )
            finished.update(settled)
            for task in stuck:
                logger.error(
                    "AstrBot runtime task %s ignored cancellation during shutdown.",
                    task.get_name(),
                )
        for task in finished:
            if not task.cancelled() and (exc := task.exception()) is not None:
                logger.error(
                    "AstrBot runtime task failed during shutdown: %s",
                    safe_error("", exc),
                )

    async def _close_database(self) -> None:
        """Dispose the database after supervision, even if stop stalled."""
        await self.services.db.close()

    async def start(self) -> None:
        """Initialize and supervise the core and Dashboard for this process."""
        loop = asyncio.get_running_loop()
        main_task = asyncio.current_task()
        sigterm_installed = False
        sigterm_received = False

        def handle_sigterm() -> None:
            nonlocal sigterm_received
            if sigterm_received:
                return
            sigterm_received = True
            if main_task is not None:
                main_task.cancel()

        if main_task is not None:
            try:
                loop.add_signal_handler(signal.SIGTERM, handle_sigterm)
                sigterm_installed = True
            except (NotImplementedError, RuntimeError) as exc:
                # Signal handlers are unavailable on Windows event loops.
                logger.debug(
                    "SIGTERM signal handler unavailable: %s",
                    safe_error("", exc),
                )

        lifecycle = AstrBotCoreLifecycle(self.log_broker, self.services)
        self.core_lifecycle = lifecycle
        tasks: list[asyncio.Task[None]] = []
        shutdown_for_sigterm = False

        try:
            try:
                await lifecycle.initialize()
            except asyncio.CancelledError:
                if not sigterm_received:
                    raise
                shutdown_for_sigterm = True
                logger.info("🌈 Shutting down AstrBot...")
            except Exception as exc:
                logger.critical(redact_sensitive_text(traceback.format_exc()))
                logger.critical("😭 初始化 AstrBot 失败：%s !!!", safe_error("", exc))
                raise
            else:
                try:
                    runtime = lifecycle.runtime
                    self.dashboard_server = await AstrBotDashboard.create(
                        runtime,
                        lifecycle,
                        self.services.db,
                        runtime.dashboard_shutdown_event,
                        self.webui_dir,
                    )
                    core_task = asyncio.create_task(
                        lifecycle.start(),
                        name="astrbot-core",
                    )
                    tasks.append(core_task)
                    dashboard_coro: Awaitable[None] | None = self.dashboard_server.run()
                    if dashboard_coro is not None:
                        tasks.append(
                            asyncio.create_task(
                                dashboard_coro,
                                name="astrbot-dashboard",
                            )
                        )
                    await self._wait_for_runtime_tasks(tasks)
                except asyncio.CancelledError:
                    if not sigterm_received:
                        raise
                    shutdown_for_sigterm = True
                    logger.info("🌈 Shutting down AstrBot...")
        finally:
            if shutdown_for_sigterm and sigterm_installed:
                loop.add_signal_handler(signal.SIGTERM, _ignore_signal)
            lifecycle_stopped = shutdown_for_sigterm
            try:
                try:
                    if shutdown_for_sigterm:
                        await self._stop_lifecycle_with_timeout(lifecycle)
                        shutdown_event = self._dashboard_shutdown_event(lifecycle)
                        if shutdown_event is not None:
                            shutdown_event.set()
                        await self._settle_runtime_tasks(tasks)
                    else:
                        await self._cancel_and_join(tasks)
                finally:
                    if not lifecycle_stopped:
                        await self._stop_lifecycle(lifecycle)
            finally:
                try:
                    await self._close_database()
                finally:
                    try:
                        if lifecycle.reboot_requested:
                            process_rebooter = lifecycle.process_rebooter
                            if process_rebooter is None:
                                logger.error(
                                    "Restart was requested without a process "
                                    "rebooter; skipping process replace"
                                )
                            else:
                                process_rebooter.reboot(delay=0)
                    finally:
                        if sigterm_installed:
                            loop.remove_signal_handler(signal.SIGTERM)
