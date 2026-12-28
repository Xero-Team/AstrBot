import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.agent.btw import runtime_registry
from astrbot.core.agent.btw import work_loop as work_loop_module
from astrbot.core.agent.btw.conversation_report import compose_work_report
from astrbot.core.agent.btw.submission import work_event_for
from astrbot.core.agent.btw.types import WorkSessionStatus
from astrbot.core.agent.btw.work_loop import WorkLoop
from astrbot.core.agent.btw.work_sessions import WorkSessionManager
from astrbot.core.agent.conversation_loop import ConversationLoop
from astrbot.core.agent.llm_types import LLMResponse
from astrbot.core.agent.run_state import (
    ACK_DELIVERY_RECEIPT_EXTRA,
    ACK_HISTORY_PROJECTION_EXTRA,
)
from astrbot.core.assistant_history import (
    AssistantHistoryCommitter,
    build_pending_assistant_history,
)
from astrbot.core.message.message_event_result import (
    MessageChain,
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal
from astrbot.core.pipeline.process_stage.method.agent_sub_stages.third_party import (
    ThirdPartyAgentSubStage,
)
from astrbot.core.pipeline.respond.stage import RespondStage
from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.pipeline.stage import Stage
from astrbot.core.platform.send_result import PlatformSendResult
from astrbot.core.utils import trace
from astrbot.core.utils.active_event_registry import ActiveEventRegistry
from astrbot.core.webchat.emitter import emit_webchat_response
from astrbot.core.webchat.queue_manager import WebChatQueueManager
from astrbot.core.webchat.run_coordinator import WebChatRunCoordinator
from tests.unit.agent_sub_stage_support import (
    FakeThirdPartyRunner,
    ThirdPartyResponseExecutor,
)

PROFILE_ID = "profile-1"


class WorkEvent:
    requires_empty_completion = True

    def __init__(self, run, queues, attachments):
        self.message_id = run.request_id
        self.unified_msg_origin = "webchat:FriendMessage:shared"
        self.message_str = "run work"
        self.queues = queues
        self.attachments = attachments
        self.resource = SimpleNamespace(config_id=PROFILE_ID)
        self.extras = {}
        self.result = None
        self.cleaned = 0
        self.stage_trace = []
        self.trace = MagicMock()
        self._execution_active = False
        self._stopped = False

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key, value):
        self.extras[key] = value

    def set_result(self, result):
        self.result = result

    def get_result(self):
        return self.result

    def is_stopped(self):
        return self._stopped

    def stop_event(self):
        self._stopped = True

    def clear_result(self):
        self.result = None

    def get_platform_id(self):
        return "webchat"

    def get_platform_name(self):
        return "webchat"

    def get_message_outline(self):
        return self.message_str

    def cleanup_temporary_local_files(self):
        self.cleaned += 1

    async def send(self, message):
        return await emit_webchat_response(
            self.queues, self.message_id, message, attachments_dir=self.attachments
        )


class BlockingExecutor:
    def __init__(self):
        self.started = {}
        self.release = {}

    async def process(self, event):
        self.started[event.message_id].set()
        await self.release[event.message_id].wait()
        await event.send(MessageChain(type="agent_stats").message('{"calls": 1}'))
        event.set_result(MessageEventResult().message("finished " + event.message_id))
        yield


class SubmitStage(Stage):
    def __init__(self, work):
        self.work = work

    async def initialize(self, ctx):
        pass

    def configure_detached_work(self, **kwargs):
        self.work.configure_detached_execution(**kwargs)

    async def process(self, event):
        async for progress in self.work.submit(event):
            yield progress

    async def close(self):
        await self.work.close()


class DecorateStage(ResultDecorateStage):
    async def initialize(self, ctx):
        pass

    async def process(self, event):
        if event.result is None:
            return
        event.stage_trace.append("decorate-before")
        yield
        event.stage_trace.append("decorate-after")


class SendStage(Stage):
    async def initialize(self, ctx):
        pass

    async def process(self, event):
        if event.result is None:
            return
        event.stage_trace.append("send")
        await event.send(event.result)
        event.result = None


class StopAfterAcknowledgementStage(Stage):
    """Stops the event once the acknowledgement has reached the platform."""

    async def initialize(self, ctx):
        pass

    async def process(self, event):
        if event.result is not None:
            return
        event.stage_trace.append("stop")
        event.stop_event()


async def setup_work(
    tmp_path,
    *,
    stop_after_acknowledgement: bool = False,
    max_concurrent=2,
    requests=("first", "second"),
):
    queues = WebChatQueueManager()
    coordinator = WebChatRunCoordinator(queues)
    executor = BlockingExecutor()
    sessions = WorkSessionManager()
    work = WorkLoop(executor, sessions, max_concurrent=max_concurrent)
    ctx = SimpleNamespace(
        execution_context=SimpleNamespace(
            active_event_registry=ActiveEventRegistry(),
            background_tasks=set(),
        )
    )
    scheduler = PipelineScheduler(ctx)
    stage_classes = [lambda: SubmitStage(work), DecorateStage, SendStage]
    if stop_after_acknowledgement:
        stage_classes.append(StopAfterAcknowledgementStage)
    scheduler.stage_classes = stage_classes
    await scheduler.initialize()
    events = []
    for request_id in requests:
        run = coordinator.create_run(
            session_id="shared", username="test", request_id=request_id
        )
        executor.started[request_id] = asyncio.Event()
        executor.release[request_id] = asyncio.Event()
        events.append(WorkEvent(run, queues, tmp_path))
    return scheduler, work, executor, queues, events


