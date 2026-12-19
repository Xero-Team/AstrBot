import asyncio
import os
import signal
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import astrbot.core.initial_loader as initial_loader


def _lifecycle(*, start) -> SimpleNamespace:
    return SimpleNamespace(
        initialize=AsyncMock(),
        start=start,
        stop=AsyncMock(),
        reboot_requested=False,
        process_rebooter=SimpleNamespace(reboot=MagicMock()),
        runtime=SimpleNamespace(dashboard_shutdown_event=asyncio.Event()),
    )


def _loader(monkeypatch, lifecycle, dashboard_run, *, db=None):
    monkeypatch.setattr(
        initial_loader,
        "AstrBotCoreLifecycle",
        lambda *_args: lifecycle,
    )

    class DashboardFactory:
        @classmethod
        async def create(cls, *_args, **_kwargs):
            return SimpleNamespace(run=dashboard_run)

    monkeypatch.setattr(initial_loader, "AstrBotDashboard", DashboardFactory)
    if db is None:
        db = MagicMock()
        db.close = AsyncMock()
    return initial_loader.InitialLoader(
        services=SimpleNamespace(db=db),
        log_broker=MagicMock(),
    )


@pytest.mark.asyncio
async def test_initial_loader_propagates_initialize_failure_after_cleanup(monkeypatch):
    lifecycle = _lifecycle(start=AsyncMock())
    lifecycle.initialize.side_effect = RuntimeError("database failed")
    loader = _loader(monkeypatch, lifecycle, lambda: None)

    with pytest.raises(RuntimeError, match="database failed"):
        await loader.start()

    lifecycle.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_dashboard_failure_cancels_core_and_stops_lifecycle(monkeypatch):
    core_cancelled = asyncio.Event()

    async def core_start() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            core_cancelled.set()

    async def dashboard_run() -> None:
        raise RuntimeError("dashboard failed")

    lifecycle = _lifecycle(start=core_start)
    loader = _loader(monkeypatch, lifecycle, dashboard_run)

    with pytest.raises(RuntimeError, match="dashboard failed"):
        await loader.start()

    assert core_cancelled.is_set()
    lifecycle.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_core_failure_cancels_dashboard_and_stops_lifecycle(monkeypatch):
    dashboard_cancelled = asyncio.Event()

    async def core_start() -> None:
        raise RuntimeError("core failed")

    async def dashboard_run() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            dashboard_cancelled.set()

    lifecycle = _lifecycle(start=core_start)
    loader = _loader(monkeypatch, lifecycle, dashboard_run)

    with pytest.raises(RuntimeError, match="core failed"):
        await loader.start()

    assert dashboard_cancelled.is_set()
    lifecycle.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_normal_runtime_return_stops_lifecycle_once(monkeypatch):
    lifecycle = _lifecycle(start=AsyncMock())
    loader = _loader(monkeypatch, lifecycle, lambda: None)

    await loader.start()

    lifecycle.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_normal_core_return_cancels_dashboard_and_stops_lifecycle(monkeypatch):
    """A completed Core cannot leave the Dashboard serving on its own."""
    dashboard_cancelled = asyncio.Event()

    async def dashboard_run() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            dashboard_cancelled.set()

    lifecycle = _lifecycle(start=AsyncMock())
    loader = _loader(monkeypatch, lifecycle, dashboard_run)

    await loader.start()

    assert dashboard_cancelled.is_set()
    lifecycle.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_cancellation_stops_lifecycle_once(monkeypatch):
    async def core_start() -> None:
        await asyncio.Event().wait()

    lifecycle = _lifecycle(start=core_start)
    loader = _loader(monkeypatch, lifecycle, lambda: None)
    task = asyncio.create_task(loader.start())
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    lifecycle.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_core_self_cancellation_cancels_dashboard_and_stops_lifecycle(
    monkeypatch,
):
    """A cancelled Core task must not leave Dashboard supervision blocked."""
    dashboard_cancelled = asyncio.Event()

    async def core_start() -> None:
        raise asyncio.CancelledError

    async def dashboard_run() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            dashboard_cancelled.set()

    lifecycle = _lifecycle(start=core_start)
    loader = _loader(monkeypatch, lifecycle, dashboard_run)

    with pytest.raises(asyncio.CancelledError):
        await loader.start()

    assert dashboard_cancelled.is_set()
    lifecycle.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_real_lifecycle_event_bus_failure_cancels_dashboard(monkeypatch):
    """A real start() must end when dispatch fails despite default diagnostics."""
    from astrbot.core.agent.follow_up import FollowUpCoordinator
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
    from astrbot.core.runtime_catalogs import RuntimeCatalogs
    from astrbot.core.webchat.queue_manager import WebChatQueueManager
    from astrbot.core.webchat.run_coordinator import WebChatRunCoordinator

    config = MagicMock()
    config.get = MagicMock(return_value="")
    webchat_queue_manager = WebChatQueueManager()
    db = MagicMock()
    db.close = AsyncMock()
    db.chat_usage_writer = MagicMock()
    db.chat_usage_writer.close = AsyncMock()
    services = SimpleNamespace(
        config=config,
        db=db,
        preferences=MagicMock(),
        html_renderer=MagicMock(),
        file_token_service=MagicMock(),
        pip_installer=MagicMock(),
        catalogs=RuntimeCatalogs(),
        webchat_queue_manager=webchat_queue_manager,
        webchat_run_coordinator=WebChatRunCoordinator(webchat_queue_manager),
        follow_up_coordinator=FollowUpCoordinator(),
        llm_metadata_catalog=MagicMock(),
        metrics=MagicMock(),
        computer_runtime=MagicMock(),
        tool_image_cache=MagicMock(),
        demo_mode=False,
    )
    lifecycle = AstrBotCoreLifecycle(MagicMock(), services)
    dashboard_cancelled = asyncio.Event()
    stop_calls = 0
    real_stop = lifecycle.stop

    async def initialize() -> None:
        lifecycle._initialized = True
        lifecycle.dashboard_shutdown_event = asyncio.Event()
        lifecycle._runtime = SimpleNamespace(
            dashboard_shutdown_event=lifecycle.dashboard_shutdown_event,
        )
        lifecycle.event_bus = MagicMock()
        lifecycle.event_bus.close = AsyncMock()

        async def fail_dispatch() -> None:
            raise RuntimeError("event bus failed")

        lifecycle.event_bus.dispatch = fail_dispatch
        lifecycle.execution_context = MagicMock()
        lifecycle.execution_context._register_tasks = []
        lifecycle.cron_manager = None
        lifecycle.temp_dir_cleaner = None

    async def tracking_stop() -> None:
        nonlocal stop_calls
        stop_calls += 1
        await real_stop()

    async def dashboard_run() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            dashboard_cancelled.set()

    lifecycle.initialize = initialize
    lifecycle.stop = tracking_stop
    loader = _loader(monkeypatch, lifecycle, dashboard_run)

    with pytest.raises(RuntimeError, match="event bus failed"):
        await loader.start()

    assert dashboard_cancelled.is_set()
    assert stop_calls == 1


