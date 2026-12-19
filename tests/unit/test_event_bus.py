"""Tests for EventBus."""

import asyncio
from contextlib import nullcontext, suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from astrbot.core.event_bus import EventBus, build_unique_session_id
from astrbot.core.platform.message_type import MessageType
from astrbot.core.utils.active_event_registry import ActiveEventRegistry


@pytest.fixture
def event_queue():
    """Create an event queue."""
    return asyncio.Queue()


@pytest.fixture
def mock_pipeline_scheduler():
    """Create a mock pipeline scheduler."""
    scheduler = MagicMock()
    scheduler.execute = AsyncMock()
    scheduler.ctx.astrbot_config = {"platform_settings": {}}
    return scheduler


@pytest.fixture
def mock_config_manager():
    """Create a mock config manager."""
    config_mgr = MagicMock()
    config_mgr.get_conf_info = MagicMock(
        return_value={"id": "test-conf-id", "name": "Test Config"}
    )
    return config_mgr


@pytest.fixture
def event_bus(event_queue, mock_pipeline_scheduler, mock_config_manager):
    """Create an EventBus instance."""
    return EventBus(
        event_queue=event_queue,
        pipeline_scheduler_mapping={"test-conf-id": mock_pipeline_scheduler},
        astrbot_config_mgr=mock_config_manager,
    )


class TestEventBusInit:
    """Tests for EventBus initialization."""

    def test_init(self, event_queue, mock_pipeline_scheduler, mock_config_manager):
        """Test EventBus initialization."""
        bus = EventBus(
            event_queue=event_queue,
            pipeline_scheduler_mapping={"test": mock_pipeline_scheduler},
            astrbot_config_mgr=mock_config_manager,
        )

        assert bus.event_queue == event_queue
        assert bus.pipeline_scheduler_mapping == {"test": mock_pipeline_scheduler}
        assert bus.astrbot_config_mgr == mock_config_manager