@pytest.mark.asyncio
async def test_background_webchat_keeps_each_request_until_its_final_result(tmp_path):
    scheduler, work, executor, queues, events = await setup_work(tmp_path)
    first, second = events
    try:
        await scheduler.execute(first)
        await scheduler.execute(second)
        await asyncio.wait_for(executor.started["first"].wait(), timeout=1)
        assert not executor.started["second"].is_set()
        for event in events:
            ack = queues.back_queues[event.message_id].get_nowait()
            assert ack["type"] == "plain"
            assert ack["message_id"] == event.message_id
            assert queues.back_queues[event.message_id].empty()
            assert event.cleaned == 0

        executor.release["first"].set()
        first_task = next(t for t, (event, _) in work._tasks.items() if event is first)
        await asyncio.wait_for(first_task, timeout=1)
        await asyncio.wait_for(executor.started["second"].wait(), timeout=1)
        messages = [queues.back_queues["first"].get_nowait() for _ in range(3)]
        assert [message["type"] for message in messages] == ["plain", "plain", "end"]
        assert messages[0]["chain_type"] == "agent_stats"
        assert messages[1]["data"] == "finished first"
        assert {message["message_id"] for message in messages} == {"first"}
        assert queues.back_queues["second"].empty()
        assert first.cleaned == 1 and second.cleaned == 0
        assert first.stage_trace == ["decorate-before", "send", "decorate-after"] * 2
        await scheduler.finalize_detached_event(first)
        assert first.cleaned == 1
    finally:
        await scheduler.close()
    assert second.cleaned == 1
    assert queues.back_queues["second"].get_nowait()["type"] == "end"


@pytest.mark.asyncio
async def test_other_origins_can_run_while_same_origin_waits_for_its_turn(tmp_path):
    scheduler, work, executor, _, events = await setup_work(
        tmp_path, requests=("a1", "a2", "b1")
    )
    events[2].unified_msg_origin = "webchat:FriendMessage:other"
    try:
        for event in events:
            await scheduler.execute(event)
        await asyncio.wait_for(executor.started["b1"].wait(), timeout=1)
        assert executor.started["a1"].is_set()
        assert not executor.started["a2"].is_set()
        waiting = await work.sessions.get_by_id(
            events[1].get_extra("btw_work_session_id")
        )
        assert waiting.status is WorkSessionStatus.PENDING
        executor.release["a1"].set()
        await asyncio.wait_for(executor.started["a2"].wait(), timeout=1)
        assert waiting.status is WorkSessionStatus.RUNNING
    finally:
        await scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [True, False])
async def test_platform_stop_drains_work_even_before_executor_start(tmp_path, queued):
    scheduler, work, executor, queues, (first, other) = await setup_work(
        tmp_path, max_concurrent=1
    )
    registry = scheduler.ctx.execution_context.active_event_registry
    other.unified_msg_origin = "other:FriendMessage:shared"
    try:
        if queued:
            await scheduler.execute(first)
            await asyncio.wait_for(executor.started["first"].wait(), timeout=1)
        await scheduler.execute(other)
        if queued:
            await asyncio.sleep(0)
        await asyncio.wait_for(registry.stop_platform("other"), timeout=1)
        session = await work.sessions.get_for_origin(other.unified_msg_origin)
        assert session.status is WorkSessionStatus.CANCELLED
        assert not executor.started["second"].is_set()
        assert other.cleaned == 1
        assert other.unified_msg_origin not in registry._events
        assert other.unified_msg_origin not in registry._background_tasks
        assert first.cleaned == 0
        assert [
            queues.back_queues["second"].get_nowait()["type"] for _ in range(2)
        ] == ["plain", "end"]
    finally:
        await scheduler.close()
    assert other.cleaned == 1


@pytest.mark.asyncio
async def test_agent_stop_withdraws_a_waiter_without_releasing_its_predecessor(
    tmp_path,
):
    scheduler, work, executor, _, (first, second) = await setup_work(tmp_path)
    registry = scheduler.ctx.execution_context.active_event_registry
    try:
        await scheduler.execute(first)
        await scheduler.execute(second)
        await asyncio.wait_for(executor.started["first"].wait(), timeout=1)
        waiting = next(t for t, (event, _) in work._tasks.items() if event is second)
        registry.request_agent_stop_all(second.unified_msg_origin, exclude=first)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiting, timeout=1)
        session = await work.sessions.get_for_origin(second.unified_msg_origin)
        assert session.status is WorkSessionStatus.CANCELLED
        assert not executor.started["second"].is_set()
        assert (first.cleaned, second.cleaned) == (0, 1)
    finally:
        await scheduler.close()