@pytest.mark.asyncio
async def test_initial_loader_reboots_after_stop_when_requested(monkeypatch):
    call_order: list[str] = []
    reboot = MagicMock()

    def reboot_impl(delay: int = 3) -> None:
        call_order.append(f"reboot:{delay}")

    reboot.side_effect = reboot_impl

    lifecycle = _lifecycle(start=AsyncMock())
    lifecycle.reboot_requested = True
    lifecycle.process_rebooter = SimpleNamespace(reboot=reboot)
    original_stop = lifecycle.stop

    async def tracking_stop() -> None:
        call_order.append("stop")
        await original_stop()

    lifecycle.stop = tracking_stop
    loader = _loader(monkeypatch, lifecycle, lambda: None)

    await loader.start()

    assert call_order == ["stop", "reboot:0"]
    reboot.assert_called_once_with(delay=0)
    original_stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_initial_loader_does_not_reboot_without_request(monkeypatch):
    lifecycle = _lifecycle(start=AsyncMock())
    reboot = MagicMock()
    lifecycle.process_rebooter = SimpleNamespace(reboot=reboot)
    loader = _loader(monkeypatch, lifecycle, lambda: None)

    await loader.start()

    reboot.assert_not_called()
    lifecycle.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_restart_flushes_dashboard_then_stops_then_reboots(monkeypatch):
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle

    call_order: list[str] = []
    reboot = MagicMock()
    dashboard_started = asyncio.Event()
    shutdown_event = asyncio.Event()

    def reboot_impl(delay: int = 3) -> None:
        call_order.append(f"reboot:{delay}")

    reboot.side_effect = reboot_impl

    config = MagicMock()
    config.get = MagicMock(return_value="")
    db = MagicMock()
    db.close = AsyncMock()
    db.chat_usage_writer = MagicMock()
    db.chat_usage_writer.close = AsyncMock()
    lifecycle = AstrBotCoreLifecycle(
        MagicMock(),
        SimpleNamespace(config=config, db=db),
    )

    async def initialize() -> None:
        lifecycle._initialized = True
        lifecycle.dashboard_shutdown_event = shutdown_event
        lifecycle.process_rebooter = SimpleNamespace(reboot=reboot)
        lifecycle._runtime = SimpleNamespace(dashboard_shutdown_event=shutdown_event)

    async def core_start() -> None:
        await asyncio.Event().wait()

    original_stop = lifecycle.stop

    async def tracking_stop() -> None:
        call_order.append("stop")
        await original_stop()

    async def dashboard_run() -> None:
        dashboard_started.set()
        await shutdown_event.wait()
        call_order.append("response_flushed")

    lifecycle.initialize = initialize
    lifecycle.start = core_start
    lifecycle.stop = tracking_stop
    loader = _loader(monkeypatch, lifecycle, dashboard_run)
    start_task = asyncio.create_task(loader.start())
    await dashboard_started.wait()
    await lifecycle.restart()
    await start_task

    assert call_order == ["response_flushed", "stop", "reboot:0"]
    reboot.assert_called_once_with(delay=0)


