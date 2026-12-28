import asyncio

import pytest

from astrbot.core.utils.active_event_registry import ActiveEventRegistry


class _Event:
    def __init__(self, umo: str) -> None:
        self.unified_msg_origin = umo
        self.extras: dict[str, object] = {}
        self.stopped = False
        self.result: object | None = None

    def set_extra(self, key: str, value: object) -> None:
        self.extras[key] = value

    def get_extra(self, key: str, default=None):
        return self.extras.get(key, default)

    def set_result(self, result: object) -> None:
        self.result = result

    def stop_event(self) -> None:
        self.stopped = True

    def clear_result(self) -> None:
        self.result = None


def test_request_agent_stop_invokes_all_callbacks_despite_one_failure():
    registry = ActiveEventRegistry()
    first = _Event("webchat:session")
    second = _Event("webchat:session")
    called: list[str] = []

    def broken_callback() -> None:
        called.append("broken")
        raise RuntimeError("callback failure")

    registry.register(first)
    registry.register(second)
    registry.register_agent_stop_callback(first, broken_callback)
    registry.register_agent_stop_callback(second, lambda: called.append("second"))

    assert registry.request_agent_stop_all("webchat:session") == 2
    assert first.extras["agent_stop_requested"] is True
    assert second.extras["agent_stop_requested"] is True
    assert set(called) == {"broken", "second"}


def test_stop_all_discards_pending_results():
    registry = ActiveEventRegistry()
    event = _Event("webchat:session")
    event.set_result(object())
    registry.register(event)

    assert registry.stop_all("webchat:session") == 1
    assert event.stopped is True
    assert event.result is None


def test_unregister_agent_stop_callback_and_event_release_runner_controls():
    registry = ActiveEventRegistry()
    event = _Event("webchat:session")
    called: list[str] = []

    def callback() -> None:
        called.append("stop")

    registry.register(event)
    registry.register_agent_stop_callback(event, callback)

    registry.unregister_agent_stop_callback(event, callback)
    registry.request_agent_stop_all("webchat:session")
    assert called == []

    registry.register_agent_stop_callback(event, callback)
    registry.unregister(event)
    assert registry.request_agent_stop_all("webchat:session") == 0
    assert called == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_method", ["stop_all", "request_agent_stop_all"])
async def test_background_stop_cancels_only_matching_session(stop_method: str) -> None:
    registry = ActiveEventRegistry()
    event = _Event("session")
    excluded = _Event("session")
    other = _Event("other")
    owners = (event, event, excluded, other)
    tasks = [asyncio.create_task(asyncio.Event().wait()) for _ in owners]
    for owner, task in zip(owners, tasks, strict=True):
        registry.register_background_task(owner, task)

    try:
        assert getattr(registry, stop_method)("session", exclude=excluded) == 1
        await asyncio.gather(*tasks[:2], return_exceptions=True)
        assert all(task.cancelled() for task in tasks[:2])
        assert all(not task.done() for task in tasks[2:])
        assert event.stopped == (stop_method == "stop_all")
        assert not excluded.stopped and not other.stopped

        late_event = _Event("session")
        late_event.set_extra(
            "_background_stop_signal",
            registry.get_background_stop_signal(event),
        )
        late_task = asyncio.create_task(asyncio.sleep(0))
        tasks.append(late_task)
        registry.register_background_task(late_event, late_task)
        await asyncio.gather(late_task, return_exceptions=True)
        assert late_task.cancelled()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert not registry._background_tasks


@pytest.mark.asyncio
async def test_stop_platform_leaves_targetless_events_and_background_work() -> None:
    registry = ActiveEventRegistry()
    targetless = _Event("cron:OtherMessage:job-1")
    targetless.targetless = True
    targetless_task = asyncio.create_task(asyncio.Event().wait())
    registry.register(targetless)
    registry.register_background_task(targetless, targetless_task)

    real = _Event("cron:GroupMessage:123")
    real.targetless = False
    real_task = asyncio.create_task(asyncio.Event().wait())
    registry.register(real)
    registry.register_background_task(real, real_task)

    try:
        await registry.stop_platform("cron")

        assert targetless.stopped is False
        assert not targetless_task.done()
        assert real.stopped is True
        results = await asyncio.gather(real_task, return_exceptions=True)
        assert len(results) == 1 and isinstance(results[0], asyncio.CancelledError)
    finally:
        targetless_task.cancel()
        real_task.cancel()
        await asyncio.gather(targetless_task, real_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_platform_skips_targetless_only_sessions() -> None:
    registry = ActiveEventRegistry()
    targetless = _Event("cron:OtherMessage:job-2")
    targetless.targetless = True
    task = asyncio.create_task(asyncio.Event().wait())
    registry.register(targetless)
    registry.register_background_task(targetless, task)

    try:
        await registry.stop_platform("cron")

        assert targetless.stopped is False
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_platform_stops_only_real_entries_when_umo_is_shared() -> None:
    registry = ActiveEventRegistry()
    shared_umo = "cron:OtherMessage:job-3"
    targetless = _Event(shared_umo)
    targetless.targetless = True
    targetless_task = asyncio.create_task(asyncio.Event().wait())
    real = _Event(shared_umo)
    real.targetless = False
    real_task = asyncio.create_task(asyncio.Event().wait())
    registry.register(targetless)
    registry.register_background_task(targetless, targetless_task)
    registry.register(real)
    registry.register_background_task(real, real_task)

    try:
        await registry.stop_platform("cron")

        assert targetless.stopped is False
        assert targetless.extras.get("agent_stop_requested") is None
        assert not targetless_task.done()
        assert real.stopped is True
        assert real.extras["agent_stop_requested"] is True
        results = await asyncio.gather(real_task, return_exceptions=True)
        assert len(results) == 1 and isinstance(results[0], asyncio.CancelledError)
    finally:
        targetless_task.cancel()
        real_task.cancel()
        await asyncio.gather(targetless_task, real_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_platform_cancels_and_drains_late_background_work() -> None:
    registry = ActiveEventRegistry()
    first = _Event("bot:FriendMessage:1")
    late = _Event("bot:FriendMessage:2")
    cleaning = asyncio.Event()
    release_cleanup = asyncio.Event()

    async def existing_work() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release_cleanup.wait()

    late_cleaned = asyncio.Event()

    async def late_work() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            late_cleaned.set()

    existing = asyncio.create_task(existing_work())
    late_task = asyncio.create_task(late_work())
    registry.register_background_task(first, existing)
    try:
        await asyncio.sleep(0)
        stop_task = asyncio.create_task(registry.stop_platform("bot"))
        await asyncio.wait_for(cleaning.wait(), timeout=1)
        assert "bot" in registry._stopping_platforms

        registry.register_background_task(late, late_task)
        release_cleanup.set()

        await asyncio.wait_for(stop_task, timeout=1)
        assert late_task.cancelled()
        assert late_cleaned.is_set()
        assert "bot" not in registry._stopping_platforms
        assert not registry._events
        assert not registry._background_tasks
    finally:
        release_cleanup.set()
        for task in (existing, late_task):
            task.cancel()
        await asyncio.gather(existing, late_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_repeated_stop_does_not_interrupt_background_cleanup() -> None:
    registry = ActiveEventRegistry()
    event = _Event("session")
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()

    async def run() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    task = asyncio.create_task(run())
    registry.register_background_task(event, task)
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert registry.request_agent_stop_all("session") == 1
        await asyncio.wait_for(cleaning.wait(), timeout=1)
        assert registry.request_agent_stop_all("session") == 1
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=1)

    assert task.cancelled()
    assert not registry._background_cancel_requested