@pytest.fixture
def request_trace(monkeypatch):
    monkeypatch.setattr(trace, "_config", {"trace": {"enable": True}})
    store = MagicMock()
    store.append.return_value = True
    monkeypatch.setattr(trace, "get_trace_store", lambda _config: store)
    monkeypatch.setattr(trace, "_get_log_broker", lambda: None)
    return trace.TraceSpan("request")


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_detached_trace_records_work_after_acknowledgement_ends(
    tmp_path, request_trace, failed
):
    from astrbot.core.agent.btw.types import WORK_FAILED_EXTRA

    scheduler, work, executor, _, (event, _) = await setup_work(tmp_path)
    event.trace = request_trace
    try:
        await scheduler.execute(event)
        assert request_trace._finished
        await asyncio.wait_for(executor.started["first"].wait(), timeout=1)
        assert event.trace is event.span and event.trace is not request_trace
        assert not event.trace._finished
        before = event.trace._events
        event.trace.record("coding_agent_event", summary="working")
        assert event.trace._events == before + 1
        attrs = event.trace._summary["attributes"]
        assert attrs["astrbot.parent_trace_id"] == request_trace.trace_id
        assert attrs["astrbot.work_session_id"] == event.get_extra(
            "btw_work_session_id"
        )
        event.set_extra(WORK_FAILED_EXTRA, failed)
        executor.release["first"].set()
        await asyncio.wait_for(next(iter(work._tasks)), timeout=1)
        assert event.trace._finished
        assert event.trace._summary["has_errors"] is failed
        assert event.trace._root.attributes["astrbot.work_status"] == (
            "failed" if failed else "completed"
        )
    finally:
        await scheduler.close()


@pytest.mark.asyncio
async def test_closing_scheduler_cleans_work_cancelled_before_it_starts(tmp_path):
    scheduler, work, _, queues, events = await setup_work(tmp_path)
    event = events[0]
    await scheduler.execute(event)
    await scheduler.close()
    session = await work.sessions.get_for_origin(event.unified_msg_origin)
    assert session.status is WorkSessionStatus.CANCELLED
    assert event.cleaned == 1
    assert not scheduler.ctx.execution_context.active_event_registry._events
    assert [
        queues.back_queues[event.message_id].get_nowait()["type"] for _ in range(2)
    ] == ["plain", "end"]


@pytest.mark.asyncio
async def test_finalizer_releases_resources_even_when_completion_delivery_fails(
    tmp_path,
):
    scheduler, _, _, _, events = await setup_work(tmp_path)
    event = events[0]
    scheduler.ctx.execution_context.active_event_registry.register(event)

    async def fail(message):
        raise OSError("delivery unavailable")

    event.send = fail
    with pytest.raises(OSError, match="delivery unavailable"):
        await scheduler.finalize_detached_event(event)
    assert event.cleaned == 1
    assert not scheduler.ctx.execution_context.active_event_registry._events


@pytest.mark.asyncio
async def test_finalizer_defers_temp_cleanup_while_background_task_is_running(
    tmp_path,
):
    scheduler, _, _, _, events = await setup_work(tmp_path)
    event = events[0]
    registry = scheduler.ctx.execution_context.active_event_registry
    registry.register(event)
    release = asyncio.Event()
    task = asyncio.create_task(release.wait())
    registry.register_background_task(event, task)
    try:
        await scheduler.finalize_detached_event(event)
        assert event.cleaned == 0
        assert event in registry._pending_temp_cleanup
        release.set()
        await task
        await asyncio.sleep(0)
        assert event.cleaned == 1
        assert event not in registry._pending_temp_cleanup
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_work_delivery_failure_marks_failed_and_finishes_the_request(tmp_path):
    scheduler, work, executor, _, events = await setup_work(tmp_path)
    event = events[0]
    await scheduler.execute(event)
    await asyncio.wait_for(executor.started[event.message_id].wait(), timeout=1)

    async def fail_delivery(event):
        raise OSError("cannot deliver")

    work._result_dispatcher = fail_delivery
    task = next(iter(work._tasks))
    executor.release[event.message_id].set()
    task_result = await task
    assert task_result is None
    session = await work.sessions.get_for_origin(event.unified_msg_origin)
    assert session.status is WorkSessionStatus.FAILED
    assert session.error == "Work task failed."
    assert event.cleaned == 1


@pytest.mark.asyncio
async def test_close_during_acknowledgement_prevents_late_background_submission(
    tmp_path,
):
    scheduler, work, _, _, events = await setup_work(tmp_path)
    event = events[0]
    admission = work.submit(event)
    await anext(admission)
    await work.close()
    assert [item async for item in admission] == []
    assert not work._tasks
    assert not event.get_extra("btw_detached_work")
    session = await work.sessions.get_for_origin(event.unified_msg_origin)
    assert session.status is WorkSessionStatus.CANCELLED


@pytest.mark.asyncio
async def test_closed_work_rejects_submission_without_creating_a_session(tmp_path):
    scheduler, work, _, _, events = await setup_work(tmp_path)
    await work.close()
    await scheduler.execute(events[0])
    assert await work.sessions.get_for_origin(events[0].unified_msg_origin) is None
    assert not work._tasks


@pytest.mark.asyncio
async def test_interrupted_acknowledgement_leaves_no_queued_work(tmp_path):
    """A stop between the acknowledgement and the hand-off must not strand work.

    The scheduler drops the submission generator the moment a later stage stops
    the event, so the acknowledgement is delivered while nothing owns the
    background run yet.
    """
    scheduler, work, _, queues, events = await setup_work(
        tmp_path, stop_after_acknowledgement=True
    )
    event = events[0]
    runtime_registry.register(PROFILE_ID, work.sessions)
    try:
        await scheduler.execute(event)
    finally:
        runtime_registry.unregister(PROFILE_ID, work.sessions)
        await scheduler.close()

    assert event.get_extra("btw_detached_work") is None
    assert queues.back_queues[event.message_id].get_nowait()["type"] == "plain"
    session = await work.sessions.get_for_origin(event.unified_msg_origin)
    assert session is not None
    assert session.status is WorkSessionStatus.CANCELLED
    assert not work._tasks
    assert event.cleaned == 1