@pytest.mark.asyncio
async def test_missing_rebooter_does_not_hide_runtime_failure(monkeypatch):
    lifecycle = _lifecycle(start=AsyncMock(side_effect=RuntimeError("core failed")))
    lifecycle.reboot_requested = True
    lifecycle.process_rebooter = None
    loader = _loader(monkeypatch, lifecycle, lambda: None)

    with pytest.raises(RuntimeError, match="core failed"):
        await loader.start()

    lifecycle.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_rebooter_skips_process_replace(monkeypatch):
    errors: list[str] = []
    monkeypatch.setattr(
        initial_loader.logger,
        "error",
        lambda message, *args: errors.append(message % args if args else message),
    )
    lifecycle = _lifecycle(start=AsyncMock())
    lifecycle.reboot_requested = True
    lifecycle.process_rebooter = None
    loader = _loader(monkeypatch, lifecycle, lambda: None)

    await loader.start()

    lifecycle.stop.assert_awaited_once()
    assert errors == [
        "Restart was requested without a process rebooter; skipping process replace"
    ]


def _sigterm_setup(monkeypatch, stop_side_effect=None):
    running = asyncio.Event()
    core_stopped = asyncio.Event()
    shutdown_event = asyncio.Event()
    state = {"dashboard_cancelled": False, "dashboard_closed": False}

    lifecycle = MagicMock()
    lifecycle.initialize = AsyncMock()
    lifecycle.dashboard_shutdown_event = shutdown_event
    lifecycle.runtime = SimpleNamespace(dashboard_shutdown_event=shutdown_event)
    lifecycle.reboot_requested = False
    lifecycle.process_rebooter = None

    async def core_start() -> None:
        running.set()
        await core_stopped.wait()

    lifecycle.start = MagicMock(side_effect=core_start)

    async def stop() -> None:
        core_stopped.set()
        shutdown_event.set()

    lifecycle.stop = AsyncMock(side_effect=stop_side_effect or stop)

    async def serve() -> None:
        try:
            await shutdown_event.wait()
            state["dashboard_closed"] = True
        except asyncio.CancelledError:
            state["dashboard_cancelled"] = True
            raise

    db = MagicMock()
    db.close = AsyncMock()
    loader = _loader(monkeypatch, lifecycle, serve, db=db)
    return SimpleNamespace(
        start=loader.start,
        lifecycle=lifecycle,
        db=db,
        running=running,
        core_stopped=core_stopped,
        shutdown_event=shutdown_event,
        state=state,
    )


async def _sigterm_while_running(start, running):
    start_task = asyncio.create_task(start())
    await asyncio.wait_for(running.wait(), 1)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(start_task, 5)
    assert not start_task.cancelled()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal handling only")
@pytest.mark.asyncio
async def test_sigterm_shuts_down_dashboard_gracefully(monkeypatch):
    setup = _sigterm_setup(monkeypatch)
    await _sigterm_while_running(setup.start, setup.running)

    setup.lifecycle.stop.assert_awaited_once()
    assert setup.state == {"dashboard_cancelled": False, "dashboard_closed": True}
    setup.db.close.assert_awaited_once()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal handling only")
@pytest.mark.asyncio
async def test_repeated_sigterm_does_not_interrupt_stop(monkeypatch):
    setup = _sigterm_setup(monkeypatch)

    async def stop() -> None:
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0.05)
        setup.core_stopped.set()
        setup.shutdown_event.set()

    setup.lifecycle.stop.side_effect = stop
    await _sigterm_while_running(setup.start, setup.running)

    setup.lifecycle.stop.assert_awaited_once()
    assert setup.state["dashboard_closed"]
    setup.db.close.assert_awaited_once()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal handling only")
@pytest.mark.asyncio
async def test_db_closed_when_stop_raises(monkeypatch):
    monkeypatch.setattr(initial_loader, "DASHBOARD_SHUTDOWN_TIMEOUT", 0.1)

    async def stop() -> None:
        raise RuntimeError("provider terminate failed")

    setup = _sigterm_setup(monkeypatch, stop)
    await _sigterm_while_running(setup.start, setup.running)

    assert setup.state["dashboard_closed"]
    setup.db.close.assert_awaited_once()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal handling only")