@pytest.mark.asyncio
async def test_stop_platform_drains_only_owned_messages(event_bus, monkeypatch):
    """Drop queued messages and finish cancellation before database cleanup."""
    registry = ActiveEventRegistry()
    scheduler = event_bus.pipeline_scheduler_mapping["test-conf-id"]
    scheduler.ctx.execution_context.active_event_registry = registry
    owned, other = MagicMock(), MagicMock()
    owned.get_platform_id.return_value = "bot"
    owned.unified_msg_origin = "bot:GroupMessage:1"
    owned.get_extra.return_value = None
    other.get_platform_id.return_value = "bot-other"
    cleaned = asyncio.Event()
    started = asyncio.Event()

    async def run():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    foreground = asyncio.create_task(run())
    background = asyncio.create_task(asyncio.Event().wait())
    unrelated = asyncio.create_task(asyncio.Event().wait())
    registry.register_background_task(owned, background)
    event_bus._pending_tasks = {foreground: owned, unrelated: other}
    event_bus.event_queue.put_nowait(owned)
    event_bus.event_queue.put_nowait(other)
    await asyncio.wait_for(started.wait(), 1)
    try:
        await asyncio.wait_for(event_bus.stop_platform("bot"), 1)
        assert foreground.cancelled() and background.cancelled()
        assert cleaned.is_set()
        assert not unrelated.done()
        assert event_bus.event_queue.get_nowait() is other
        assert event_bus.event_queue.empty()
        owned.trace.record.assert_called_once_with("pipeline_end", status="cancelled")
        assert event_bus.stopped_platforms == {"bot"}
    finally:
        for task in (foreground, background, unrelated):
            task.cancel()
        await asyncio.gather(foreground, background, unrelated, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_platform_blocks_event_waiting_for_concurrency(
    event_bus, event_queue, mock_pipeline_scheduler
):
    """An event queued behind the semaphore must not run after deletion."""
    mock_pipeline_scheduler.ctx.execution_context.active_event_registry = (
        ActiveEventRegistry()
    )
    event_bus._semaphore = asyncio.Semaphore(1)
    await event_bus._semaphore.acquire()
    event = MagicMock()
    event.get_platform_id.return_value = "bot"
    event.get_platform_name.return_value = "webchat"
    event.unified_msg_origin = "bot:FriendMessage:1"
    event.get_extra.return_value = None
    event.get_sender_id.return_value = "sender"
    event.get_sender_name.return_value = "Sender"
    event.get_message_outline.return_value = "hello"

    dispatch = asyncio.create_task(event_bus.dispatch())
    event_queue.put_nowait(event)
    await asyncio.sleep(0)
    await event_bus.stop_platform("bot")
    event_bus._semaphore.release()
    await asyncio.sleep(0.05)
    dispatch.cancel()
    await asyncio.gather(dispatch, return_exceptions=True)

    mock_pipeline_scheduler.execute.assert_not_awaited()
    event.trace.record.assert_any_call("pipeline_end", status="cancelled")


@pytest.mark.asyncio
async def test_cancelled_before_start_releases_concurrency(
    event_bus, mock_pipeline_scheduler
):
    """A task cancelled before its first step must return its semaphore permit."""
    event_bus._semaphore = asyncio.Semaphore(1)
    await event_bus._semaphore.acquire()
    event = MagicMock()
    event.get_platform_id.return_value = "bot"

    async def never_runs() -> None:
        await asyncio.Event().wait()

    task = asyncio.create_task(never_runs())
    event_bus._pending_tasks[task] = event
    task.add_done_callback(event_bus._on_task_done)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert not event_bus._semaphore.locked()
    assert not event_bus._pending_tasks


class TestEventBusDispatch:
    """Tests for EventBus dispatch method."""

    @pytest.mark.asyncio
    async def test_dispatch_processes_event(
        self, event_bus, event_queue, mock_pipeline_scheduler, mock_config_manager
    ):
        """Test that dispatch processes an event from the queue."""
        processed = asyncio.Event()

        async def execute_and_signal(event):  # noqa: ARG001
            processed.set()

        mock_pipeline_scheduler.execute.side_effect = execute_and_signal

        # Create a mock event
        mock_event = MagicMock()
        mock_event.unified_msg_origin = "test-platform:group:123"
        mock_event.get_platform_id.return_value = "test-platform"
        mock_event.get_platform_name.return_value = "Test Platform"
        mock_event.get_sender_name.return_value = "TestUser"
        mock_event.get_sender_id.return_value = "user123"
        mock_event.get_message_outline.return_value = "Hello"

        # Put event in queue
        await event_queue.put(mock_event)

        # Start dispatch in background and cancel after processing
        task = asyncio.create_task(event_bus.dispatch())
        try:
            await asyncio.wait_for(processed.wait(), timeout=1.0)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        # Verify scheduler was called
        mock_pipeline_scheduler.execute.assert_called_once_with(mock_event)
        mock_config_manager.get_conf_info.assert_called_once_with(
            "test-platform:group:123"
        )
        mock_event.trace.record.assert_called_once_with(
            "config_routed", config_name="Test Config"
        )

    @pytest.mark.asyncio
    async def test_dispatch_routes_webchat_thread_by_trusted_parent_session(
        self, event_bus, event_queue, mock_pipeline_scheduler, mock_config_manager
    ):
        processed = asyncio.Event()
        mock_pipeline_scheduler.execute.side_effect = lambda _event: processed.set()

        mock_event = MagicMock()
        mock_event.unified_msg_origin = "webchat:FriendMessage:webchat!alice!thread-1"
        mock_event.get_extra.side_effect = lambda key, default=None: {
            "webchat_parent_session_id": "parent-1"
        }.get(key, default)
        mock_event.get_platform_name.return_value = "webchat"
        mock_event.get_sender_id.return_value = "alice"
        mock_event.get_platform_id.return_value = "webchat"
        mock_event.get_sender_name.return_value = "alice"
        mock_event.get_message_outline.return_value = "hello"
        await event_queue.put(mock_event)

        task = asyncio.create_task(event_bus.dispatch())
        try:
            await asyncio.wait_for(processed.wait(), timeout=1.0)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        mock_config_manager.get_conf_info.assert_called_once_with(
            "webchat:FriendMessage:webchat!alice!parent-1"
        )

    @pytest.mark.asyncio
    async def test_dispatch_handles_missing_scheduler(
        self,
        event_bus,
        event_queue,
        mock_config_manager,
        mock_pipeline_scheduler,
    ):
        """Test that dispatch handles missing scheduler gracefully."""
        logged = asyncio.Event()

        def error_and_signal(*args, **kwargs):  # noqa: ARG001
            logged.set()

        # Configure to return a config ID that has no scheduler
        mock_config_manager.get_conf_info.return_value = {
            "id": "missing-scheduler",
            "name": "Missing Config",
        }

        mock_event = MagicMock()
        mock_event.unified_msg_origin = "test-platform:group:123"
        mock_event.get_platform_id.return_value = "test-platform"
        mock_event.get_platform_name.return_value = "Test Platform"
        mock_event.get_sender_name.return_value = None
        mock_event.get_sender_id.return_value = "user123"
        mock_event.get_message_outline.return_value = "Hello"

        await event_queue.put(mock_event)

        with patch("astrbot.core.event_bus.logger") as mock_logger:
            mock_logger.error.side_effect = error_and_signal
            task = asyncio.create_task(event_bus.dispatch())
            try:
                await asyncio.wait_for(logged.wait(), timeout=1.0)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

            mock_logger.error.assert_called_once()
            assert "missing-scheduler" in mock_logger.error.call_args[0][0]

        mock_pipeline_scheduler.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_dispatch_multiple_events(
        self, event_bus, event_queue, mock_pipeline_scheduler, mock_config_manager
    ):
        """Test that dispatch processes multiple events."""
        processed_all = asyncio.Event()
        processed_count = 0

        async def execute_and_count(event):  # noqa: ARG001
            nonlocal processed_count
            processed_count += 1
            if processed_count == 3:
                processed_all.set()

        mock_pipeline_scheduler.execute.side_effect = execute_and_count

        events = []
        for i in range(3):
            mock_event = MagicMock()
            mock_event.unified_msg_origin = f"test-platform:group:{i}"
            mock_event.get_platform_id.return_value = "test-platform"
            mock_event.get_platform_name.return_value = "Test Platform"
            mock_event.get_sender_name.return_value = f"User{i}"
            mock_event.get_sender_id.return_value = f"user{i}"
            mock_event.get_message_outline.return_value = f"Message {i}"
            events.append(mock_event)
            await event_queue.put(mock_event)

        task = asyncio.create_task(event_bus.dispatch())
        try:
            await asyncio.wait_for(processed_all.wait(), timeout=1.0)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        assert mock_pipeline_scheduler.execute.call_count == 3

    @pytest.mark.asyncio
    async def test_dispatch_falls_back_to_conf_id_when_name_missing(
        self,
        event_bus,
        event_queue,
        mock_config_manager,
        mock_pipeline_scheduler,
    ):
        """Test that missing conf name does not block dispatch."""
        processed = asyncio.Event()
        mock_config_manager.get_conf_info.return_value = {
            "id": "test-conf-id",
        }

        async def execute_and_signal(event):  # noqa: ARG001
            processed.set()

        mock_pipeline_scheduler.execute.side_effect = execute_and_signal

        mock_event = MagicMock()
        mock_event.unified_msg_origin = "test-platform:group:123"
        mock_event.get_platform_id.return_value = "test-platform"
        mock_event.get_platform_name.return_value = "Test Platform"
        mock_event.get_sender_name.return_value = "TestUser"
        mock_event.get_sender_id.return_value = "user123"
        mock_event.get_message_outline.return_value = "Hello"

        await event_queue.put(mock_event)

        with patch.object(event_bus, "_print_event") as mock_print_event:
            task = asyncio.create_task(event_bus.dispatch())
            try:
                await asyncio.wait_for(processed.wait(), timeout=1.0)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        mock_print_event.assert_called_once_with(mock_event, "test-conf-id")
        mock_pipeline_scheduler.execute.assert_called_once_with(mock_event)


class _FakeSessionEvent:
    """Minimal event exposing the accessors used by session isolation."""

    def __init__(
        self,
        platform: str,
        message_type: MessageType,
        *,
        group_id: str = "group",
        session_id: str = "group",
        extras: dict | None = None,
    ) -> None:
        self.message_obj = SimpleNamespace(type=message_type)
        self.session_id = session_id
        self._platform = platform
        self._message_type = message_type
        self._group_id = group_id
        self._extras = dict(extras or {})
        self.trace = SimpleNamespace(
            umo=self.unified_msg_origin,
            context=lambda: nullcontext(),
            record=MagicMock(),
        )

    @property
    def unified_msg_origin(self) -> str:
        return f"{self._platform}:{self._message_type.value}:{self.session_id}"

    def get_platform_name(self) -> str:
        return self._platform

    def get_platform_id(self) -> str:
        return self._platform

    def get_sender_id(self) -> str:
        return "alice"

    def get_sender_name(self) -> str:
        return "alice"

    def get_group_id(self) -> str:
        return self._group_id

    def get_session_id(self) -> str:
        return self.session_id

    def get_message_outline(self) -> str:
        return "hello"

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value


class TestSessionIsolation:
    """Tests for EventBus session isolation."""

    @pytest.mark.parametrize(
        ("platform", "message_type", "enabled", "group_id", "expected_sid"),
        [
            ("aiocqhttp", MessageType.GROUP_MESSAGE, True, "group", "alice_group"),
            ("napcat", MessageType.GROUP_MESSAGE, True, "group", "alice_group"),
            ("slack", MessageType.GROUP_MESSAGE, True, "group", "alice_group"),
            ("dingtalk", MessageType.GROUP_MESSAGE, True, "group", "alice_group"),
            ("qq_official", MessageType.GROUP_MESSAGE, True, "group", "alice_group"),
            ("lark", MessageType.GROUP_MESSAGE, True, "group", "alice%group"),
            ("misskey", MessageType.GROUP_MESSAGE, True, "group", "group_alice"),
            ("matrix", MessageType.GROUP_MESSAGE, True, "", "alice_group"),
            ("telegram", MessageType.GROUP_MESSAGE, True, "group", "group"),
            ("aiocqhttp", MessageType.FRIEND_MESSAGE, True, "", "group"),
            ("aiocqhttp", MessageType.GROUP_MESSAGE, False, "group", "group"),
        ],
    )
    def test_apply_session_isolation(
        self, platform, message_type, enabled, group_id, expected_sid
    ):
        event = _FakeSessionEvent(
            platform, message_type, group_id=group_id, session_id="group"
        )

        EventBus._apply_session_isolation(
            event, {"platform_settings": {"unique_session": enabled}}
        )

        assert event.session_id == expected_sid

    def test_apply_session_isolation_updates_trace_umo(self):
        event = _FakeSessionEvent(
            "aiocqhttp", MessageType.GROUP_MESSAGE, group_id="group", session_id="group"
        )

        EventBus._apply_session_isolation(
            event, {"platform_settings": {"unique_session": True}}
        )

        assert event.session_id == "alice_group"
        assert event.trace.umo == "aiocqhttp:GroupMessage:alice_group"

    def test_apply_session_isolation_keeps_trace_umo_without_isolation(self):
        event = _FakeSessionEvent(
            "aiocqhttp", MessageType.GROUP_MESSAGE, group_id="group", session_id="group"
        )

        EventBus._apply_session_isolation(
            event, {"platform_settings": {"unique_session": False}}
        )

        assert event.trace.umo == "aiocqhttp:GroupMessage:group"

    @pytest.mark.parametrize("post_type", ["notice", "request"])
    def test_notice_and_request_keep_group_session(self, post_type):
        event = _FakeSessionEvent(
            "aiocqhttp",
            MessageType.GROUP_MESSAGE,
            group_id="group",
            extras={"onebot_post_type": post_type},
        )

        EventBus._apply_session_isolation(
            event, {"platform_settings": {"unique_session": True}}
        )

        assert event.session_id == "group"

    def test_build_unique_session_id_unknown_platform(self):
        event = _FakeSessionEvent("telegram", MessageType.GROUP_MESSAGE)
        assert build_unique_session_id(event) is None

    @pytest.mark.asyncio
    async def test_dispatch_isolates_before_execute(
        self, event_queue, mock_config_manager
    ):
        observed = []
        done = asyncio.Event()

        def record(event):
            observed.append(event.session_id)
            done.set()

        scheduler = SimpleNamespace(
            ctx=SimpleNamespace(
                astrbot_config={"platform_settings": {"unique_session": True}}
            ),
            execute=AsyncMock(side_effect=record),
        )
        bus = EventBus(event_queue, {"test-conf-id": scheduler}, mock_config_manager)
        event = _FakeSessionEvent("aiocqhttp", MessageType.GROUP_MESSAGE)

        await event_queue.put(event)
        task = asyncio.create_task(bus.dispatch())
        try:
            await asyncio.wait_for(done.wait(), timeout=2.0)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            await asyncio.gather(*bus._pending_tasks, return_exceptions=True)

        assert observed == ["alice_group"]
        mock_config_manager.get_conf_info.assert_called_once_with(
            "aiocqhttp:GroupMessage:group"
        )


class TestPrintEvent:
    """Tests for _print_event method."""

    def test_print_event_with_sender_name(self, event_bus):
        """Test printing event with sender name."""
        mock_event = MagicMock()
        mock_event.get_platform_id.return_value = "test-platform"
        mock_event.get_platform_name.return_value = "Test Platform"
        mock_event.get_sender_name.return_value = "TestUser"
        mock_event.get_sender_id.return_value = "user123"
        mock_event.get_message_outline.return_value = "Hello"

        with patch("astrbot.core.event_bus.logger") as mock_logger:
            event_bus._print_event(mock_event, "TestConfig")

        mock_logger.info.assert_called_once()
        call_args = mock_logger.info.call_args[0][0]
        assert "TestConfig" in call_args
        assert "TestUser" in call_args
        assert "user123" in call_args
        assert "Hello" in call_args

    def test_print_event_sanitizes_sender_identity(self, event_bus):
        """Platform-controlled sender fields must not inject log lines or secrets."""
        mock_event = MagicMock()
        mock_event.get_platform_id.return_value = "test-platform"
        mock_event.get_platform_name.return_value = "Test Platform"
        mock_event.get_sender_name.return_value = (
            "Evil\r\nInjected api_key=top-secret " + "x" * 200
        )
        mock_event.get_sender_id.return_value = "user\nid"
        mock_event.get_message_outline.return_value = "Hello"

        with patch("astrbot.core.event_bus.logger") as mock_logger:
            event_bus._print_event(mock_event, "TestConfig")

        call_args = mock_logger.info.call_args[0][0]
        assert "\r" not in call_args
        assert "\n" not in call_args
        assert "top-secret" not in call_args
        summary = mock_logger.info.call_args.kwargs["extra"]["summary"]
        assert "\r" not in summary
        assert "\n" not in summary
        assert "top-secret" not in summary
        assert len(summary) < 400

    def test_print_event_without_sender_name(self, event_bus):
        """Test printing event without sender name."""
        mock_event = MagicMock()
        mock_event.get_platform_id.return_value = "test-platform"
        mock_event.get_platform_name.return_value = "Test Platform"
        mock_event.get_sender_name.return_value = None
        mock_event.get_sender_id.return_value = "user123"
        mock_event.get_message_outline.return_value = "Hello"

        with patch("astrbot.core.event_bus.logger") as mock_logger:
            event_bus._print_event(mock_event, "TestConfig")

        mock_logger.info.assert_called_once()
        call_args = mock_logger.info.call_args[0][0]
        assert "TestConfig" in call_args
        assert "user123" in call_args
        assert "Hello" in call_args
        # Should not have sender name separator
        assert "/" not in call_args


class TestEventSubscription:
    """Tests for event subscription functionality."""

    @pytest.mark.asyncio
    async def test_subscriber_registration(self, event_queue, mock_config_manager):
        """Test registering a subscriber (scheduler) to the event bus."""
        # Create multiple schedulers as subscribers
        scheduler1 = MagicMock()
        scheduler1.execute = AsyncMock()
        scheduler2 = MagicMock()
        scheduler2.execute = AsyncMock()

        # Create EventBus with multiple subscribers
        pipeline_mapping = {
            "conf-id-1": scheduler1,
            "conf-id-2": scheduler2,
        }
        event_bus = EventBus(
            event_queue=event_queue,
            pipeline_scheduler_mapping=pipeline_mapping,
            astrbot_config_mgr=mock_config_manager,
        )

        # Verify both subscribers are registered
        assert "conf-id-1" in event_bus.pipeline_scheduler_mapping
        assert "conf-id-2" in event_bus.pipeline_scheduler_mapping
        assert event_bus.pipeline_scheduler_mapping["conf-id-1"] == scheduler1
        assert event_bus.pipeline_scheduler_mapping["conf-id-2"] == scheduler2

    @pytest.mark.asyncio
    async def test_multiple_subscribers_receive_events(
        self, event_queue, mock_config_manager
    ):
        """Test that events are dispatched to the correct subscriber based on config."""
        processed = asyncio.Event()
        call_tracker = {"scheduler1": False, "scheduler2": False}
        mock_config_manager.get_conf_info.return_value = {
            "id": "conf-id-1",
            "name": "Test Config",
        }

        scheduler1 = MagicMock()
        scheduler1.execute = AsyncMock()

        async def execute_scheduler1(event):  # noqa: ARG001
            call_tracker["scheduler1"] = True
            processed.set()

        scheduler1.execute.side_effect = execute_scheduler1

        scheduler2 = MagicMock()
        scheduler2.execute = AsyncMock()

        async def execute_scheduler2(event):  # noqa: ARG001
            call_tracker["scheduler2"] = True

        scheduler2.execute.side_effect = execute_scheduler2

        pipeline_mapping = {
            "conf-id-1": scheduler1,
            "conf-id-2": scheduler2,
        }
        event_bus = EventBus(
            event_queue=event_queue,
            pipeline_scheduler_mapping=pipeline_mapping,
            astrbot_config_mgr=mock_config_manager,
        )

        mock_event = MagicMock()
        mock_event.unified_msg_origin = "platform:group:123"
        mock_event.get_platform_id.return_value = "platform"
        mock_event.get_platform_name.return_value = "Platform"
        mock_event.get_sender_name.return_value = "User"
        mock_event.get_sender_id.return_value = "user1"
        mock_event.get_message_outline.return_value = "Test"

        await event_queue.put(mock_event)

        task = asyncio.create_task(event_bus.dispatch())
        try:
            await asyncio.wait_for(processed.wait(), timeout=1.0)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        # Only scheduler1 should have been called (based on mock_config_manager default)
        assert call_tracker["scheduler1"] is True
        assert call_tracker["scheduler2"] is False

    @pytest.mark.asyncio
    async def test_unsubscribe_by_removing_scheduler(
        self, event_queue, mock_config_manager
    ):
        """Test that removing a scheduler effectively unsubscribes it."""
        scheduler = MagicMock()
        scheduler.execute = AsyncMock()

        pipeline_mapping = {"conf-id": scheduler}
        event_bus = EventBus(
            event_queue=event_queue,
            pipeline_scheduler_mapping=pipeline_mapping,
            astrbot_config_mgr=mock_config_manager,
        )

        # Verify scheduler is registered
        assert "conf-id" in event_bus.pipeline_scheduler_mapping

        # Remove the scheduler (unsubscribe)
        del event_bus.pipeline_scheduler_mapping["conf-id"]

        # Verify scheduler is no longer registered
        assert "conf-id" not in event_bus.pipeline_scheduler_mapping

    @pytest.mark.asyncio
    async def test_subscriber_exception_handling(
        self, event_queue, mock_config_manager
    ):
        """Test that exceptions in subscriber execution don't crash the event bus."""
        exception_raised = asyncio.Event()
        second_event_processed = asyncio.Event()
        mock_config_manager.get_conf_info.return_value = {
            "id": "conf-id-1",
            "name": "Test Config",
        }

        scheduler1 = MagicMock()
        scheduler1.execute = AsyncMock()

        async def execute_with_exception(event):  # noqa: ARG001
            exception_raised.set()
            raise RuntimeError("Subscriber error")

        scheduler1.execute.side_effect = execute_with_exception

        scheduler2 = MagicMock()
        scheduler2.execute = AsyncMock()

        async def execute_normal(event):  # noqa: ARG001
            second_event_processed.set()

        scheduler2.execute.side_effect = execute_normal

        pipeline_mapping = {
            "conf-id-1": scheduler1,
            "conf-id-2": scheduler2,
        }
        event_bus = EventBus(
            event_queue=event_queue,
            pipeline_scheduler_mapping=pipeline_mapping,
            astrbot_config_mgr=mock_config_manager,
        )

        # First event will cause exception
        mock_event1 = MagicMock()
        mock_event1.unified_msg_origin = "platform:group:1"
        mock_event1.get_platform_id.return_value = "platform"
        mock_event1.get_platform_name.return_value = "Platform"
        mock_event1.get_sender_name.return_value = "User"
        mock_event1.get_sender_id.return_value = "user1"
        mock_event1.get_message_outline.return_value = "Test"

        await event_queue.put(mock_event1)

        task = asyncio.create_task(event_bus.dispatch())
        try:
            await asyncio.wait_for(exception_raised.wait(), timeout=1.0)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        # Verify the scheduler was called (exception occurred but didn't crash)
        scheduler1.execute.assert_called_once()


class TestEventFiltering:
    """Tests for event filtering functionality."""

    @pytest.mark.asyncio
    async def test_filter_by_event_origin(self):
        """Test filtering events by their unified_msg_origin."""
        scheduler1 = MagicMock()
        scheduler1.execute = AsyncMock()
        scheduler2 = MagicMock()
        scheduler2.execute = AsyncMock()

        config_mgr = MagicMock()

        # Route different origins to different schedulers
        def get_conf_info(origin):
            if origin.startswith("telegram"):
                return {"id": "telegram-conf", "name": "Telegram Config"}
            elif origin.startswith("discord"):
                return {"id": "discord-conf", "name": "Discord Config"}
            return {"id": "default-conf", "name": "Default Config"}

        config_mgr.get_conf_info = MagicMock(side_effect=get_conf_info)

        pipeline_mapping = {
            "telegram-conf": scheduler1,
            "discord-conf": scheduler2,
        }
        event_queue = AsyncMock(spec=asyncio.Queue)
        event_bus = EventBus(
            event_queue=event_queue,
            pipeline_scheduler_mapping=pipeline_mapping,
            astrbot_config_mgr=config_mgr,
        )

        # Create Telegram event
        mock_event = MagicMock()
        mock_event.unified_msg_origin = "telegram:private:123"
        mock_event.get_platform_id.return_value = "telegram-instance"
        mock_event.get_platform_name.return_value = "Telegram"
        mock_event.get_sender_name.return_value = "TGUser"
        mock_event.get_sender_id.return_value = "tg123"
        mock_event.get_message_outline.return_value = "TG Message"

        event_queue.get.side_effect = [mock_event, asyncio.CancelledError]
        with pytest.raises(asyncio.CancelledError):
            await event_bus.dispatch()
        await asyncio.gather(*event_bus._pending_tasks)

        # Only telegram scheduler should be called, resolved from the origin
        config_mgr.get_conf_info.assert_called_once_with(mock_event.unified_msg_origin)
        scheduler1.execute.assert_awaited_once_with(mock_event)
        scheduler2.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_filter_by_message_content_type(
        self, event_queue, mock_config_manager
    ):
        """Test filtering based on message content (e.g., group vs private)."""
        processed = asyncio.Event()
        scheduler = MagicMock()
        scheduler.execute = AsyncMock()

        async def execute_and_signal(event):  # noqa: ARG001
            processed.set()

        scheduler.execute.side_effect = execute_and_signal

        pipeline_mapping = {"test-conf-id": scheduler}
        event_bus = EventBus(
            event_queue=event_queue,
            pipeline_scheduler_mapping=pipeline_mapping,
            astrbot_config_mgr=mock_config_manager,
        )

        # Create event with group message origin
        mock_event = MagicMock()
        mock_event.unified_msg_origin = "platform:group:456"
        mock_event.get_platform_id.return_value = "platform"
        mock_event.get_platform_name.return_value = "Platform"
        mock_event.get_sender_name.return_value = "GroupUser"
        mock_event.get_sender_id.return_value = "user456"
        mock_event.get_message_outline.return_value = "Group message"

        await event_queue.put(mock_event)

        task = asyncio.create_task(event_bus.dispatch())
        try:
            await asyncio.wait_for(processed.wait(), timeout=1.0)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        # Verify config was queried with correct origin
        mock_config_manager.get_conf_info.assert_called_once_with("platform:group:456")
        scheduler.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_combined_filter_conditions(self, event_queue):
        """Test filtering with combined conditions (platform + message type)."""
        scheduler_telegram_group = MagicMock()
        scheduler_telegram_group.execute = AsyncMock()
        scheduler_telegram_private = MagicMock()
        scheduler_telegram_private.execute = AsyncMock()
        scheduler_discord = MagicMock()
        scheduler_discord.execute = AsyncMock()

        config_mgr = MagicMock()

        def get_conf_info(origin):
            # Combined filtering based on platform and message type
            if origin.startswith("telegram:group"):
                return {"id": "tg-group-conf", "name": "Telegram Group"}
            elif origin.startswith("telegram:private"):
                return {"id": "tg-private-conf", "name": "Telegram Private"}
            elif origin.startswith("discord"):
                return {"id": "discord-conf", "name": "Discord"}
            return {"id": "unknown", "name": "Unknown"}

        config_mgr.get_conf_info = MagicMock(side_effect=get_conf_info)

        pipeline_mapping = {
            "tg-group-conf": scheduler_telegram_group,
            "tg-private-conf": scheduler_telegram_private,
            "discord-conf": scheduler_discord,
        }
        event_bus = EventBus(
            event_queue=event_queue,
            pipeline_scheduler_mapping=pipeline_mapping,
            astrbot_config_mgr=config_mgr,
        )

        processed = asyncio.Event()
        scheduler_telegram_group.execute.side_effect = lambda e: processed.set()  # noqa: ARG001

        # Create Telegram group event
        mock_event = MagicMock()
        mock_event.unified_msg_origin = "telegram:group:789"
        mock_event.get_platform_id.return_value = "telegram"
        mock_event.get_platform_name.return_value = "Telegram"
        mock_event.get_sender_name.return_value = "GroupUser"
        mock_event.get_sender_id.return_value = "user789"
        mock_event.get_message_outline.return_value = "Group msg"

        await event_queue.put(mock_event)

        task = asyncio.create_task(event_bus.dispatch())
        try:
            await asyncio.wait_for(processed.wait(), timeout=1.0)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        # Only telegram group scheduler should be called
        scheduler_telegram_group.execute.assert_called_once()
        scheduler_telegram_private.execute.assert_not_called()
        scheduler_discord.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_matching_filter_ignores_event(self, event_queue):
        """Test that events with no matching filter are ignored."""
        error_logged = asyncio.Event()

        scheduler = MagicMock()
        scheduler.execute = AsyncMock()

        config_mgr = MagicMock()
        # Return a config ID that doesn't exist in pipeline_mapping
        config_mgr.get_conf_info.return_value = {
            "id": "nonexistent-conf",
            "name": "Nonexistent",
        }

        pipeline_mapping = {"existing-conf": scheduler}
        event_bus = EventBus(
            event_queue=event_queue,
            pipeline_scheduler_mapping=pipeline_mapping,
            astrbot_config_mgr=config_mgr,
        )

        mock_event = MagicMock()
        mock_event.unified_msg_origin = "unknown:platform:123"
        mock_event.get_platform_id.return_value = "unknown"
        mock_event.get_platform_name.return_value = "Unknown"
        mock_event.get_sender_name.return_value = "User"
        mock_event.get_sender_id.return_value = "user123"
        mock_event.get_message_outline.return_value = "Test"

        await event_queue.put(mock_event)

        with patch("astrbot.core.event_bus.logger") as mock_logger:
            mock_logger.error.side_effect = lambda *args, **kwargs: error_logged.set()  # noqa: ARG001
            task = asyncio.create_task(event_bus.dispatch())
            try:
                await asyncio.wait_for(error_logged.wait(), timeout=1.0)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

            # Verify error was logged
            mock_logger.error.assert_called_once()
            assert "nonexistent-conf" in mock_logger.error.call_args[0][0]

        # Scheduler should not have been called
        scheduler.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_pipeline_mapping_filters_all(self, event_queue):
        """Test that empty pipeline mapping filters out all events."""
        error_logged = asyncio.Event()

        config_mgr = MagicMock()
        config_mgr.get_conf_info.return_value = {
            "id": "some-conf",
            "name": "Some Config",
        }

        pipeline_mapping = {}  # Empty mapping
        event_bus = EventBus(
            event_queue=event_queue,
            pipeline_scheduler_mapping=pipeline_mapping,
            astrbot_config_mgr=config_mgr,
        )

        mock_event = MagicMock()
        mock_event.unified_msg_origin = "platform:group:123"
        mock_event.get_platform_id.return_value = "platform"
        mock_event.get_platform_name.return_value = "Platform"
        mock_event.get_sender_name.return_value = "User"
        mock_event.get_sender_id.return_value = "user123"
        mock_event.get_message_outline.return_value = "Test"

        await event_queue.put(mock_event)

        with patch("astrbot.core.event_bus.logger") as mock_logger:
            mock_logger.error.side_effect = lambda *args, **kwargs: error_logged.set()  # noqa: ARG001
            task = asyncio.create_task(event_bus.dispatch())
            try:
                await asyncio.wait_for(error_logged.wait(), timeout=1.0)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

            # Verify error was logged for missing scheduler
            mock_logger.error.assert_called_once()


class TestEventBusBackpressure:
    @pytest.mark.asyncio
    async def test_dispatch_stops_draining_queue_when_concurrency_is_full(
        self,
        event_queue,
        mock_config_manager,
    ):
        started = asyncio.Event()
        release = asyncio.Event()

        scheduler = MagicMock()
        scheduler.execute = AsyncMock()

        async def execute_and_block(event):  # noqa: ARG001
            started.set()
            await release.wait()

        scheduler.execute.side_effect = execute_and_block

        event_bus = EventBus(
            event_queue=event_queue,
            pipeline_scheduler_mapping={"test-conf-id": scheduler},
            astrbot_config_mgr=mock_config_manager,
            max_concurrency=1,
        )

        events = []
        for idx in range(3):
            event = MagicMock()
            event.unified_msg_origin = f"platform:group:{idx}"
            event.get_platform_id.return_value = "platform"
            event.get_platform_name.return_value = "Platform"
            event.get_sender_name.return_value = f"User{idx}"
            event.get_sender_id.return_value = f"user{idx}"
            event.get_message_outline.return_value = f"Message {idx}"
            events.append(event)
            await event_queue.put(event)

        task = asyncio.create_task(event_bus.dispatch())
        try:
            await asyncio.wait_for(started.wait(), timeout=1.0)
            await asyncio.sleep(0.05)

            assert scheduler.execute.call_count == 1
            assert event_queue.qsize() == 1
        finally:
            release.set()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