class ReceiptWorkEvent:
    """A work event whose platform answers every send with a real result."""

    requires_empty_completion = False

    def __init__(self, run, send_results):
        self.message_id = run.request_id
        self.unified_msg_origin = "webchat:FriendMessage:shared"
        self.message_str = "run work"
        self.resource = SimpleNamespace(config_id=PROFILE_ID)
        self.extras = {}
        self.result = None
        self.cleaned = 0
        self.stage_trace = []
        self.trace = MagicMock()
        self._execution_active = False
        self.plugins_name = []
        self.send_streaming = AsyncMock()
        self.stop_typing = AsyncMock()
        self._send_results = iter(send_results)

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key, value):
        self.extras[key] = value

    def get_result(self):
        return self.result

    def set_result(self, result):
        self.result = result

    def clear_result(self):
        self.result = None

    def is_stopped(self):
        return False

    def cleanup_temporary_local_files(self):
        self.cleaned += 1

    def get_platform_id(self):
        return "test"

    def get_platform_name(self):
        return "test"

    def get_sender_name(self):
        return "tester"

    def get_sender_id(self):
        return "user"

    def _outline_chain(self, _chain):
        return "test"

    async def send(self, _chain):
        """Answer with the next scripted platform result."""
        result = next(self._send_results)
        if isinstance(result, BaseException):
            raise result
        return result