@pytest.mark.asyncio
async def test_db_closed_when_stop_hangs(monkeypatch):
    monkeypatch.setattr(initial_loader, "STOP_TIMEOUT", 0.1)
    monkeypatch.setattr(initial_loader, "DASHBOARD_SHUTDOWN_TIMEOUT", 0.1)

    async def stop() -> None:
        # A teardown that ignores cancellation, like a stuck platform adapter.
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)

    setup = _sigterm_setup(monkeypatch, stop)
    await _sigterm_while_running(setup.start, setup.running)

    assert setup.state["dashboard_closed"]
    setup.db.close.assert_awaited_once()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal handling only")
@pytest.mark.asyncio
async def test_sigterm_during_initialize_closes_db(monkeypatch):
    setup = _sigterm_setup(monkeypatch)
    initializing = asyncio.Event()

    async def initialize() -> None:
        initializing.set()
        await asyncio.Event().wait()

    setup.lifecycle.initialize.side_effect = initialize
    start_task = asyncio.create_task(setup.start())
    await asyncio.wait_for(initializing.wait(), 1)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(start_task, 1)

    setup.lifecycle.stop.assert_awaited_once()
    setup.db.close.assert_awaited_once()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal handling only")
@pytest.mark.asyncio
async def test_sigterm_during_dashboard_create_returns_normally(monkeypatch):
    setup = _sigterm_setup(monkeypatch)
    creating = asyncio.Event()

    class BlockingDashboardFactory:
        @classmethod
        async def create(cls, *_args, **_kwargs):
            creating.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(
        initial_loader,
        "AstrBotDashboard",
        BlockingDashboardFactory,
    )
    previous_handler = signal.getsignal(signal.SIGTERM)
    start_task = asyncio.create_task(setup.start())
    await asyncio.wait_for(creating.wait(), 1)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(start_task, 1)

    assert not start_task.cancelled()
    setup.lifecycle.stop.assert_awaited_once()
    setup.db.close.assert_awaited_once()
    assert signal.getsignal(signal.SIGTERM) == previous_handler


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal handling only")
@pytest.mark.asyncio
async def test_stuck_runtime_task_does_not_block_shutdown(monkeypatch):
    monkeypatch.setattr(initial_loader, "DASHBOARD_SHUTDOWN_TIMEOUT", 0.05)
    setup = _sigterm_setup(monkeypatch)
    finished = asyncio.Event()

    async def stubborn_core() -> None:
        setup.running.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)
        finally:
            finished.set()

    setup.lifecycle.start = MagicMock(side_effect=stubborn_core)
    previous_handler = signal.getsignal(signal.SIGTERM)
    await _sigterm_while_running(setup.start, setup.running)

    setup.db.close.assert_awaited_once()
    assert signal.getsignal(signal.SIGTERM) == previous_handler
    await asyncio.wait_for(finished.wait(), 1)


@pytest.mark.asyncio
async def test_db_closed_when_stop_is_cancelled(monkeypatch):
    setup = _sigterm_setup(monkeypatch)
    setup.lifecycle.start = AsyncMock()
    setup.lifecycle.stop = AsyncMock(side_effect=asyncio.CancelledError)
    previous_handler = signal.getsignal(signal.SIGTERM)

    with pytest.raises(asyncio.CancelledError):
        await setup.start()

    setup.db.close.assert_awaited_once()
    assert signal.getsignal(signal.SIGTERM) == previous_handler


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal handling only")
@pytest.mark.asyncio
async def test_sigterm_handler_restored_when_db_close_fails(monkeypatch):
    setup = _sigterm_setup(monkeypatch)
    setup.lifecycle.start = AsyncMock()
    setup.db.close = AsyncMock(side_effect=RuntimeError("close failed"))
    previous_handler = signal.getsignal(signal.SIGTERM)

    with pytest.raises(RuntimeError, match="close failed"):
        await setup.start()

    setup.lifecycle.stop.assert_awaited_once()
    assert signal.getsignal(signal.SIGTERM) == previous_handler


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal handling only")
@pytest.mark.asyncio
async def test_sigterm_handler_restored_when_reboot_fails(monkeypatch):
    setup = _sigterm_setup(monkeypatch)
    setup.lifecycle.start = AsyncMock()
    setup.lifecycle.reboot_requested = True
    setup.lifecycle.process_rebooter = SimpleNamespace(
        reboot=MagicMock(side_effect=RuntimeError("reboot failed"))
    )
    previous_handler = signal.getsignal(signal.SIGTERM)

    with pytest.raises(RuntimeError, match="reboot failed"):
        await setup.start()

    setup.db.close.assert_awaited_once()
    assert signal.getsignal(signal.SIGTERM) == previous_handler