class WorkResultExecutor:
    """One work run that publishes a result and finishes."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def process(self, event):
        self.started.set()
        await self.release.wait()
        event.set_result(MessageEventResult().message("work result"))
        yield


class ReceiptRespondStage(RespondStage):
    """The real respond stage bound to an isolated test runtime."""

    async def initialize(self, ctx):
        self.ctx = ctx
        self.config = {"provider_settings": {}}
        self.platform_settings = {"path_mapping": []}
        self.enable_seg = False


def _accepted() -> PlatformSendResult:
    return PlatformSendResult(
        platform_id="test",
        success=True,
        target="target",
        message_count=1,
        message_id="accepted-1",
    )


def _rejected() -> PlatformSendResult:
    return PlatformSendResult(
        platform_id="test",
        success=False,
        target="target",
        message_count=1,
        error_message="adapter rejected the final result",
    )


async def setup_receipt_work(executor, send_results, *, max_concurrent=2):
    """Wire a real scheduler and respond stage around one work submission."""
    sessions = WorkSessionManager()
    work = WorkLoop(executor, sessions, max_concurrent=max_concurrent)
    ctx = SimpleNamespace(
        astrbot_config={},
        file_token_service=MagicMock(),
        handlers=SimpleNamespace(get_handlers_by_event_type=lambda *_a, **_k: []),
        plugins=SimpleNamespace(),
        execution_context=SimpleNamespace(
            active_event_registry=ActiveEventRegistry(),
            background_tasks=set(),
            persist_accepted_group_response=AsyncMock(),
        ),
    )
    scheduler = PipelineScheduler(ctx)
    scheduler.stage_classes = [
        lambda: SubmitStage(work),
        DecorateStage,
        ReceiptRespondStage,
    ]
    await scheduler.initialize()
    run = WebChatRunCoordinator(WebChatQueueManager()).create_run(
        session_id="shared", username="test", request_id="first"
    )
    return scheduler, work, ReceiptWorkEvent(run, send_results)


async def _run_receipt_work(scheduler, work, executor, event):
    await scheduler.execute(event)
    await asyncio.wait_for(executor.started.wait(), timeout=1)
    executor.release.set()
    task = next(task for task, (owner, _) in work._tasks.items() if owner is event)
    await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_cancelled_work_does_not_inherit_the_acknowledgement_receipt(
    request_trace,
):
    executor = WorkResultExecutor()
    scheduler, work, event = await setup_receipt_work(executor, [_accepted()])
    event.trace = request_trace
    try:
        await scheduler.execute(event)
        await asyncio.wait_for(executor.started.wait(), timeout=1)
        task = next(iter(work._tasks))
        registry = scheduler.ctx.execution_context.active_event_registry
        registry.request_agent_stop_all(event.unified_msg_origin)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
        assert event.trace is not request_trace
        assert event.trace._root.attributes["astrbot.work_status"] == "cancelled"
        assert "astrbot.delivery_status" not in event.trace._root.attributes
        assert event.get_extra("delivery_receipt") is None
        assert event.get_extra("history_projection") is None
    finally:
        await scheduler.close()


@pytest.mark.asyncio
async def test_rejected_result_delivery_marks_the_work_failed():
    """The platform refused the final result after accepting the ack."""
    executor = WorkResultExecutor()
    scheduler, work, event = await setup_receipt_work(
        executor, [_accepted(), _rejected()]
    )
    try:
        await _run_receipt_work(scheduler, work, executor, event)
    finally:
        await scheduler.close()

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "failed"
    session = await work.sessions.get_for_origin(event.unified_msg_origin)
    assert session is not None
    assert session.status is WorkSessionStatus.FAILED
    assert session.error == "Work result was not delivered."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "report", "receipt_status", "work_status"),
    [
        (True, True, "accepted", WorkSessionStatus.COMPLETED),
        (True, False, "partial", WorkSessionStatus.UNCONFIRMED),
        (False, True, "partial", WorkSessionStatus.UNCONFIRMED),
        (False, False, "failed", WorkSessionStatus.FAILED),
    ],
)
async def test_streamed_tool_work_projects_only_accepted_chunks(
    body, report, receipt_status, work_status
):
    async def parts():
        yield MessageChain().message("body")

    async def process(event):
        event.set_result(
            MessageEventResult()
            .set_result_content_type(ResultContentType.STREAMING_RESULT)
            .set_async_stream(parts())
        )
        yield

    runtime = SimpleNamespace(
        send_message=AsyncMock(
            side_effect=[_accepted() if ok else _rejected() for ok in (body, report)]
        ),
        active_event_registry=ActiveEventRegistry(),
        background_tasks=set(),
    )
    ctx = SimpleNamespace(
        execution_context=runtime, astrbot_config={}, file_token_service=MagicMock()
    )
    request = SimpleNamespace(unified_msg_origin="test:FriendMessage:shared")
    event = work_event_for(runtime, request, "task")
    event.set_extra("locale", "en-US")
    event._schedule_metric = MagicMock()
    runtime.active_event_registry.register(event)
    respond = ReceiptRespondStage()
    await respond.initialize(ctx)
    owner = ConversationLoop(SimpleNamespace(process=process))
    owner.work_loop = WorkLoop(owner.agent_request, owner.work_sessions)
    owner.configure_detached_work(
        background_tasks=runtime.background_tasks,
        result_dispatcher=respond.process,
        event_finalizer=PipelineScheduler(ctx).finalize_detached_event,
    )
    try:
        session = await owner.work_loop.schedule(event)
        await asyncio.wait_for(asyncio.gather(*runtime.background_tasks), timeout=5)
    finally:
        await owner.close()
    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == receipt_status
    assert session.status is work_status
    assert len(receipt.attempts) == runtime.send_message.await_count == 2
    expected = ("body" if body else "") + (
        "\n\n✅ Work task completed." if report else ""
    )
    assert receipt.history_text == expected
    projection = event.get_extra("history_projection")
    assert (projection.text if projection else "") == expected.strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted_body", [True, False])
async def test_partial_delivery_retains_the_accepted_fragment_only(accepted_body):
    executor = WorkResultExecutor()
    fragments = (
        [_accepted(), _rejected()] if accepted_body else [_rejected(), _accepted()]
    )
    scheduler, work, event = await setup_receipt_work(
        executor, [_accepted(), *fragments]
    )
    respond = scheduler.stages[-1]
    respond.enable_seg = True
    respond.only_llm_result = False
    respond.interval_method = "random"
    respond.interval = (0, 0)

    async def report(event, session_id):
        compose_work_report(event, await work.sessions.get_by_id(session_id), "en-US")
        await scheduler.deliver_detached_result(event)

    work._result_reporter = report
    try:
        await _run_receipt_work(scheduler, work, executor, event)
    finally:
        await scheduler.close()
    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "partial"
    assert len(receipt.accepted_attempts) == 1
    assert ("work result" in receipt.history_text) is accepted_body
    assert ("Work task completed." in receipt.history_text) is not accepted_body
    session = await work.sessions.get_for_origin(event.unified_msg_origin)
    assert session.status is WorkSessionStatus.UNCONFIRMED
    assert session.error == "Work result was only partially delivered."


@pytest.mark.asyncio
async def test_unconfirmed_result_delivery_is_not_reported_as_completed():
    """A send that raised proves neither delivery nor its absence."""
    executor = WorkResultExecutor()
    scheduler, work, event = await setup_receipt_work(
        executor, [_accepted(), OSError("delivery unavailable")]
    )
    try:
        await _run_receipt_work(scheduler, work, executor, event)
    finally:
        await scheduler.close()

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "unknown"
    session = await work.sessions.get_for_origin(event.unified_msg_origin)
    assert session is not None
    assert session.status is WorkSessionStatus.UNCONFIRMED


class StoppingThirdPartyRunner(FakeThirdPartyRunner):
    """A third-party runner whose stream is stopped part-way through."""

    def __init__(self, chunks, stop) -> None:
        super().__init__(responses=chunks, final_resp=None)
        self.chunks = chunks
        self.stop = stop
        self.consumed = 0

    async def step_until_done(self, max_step: int = 30):
        del max_step
        for index, chunk in enumerate(self.chunks):
            if index == 1:
                # The user's stop lands while the runner is still streaming.
                self.stop()
            self.consumed += 1
            yield chunk


def _third_party_chunk(text: str, kind: str = "llm_result"):
    return SimpleNamespace(type=kind, data={"chain": MessageChain().message(text)})


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("failure", ["chunk", "terminal", "both"])
@pytest.mark.parametrize("report", [True, False])
async def test_third_party_work_fails_the_webchat_run_once(
    tmp_path, streaming, failure, report
):
    chunks = [_third_party_chunk("partial", "streaming_delta")]
    if failure != "terminal":
        chunks.append(_third_party_chunk("provider detail", "err"))
    runner = FakeThirdPartyRunner(
        chunks,
        final_resp=LLMResponse(
            role="assistant" if failure == "chunk" else "err",
            result_chain=MessageChain().message("final detail"),
        ),
    )
    queues = WebChatQueueManager()
    coordinator = WebChatRunCoordinator(queues)
    async with coordinator.open_run(session_id="shared", username="test") as run:
        event = WorkEvent(run, queues, tmp_path)
        event.set_extra("btw_detached_work", True)
        event.set_extra("btw_loop", "work")
        stage = ThirdPartyAgentSubStage()
        if streaming:
            execution = stage._handle_streaming_response(
                runner=runner,
                event=event,
                custom_error_message="safe reply",
                close_runner_once=runner.close,
                mark_stream_consumed=MagicMock(),
            )
        else:
            execution = stage._handle_non_streaming_response(
                runner=runner,
                event=event,
                stream_to_general=False,
                custom_error_message="safe reply",
            )
        async for _ in execution:
            if event.result is None:
                continue
            if report:
                compose_work_report(event, None, "en-US")
            if streaming:
                async for chunk in event.result.async_stream:
                    await event.send(chunk)
            else:
                await event.send(event.result)
        await event.send(None)
        records = []
        while not run.back_queue.empty():
            records.append(await coordinator.next_result(run))
        assert [r["type"] for r in records] == (
            ["plain", "error", "end"] if streaming else ["error", "end"]
        )
        if streaming:
            assert records[0]["data"] == "partial"
        assert records[-2]["data"] == {
            "code": "provider_error",
            "message": "safe reply",
        }
        assert run.status == "failed"


def _work_event(tmp_path, request_id: str = "first"):
    run = WebChatRunCoordinator(WebChatQueueManager()).create_run(
        session_id="shared", username="test", request_id=request_id
    )
    return WorkEvent(run, WebChatQueueManager(), tmp_path)


def _stoppable_work(runner, registry):
    """Wire a work loop whose detached run finalizes through the scheduler."""
    work = WorkLoop(ThirdPartyResponseExecutor(runner), WorkSessionManager())
    dispatcher = AsyncMock()
    execution_context = SimpleNamespace(
        active_event_registry=registry,
        background_tasks=set(),
    )
    scheduler = PipelineScheduler(SimpleNamespace(execution_context=execution_context))
    work.configure_detached_execution(
        background_tasks=execution_context.background_tasks,
        result_dispatcher=dispatcher,
        event_finalizer=scheduler.finalize_detached_event,
    )
    return work, dispatcher


@pytest.mark.asyncio
async def test_stopped_third_party_work_stops_consuming_its_stream(tmp_path):
    """A stop must end the local wait instead of draining the whole runner."""
    registry = ActiveEventRegistry()
    event = _work_event(tmp_path)
    registry.register(event)
    chunks = [_third_party_chunk(text) for text in ("one", "two", "three")]
    runner = StoppingThirdPartyRunner(
        chunks, lambda: registry.stop_all(event.unified_msg_origin)
    )
    work, dispatcher = _stoppable_work(runner, registry)

    session = await work.schedule(event)
    await asyncio.wait_for(next(iter(work._tasks)), timeout=5)

    # The stop arrives as the second response is pulled, so the third is never
    # consumed and nothing from the aborted runner is delivered.
    assert runner.consumed < len(chunks)
    dispatcher.assert_not_awaited()
    assert event.result is None
    assert session.status is WorkSessionStatus.CANCELLED
    assert event.cleaned == 1
    assert not registry._events


@pytest.mark.asyncio
async def test_stopped_work_delivers_no_further_results(tmp_path):
    """A stream that kept producing must not keep being delivered."""
    registry = ActiveEventRegistry()
    event = _work_event(tmp_path)
    registry.register(event)
    chunks = [
        _third_party_chunk(text, "streaming_delta") for text in ("one", "two", "three")
    ]
    runner = FakeThirdPartyRunner(responses=chunks, final_resp=None)
    work, dispatcher = _stoppable_work(runner, registry)

    async def stop_on_first_delivery(_event):
        registry.stop_all(event.unified_msg_origin)

    dispatcher.side_effect = stop_on_first_delivery

    session = await work.schedule(event)
    await asyncio.wait_for(next(iter(work._tasks)), timeout=5)

    assert dispatcher.await_count == 1
    assert session.status is WorkSessionStatus.CANCELLED
    assert event.cleaned == 1
    assert not registry._events


class StopBetweenChunksExecutor:
    """A local work run whose event is stopped while it is still producing."""

    def __init__(self) -> None:
        self.yielded = 0

    async def process(self, event):
        self.yielded += 1
        yield "first"
        event.stop_event()
        self.yielded += 1
        yield "second"


class _StopMidRunExecutor:
    """A local work run stopped mid-flight by the agent stop request.

    ``/task stop`` for a local Agent goes through ``request_agent_stop_all``,
    which sets the extra and never touches the event's own stop flag.
    """

    async def process(self, event):
        yield None
        event.set_extra("agent_stop_requested", True)
        yield None


@pytest.mark.asyncio
async def test_stopped_run_never_delivers_the_chunks_after_the_stop(tmp_path):
    """A local run keeps yielding; delivery must stop at the stop flag."""
    event = _work_event(tmp_path)
    executor = StopBetweenChunksExecutor()
    dispatcher = AsyncMock()
    work = WorkLoop(executor, WorkSessionManager())
    work.configure_detached_execution(
        background_tasks=set(),
        result_dispatcher=dispatcher,
        event_finalizer=AsyncMock(),
    )

    session = await work.schedule(event)
    await asyncio.wait_for(next(iter(work._tasks)), timeout=5)

    assert executor.yielded == 2
    assert dispatcher.await_count == 1
    assert session.status is WorkSessionStatus.CANCELLED


class GatedExecutor:
    """A work executor that runs one item at a time."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.release = asyncio.Event()

    async def process(self, event):
        self.started.append(event.message_id)
        await self.release.wait()
        event.set_result(MessageEventResult().message("done"))
        yield


@pytest.mark.asyncio
async def test_queued_work_never_starts_once_its_request_is_stopped(tmp_path):
    """A stop withdraws a task that is still waiting its turn."""
    registry = ActiveEventRegistry()
    executor = GatedExecutor()
    work = WorkLoop(executor, WorkSessionManager(), max_concurrent=1)
    work.configure_detached_execution(
        background_tasks=set(),
        result_dispatcher=AsyncMock(),
        event_finalizer=AsyncMock(),
    )
    running = _work_event(tmp_path, "running")
    queued = _work_event(tmp_path, "queued")
    registry.register(running)
    registry.register(queued)

    await work.schedule(running)
    queued_session = await work.schedule(queued)
    await asyncio.sleep(0)
    assert queued_session.status is WorkSessionStatus.PENDING

    registry.stop_all(queued.unified_msg_origin, exclude=running)
    tasks = list(work._tasks)
    executor.release.set()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)

    assert executor.started == ["running"]
    assert queued_session.status is WorkSessionStatus.CANCELLED


@pytest.mark.asyncio
async def test_stopped_third_party_work_stops_on_the_agent_stop_request(tmp_path):
    """``/task stop`` on a third-party run sets the agent stop, not the flag.

    ``request_agent_stop_all`` is what the command uses for a third-party
    runner, and it never calls ``stop_event``.  A stop that only reads the
    event's own flag keeps draining the runner and finishes as ``failed``.
    """
    registry = ActiveEventRegistry()
    event = _work_event(tmp_path)
    registry.register(event)
    chunks = [_third_party_chunk(text) for text in ("one", "two", "three")]
    runner = StoppingThirdPartyRunner(
        chunks, lambda: registry.request_agent_stop_all(event.unified_msg_origin)
    )
    work, dispatcher = _stoppable_work(runner, registry)

    session = await work.schedule(event)
    await asyncio.wait_for(next(iter(work._tasks)), timeout=5)

    assert runner.consumed < len(chunks)
    dispatcher.assert_not_awaited()
    assert event.result is None
    assert session.status is WorkSessionStatus.CANCELLED
    assert event.cleaned == 1
    assert not registry._events


@pytest.mark.asyncio
async def test_stopped_local_work_is_cancelled_not_completed(tmp_path):
    """An admitted stop request must not read as a finished local run.

    A local non-streaming run consumes every response and yields progress, so
    the terminal status is the only place the stop can show up.  Reading only
    ``is_stopped`` reports it as ``completed``.
    """
    event = _work_event(tmp_path)
    sessions = WorkSessionManager()
    work = WorkLoop(_StopMidRunExecutor(), sessions)

    output = [item async for item in work.process(event)]

    assert output == [None, None]
    session = await sessions.get_for_origin(event.unified_msg_origin)
    assert session is not None
    assert session.status is WorkSessionStatus.CANCELLED


@pytest.mark.asyncio
async def test_close_interrupts_a_finalizer_stuck_after_cancellation(tmp_path):
    """A task already unwinding can still be stopped when the profile closes."""
    event = _work_event(tmp_path)
    started = asyncio.Event()
    finalizer_started = asyncio.Event()

    class WaitingExecutor:
        async def process(self, event):
            del event
            started.set()
            await asyncio.Event().wait()
            if False:  # noqa: SIM223 -- keeps this an async generator
                yield

    async def stuck_finalizer(_event):
        finalizer_started.set()
        await asyncio.Event().wait()

    work = WorkLoop(WaitingExecutor(), WorkSessionManager())
    work.configure_detached_execution(
        background_tasks=set(),
        result_dispatcher=AsyncMock(),
        event_finalizer=stuck_finalizer,
    )
    await work.schedule(event)
    await asyncio.wait_for(started.wait(), timeout=1)
    task = next(iter(work._tasks))
    task.cancel()
    await asyncio.wait_for(finalizer_started.wait(), timeout=1)
    assert task.cancelling()

    await asyncio.wait_for(work.close(), timeout=1)
    assert task.done()


@pytest.mark.asyncio
async def test_failed_finalizer_still_finishes_the_work_trace(tmp_path, request_trace):
    event = _work_event(tmp_path)

    class ResultExecutor:
        async def process(self, event):
            event.set_result(MessageEventResult().message("done"))
            yield

    async def failing_finalizer(_event):
        raise OSError("cleanup failed")

    work = WorkLoop(ResultExecutor(), WorkSessionManager())
    work.configure_detached_execution(
        background_tasks=set(),
        result_dispatcher=AsyncMock(),
        event_finalizer=failing_finalizer,
    )
    await work.schedule(event)
    task = next(iter(work._tasks))
    with pytest.raises(OSError, match="cleanup failed"):
        await asyncio.wait_for(task, timeout=5)

    assert event.trace._finished
    assert event.trace._root.attributes["astrbot.work_status"] == "completed"
    assert event.trace._summary["has_errors"] is True


@pytest.mark.asyncio
async def test_work_scheduled_during_platform_teardown_is_cancelled(tmp_path):
    registry = ActiveEventRegistry()
    executor = BlockingExecutor()
    first = _work_event(tmp_path, "first")
    late = _work_event(tmp_path, "second")
    for event in (first, late):
        event.unified_msg_origin = "bot:FriendMessage:shared"
        executor.started[event.message_id] = asyncio.Event()
        executor.release[event.message_id] = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()

    async def finalizer(event):
        if event is first:
            cleanup_started.set()
            await release_cleanup.wait()
        event.cleanup_temporary_local_files()
        registry.unregister(event)

    work = WorkLoop(executor, WorkSessionManager(), max_concurrent=1)
    work.configure_detached_execution(
        background_tasks=set(),
        result_dispatcher=AsyncMock(),
        event_finalizer=finalizer,
        active_event_registry=registry,
    )
    registry.register(first)
    await work.schedule(first)
    await asyncio.wait_for(executor.started["first"].wait(), timeout=1)
    try:
        stop_task = asyncio.create_task(registry.stop_platform("bot"))
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)
        registry.register(late)
        late_session = await work.schedule(late)
        release_cleanup.set()
        await asyncio.wait_for(stop_task, timeout=1)

        assert late_session.status is WorkSessionStatus.CANCELLED
        assert not executor.started["second"].is_set()
        assert (first.cleaned, late.cleaned) == (1, 1)
        assert not registry._events
        assert not registry._background_tasks
        assert not work._tasks
    finally:
        release_cleanup.set()
        await work.close()


@pytest.mark.asyncio
async def test_trace_setup_failure_finalizes_queued_work(tmp_path, monkeypatch):
    scheduler, work, _, _, (event, _) = await setup_work(tmp_path)

    def fail_trace(*_args, **_kwargs):
        raise RuntimeError("tracing unavailable")

    monkeypatch.setattr(work_loop_module, "TraceSpan", fail_trace)
    try:
        await scheduler.execute(event)
        tasks = list(work._tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0)
        session = await work.sessions.get_for_origin(event.unified_msg_origin)
        assert session is not None
        assert session.status is WorkSessionStatus.FAILED
        assert session.error == "Work task failed."
        assert event.cleaned == 1
        registry = scheduler.ctx.execution_context.active_event_registry
        assert not registry._events
        assert not registry._background_tasks
        assert not work._tasks
    finally:
        await scheduler.close()


@pytest.mark.asyncio
async def test_queued_work_keeps_acknowledgement_receipt_for_request_history(
    monkeypatch,
):
    executor = WorkResultExecutor()
    scheduler, work, event = await setup_receipt_work(
        executor,
        [_accepted()],
        max_concurrent=1,
    )
    await work._semaphore.acquire()
    try:
        await scheduler.execute(event)
        for _ in range(10):
            if event.get_extra("delivery_receipt") is None:
                break
            await asyncio.sleep(0)
        assert event.get_extra("delivery_receipt") is None
        assert event.get_extra("history_projection") is None
        receipt = event.get_extra(ACK_DELIVERY_RECEIPT_EXTRA)
        assert receipt is not None
        assert receipt.status == "accepted"
        assert event.get_extra(ACK_HISTORY_PROJECTION_EXTRA) is not None

        conversation_manager = SimpleNamespace(update_conversation=AsyncMock())
        stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
        stage.conv_manager = conversation_manager
        stage.ctx = SimpleNamespace(
            execution_context=SimpleNamespace(
                assistant_history_committer=AssistantHistoryCommitter(),
                memory_manager=None,
            ),
            handlers=SimpleNamespace(),
            plugins=SimpleNamespace(),
        )
        pending = build_pending_assistant_history(
            unified_msg_origin=event.unified_msg_origin,
            conversation_id="conversation-1",
            history_snapshot=[{"role": "user", "content": "question"}],
            token_usage=7,
            assistant_semantic_output="model-only text",
            checkpoint_id=None,
            run_id="run-1",
            sequence=1,
        )
        monkeypatch.setattr(internal, "call_event_hook", AsyncMock())
        await stage._finalize_pending_history(event, SimpleNamespace(), pending)

        assert conversation_manager.update_conversation.await_count == 1
        history = conversation_manager.update_conversation.await_args.kwargs["history"]
        assert history[-1] == {"role": "assistant", "content": receipt.history_text}
        assert event.get_extra(ACK_DELIVERY_RECEIPT_EXTRA) is None
        assert event.get_extra(ACK_HISTORY_PROJECTION_EXTRA) is None
    finally:
        work._semaphore.release()
        await scheduler.close()


@pytest.mark.asyncio
async def test_cancelled_detached_work_updates_status_once(tmp_path):
    scheduler, work, executor, _, (event, _) = await setup_work(tmp_path)
    updates = []
    original = work.sessions.update_status

    async def record(session_id, status, *, error=None):
        updates.append(status)
        return await original(session_id, status, error=error)

    work.sessions.update_status = record
    try:
        await scheduler.execute(event)
        await asyncio.wait_for(executor.started["first"].wait(), timeout=1)
        task = next(iter(work._tasks))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        session = await work.sessions.get_for_origin(event.unified_msg_origin)
        assert session is not None
        assert session.status is WorkSessionStatus.CANCELLED
        assert updates.count(WorkSessionStatus.CANCELLED) == 1
        assert event.cleaned == 1
    finally:
        await scheduler.close()
