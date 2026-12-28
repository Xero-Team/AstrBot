"""Tests for the completion report a finished work task ends with."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.agent.btw import runtime_registry
from astrbot.core.agent.btw.conversation_report import (
    compose_work_report,
    report_text,
)
from astrbot.core.agent.btw.types import (
    WORK_FAILED_EXTRA,
    WORK_REPORT_EXTRA,
    WorkSession,
    WorkSessionStatus,
    resolve_run_status,
)
from astrbot.core.agent.btw.work_loop import WorkLoop
from astrbot.core.agent.btw.work_sessions import WorkSessionManager
from astrbot.core.agent.conversation_loop import ConversationLoop
from astrbot.core.agent.llm_types import LLMResponse
from astrbot.core.agent.response import AgentResponse
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.astr_agent_runtime.runner import run_agent
from astrbot.core.message.message_event_result import (
    MessageChain,
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.process_stage.method.agent_sub_stages.third_party import (
    ThirdPartyAgentSubStage,
)
from tests.unit.agent_sub_stage_support import FakeThirdPartyRunner
from tests.unit.test_astr_agent_run_util import FakeEvent as RunnerEvent
from tests.unit.test_astr_agent_run_util import FakeRunner


class FakeEvent:
    def __init__(self, message: str = "task", result=None) -> None:
        self.unified_msg_origin = "umo-1"
        self.message_str = message
        self.extras: dict = {}
        self.result = result
        self._stopped = False

    def set_extra(self, key, value) -> None:
        self.extras[key] = value

    def get_extra(self, key):
        return self.extras.get(key)

    def set_result(self, value) -> None:
        self.result = value

    def get_result(self):
        return self.result

    def is_stopped(self) -> bool:
        return self._stopped


def _result(text: str, kind: ResultContentType = ResultContentType.LLM_RESULT):
    return MessageEventResult(
        chain=MessageChain().message(text).chain, result_content_type=kind
    )


def _plain_text(result: MessageEventResult) -> str:
    return MessageChain(chain=result.chain).get_plain_text()


@pytest.mark.parametrize(
    ("extras", "produced", "expected"),
    [
        ({}, True, WorkSessionStatus.COMPLETED),
        ({}, False, WorkSessionStatus.FAILED),
        ({WORK_FAILED_EXTRA: True}, True, WorkSessionStatus.FAILED),
        ({"_third_party_runner_error": True}, True, WorkSessionStatus.FAILED),
        ({"agent_stop_requested": True}, True, WorkSessionStatus.CANCELLED),
        ({"agent_stop_requested": True}, False, WorkSessionStatus.CANCELLED),
    ],
)
def test_a_run_status_matches_what_the_work_loop_records(extras, produced, expected):
    event = FakeEvent()
    event.extras.update(extras)
    assert resolve_run_status(event, produced=produced) is expected


def test_a_report_names_the_status_and_its_files():
    assert report_text("en-US", WorkSessionStatus.COMPLETED, []) == (
        "✅ Work task completed."
    )
    with_files = report_text("en-US", WorkSessionStatus.FAILED, ["a.txt", "b/c.py"])
    assert with_files.splitlines() == [
        "❌ Work task failed.",
        "Files this task produced:",
        "- a.txt",
        "- b/c.py",
    ]


def test_an_unknown_locale_falls_back_to_the_default_bundle():
    assert report_text("xx-XX", WorkSessionStatus.CANCELLED, []).startswith("🛑")


def test_the_report_is_appended_to_the_final_result():
    session = WorkSession(origin="umo-1", request="task")
    session.artifacts.extend(["a.txt"])
    event = FakeEvent(result=_result("the answer"))
    assert compose_work_report(event, session, "en-US") is True
    text = _plain_text(event.get_result())
    assert text.startswith("the answer")
    assert "Work task completed." in text
    assert "- a.txt" in text


def test_the_report_is_added_only_once():
    event = FakeEvent(result=_result("the answer"))
    assert compose_work_report(event, None, "en-US") is True
    assert event.get_extra(WORK_REPORT_EXTRA) is True
    assert compose_work_report(event, None, "en-US") is False


def test_a_streamed_chunk_is_left_alone():
    event = FakeEvent(result=_result("chunk", ResultContentType.STREAMING_RESULT))
    assert compose_work_report(event, None, "en-US") is False
    assert event.get_extra(WORK_REPORT_EXTRA) is None


def test_a_run_without_a_result_reports_nothing():
    assert compose_work_report(FakeEvent(), None, "en-US") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failed", "buffered"), [(False, False), (True, False), (True, True)]
)
async def test_tool_preamble_does_not_consume_the_final_report(failed, buffered):
    event = RunnerEvent(platform_name="webchat")
    event.get_result = lambda: event.result_history[-1]
    event.set_extra("btw_loop", "work")
    session = WorkSession(origin="umo-1", request="task")
    runner = ToolLoopAgentRunner(MagicMock())
    responses = runner._final_response_events(
        LLMResponse(
            role="assistant", completion_text="checking", tools_call_name=["test"]
        )
    )
    if failed:
        responses.append(AgentResponse(type="err", data={"chain": MessageChain()}))
    else:
        responses.extend(
            runner._final_response_events(
                LLMResponse(
                    role="assistant", result_chain=MessageChain().message("answer")
                )
            )
        )
    results = []
    async for _ in run_agent(
        FakeRunner(responses, event=event), buffer_intermediate_messages=buffered
    ):
        compose_work_report(event, session, "en-US")
        results.append(event.get_result())
        session.artifacts.append("output.txt")
    preamble, final = results
    assert preamble.get_plain_text() == "checking"
    if failed:
        assert final.type == "chatui_error"
        assert len(final.chain) == 1
        assert final.chain[0].data["code"] == "provider_error"
        assert resolve_run_status(event, produced=True) is WorkSessionStatus.FAILED
    else:
        assert final.get_plain_text().startswith("answer")
        assert final.get_plain_text().count("Work task completed.") == 1
        assert "- output.txt" in final.get_plain_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_to_general", [False, True])
async def test_detached_provider_exception_yields_one_structured_error(
    stream_to_general,
):
    event = RunnerEvent(platform_name="webchat")
    event.get_result = lambda: event.result_history[-1]
    event.set_extra("btw_loop", "work")
    event.set_extra("btw_detached_work", True)
    runner = FakeRunner(RuntimeError("boom"), event=event, streaming=stream_to_general)
    [chain] = [
        chunk async for chunk in run_agent(runner, stream_to_general=stream_to_general)
    ]
    assert not compose_work_report(event, None, "en-US")
    assert event.get_result().type == chain.type == "chatui_error"
    assert event.get_result().chain[0].data["code"] == "agent_error"
    assert resolve_run_status(event, produced=True) is WorkSessionStatus.FAILED


@pytest.mark.asyncio
async def test_stream_appends_report_after_the_last_chunk_and_discovers_late_files():
    session = WorkSession(origin="umo-1", request="task")
    body = MessageChain().message("answer")

    async def stream():
        yield body
        session.artifacts.append("output.txt")

    event = FakeEvent(result=_result("", ResultContentType.STREAMING_RESULT))
    event.result.set_async_stream(stream())
    assert compose_work_report(event, session, "en-US")
    output = event.result.async_stream
    assert await anext(output) is body
    assert not event.get_extra(WORK_REPORT_EXTRA)
    [report] = [chunk async for chunk in output]
    assert "Work task completed." in report.get_plain_text()
    assert "- output.txt" in report.get_plain_text()
    event.set_result(_result("answer", ResultContentType.STREAMING_FINISH))
    assert not compose_work_report(event, session, "en-US")


@pytest.mark.asyncio
async def test_a_streamed_result_is_reported_once_when_composed_twice():
    session = WorkSession(origin="umo-1", request="task")
    body = MessageChain().message("answer")

    async def stream():
        yield body

    event = FakeEvent(result=_result("", ResultContentType.STREAMING_RESULT))
    event.result.set_async_stream(stream())
    assert compose_work_report(event, session, "en-US") is True
    assert compose_work_report(event, session, "en-US") is False
    chunks = [chunk async for chunk in event.result.async_stream]
    assert [chunk.get_plain_text() for chunk in chunks[:1]] == ["answer"]
    report = [chunk.get_plain_text() for chunk in chunks[1:]]
    assert len(report) == 1
    assert "Work task completed." in report[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["stop", "close", "error"])
async def test_stopped_or_failed_stream_has_no_completion_message(end):
    event = FakeEvent(result=_result("", ResultContentType.STREAMING_RESULT))
    closed = False

    async def stream():
        nonlocal closed
        try:
            yield MessageChain().message("partial")
            if end == "stop":
                event.set_extra("agent_stop_requested", True)
            if end == "error":
                yield MessageChain(type="chatui_error")
        finally:
            closed = True

    event.result.set_async_stream(stream())
    compose_work_report(event, None, "en-US")
    output = event.result.async_stream
    assert (await anext(output)).get_plain_text() == "partial"
    if end == "close":
        await output.aclose()
    else:
        remaining = [chunk.type async for chunk in output]
        assert remaining == (["chatui_error"] if end == "error" else [])
    assert closed
    assert not event.get_extra(WORK_REPORT_EXTRA)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "done"), [("assistant", True), ("err", True), ("assistant", False)]
)
async def test_third_party_stream_reports_the_terminal_runner_outcome(role, done):
    event = FakeEvent()
    event.set_extra("btw_loop", "work")
    runner = FakeThirdPartyRunner(
        [
            AgentResponse(
                type="streaming_delta", data={"chain": MessageChain().message("chunk")}
            )
        ],
        final_resp=LLMResponse(role=role, result_chain=MessageChain().message("final")),
        done=done,
    )
    stage = ThirdPartyAgentSubStage()
    close = AsyncMock()
    execution = stage._handle_streaming_response(
        runner=runner,
        event=event,
        custom_error_message=None,
        close_runner_once=close,
        mark_stream_consumed=MagicMock(),
    )
    await anext(execution)
    compose_work_report(event, None, "en-US")
    body, report = [chunk.get_plain_text() async for chunk in event.result.async_stream]
    assert body == "chunk"
    failed = role == "err" or not done
    assert ("Work task failed." if failed else "Work task completed.") in report
    assert [step async for step in execution] == []
    close.assert_awaited_once()


def test_a_streamed_finish_still_carries_the_report():
    event = FakeEvent(result=_result("done", ResultContentType.STREAMING_FINISH))
    assert compose_work_report(event, None, "en-US") is True
    assert "Work task completed." in _plain_text(event.get_result())


@pytest.mark.asyncio
async def test_artifacts_are_recorded_once_per_session():
    manager = WorkSessionManager()
    session = await manager.create("umo-1", "task")
    assert (
        await manager.record_artifacts(session.id, ["a.txt", "a.txt", "b.txt"]) is True
    )
    assert session.artifacts == ["a.txt", "b.txt"]
    assert await manager.record_artifacts(session.id, ["a.txt", "", 7]) is True
    assert session.artifacts == ["a.txt", "b.txt"]
    assert await manager.record_artifacts("missing", ["a.txt"]) is False


@pytest.mark.asyncio
async def test_the_registry_records_artifacts_for_the_event_session():
    manager = WorkSessionManager()
    session = await manager.create("umo-1", "task")
    runtime_registry._managers["cfg"] = manager
    try:
        event = FakeEvent()
        event.extras["btw_work_session_id"] = session.id
        event.resource = type("R", (), {"config_id": "cfg"})()
        assert await runtime_registry.record_work_artifacts(event, ["a.txt"]) is True
        assert session.artifacts == ["a.txt"]
        assert await runtime_registry.record_work_artifacts(event, []) is False
        event.extras.pop("btw_work_session_id")
        assert await runtime_registry.record_work_artifacts(event, ["b.txt"]) is False
    finally:
        runtime_registry._managers.pop("cfg", None)


@pytest.mark.asyncio
async def test_the_registry_reports_an_unknown_profile():
    event = FakeEvent()
    event.extras["btw_work_session_id"] = "session"
    event.resource = type("R", (), {"config_id": "unknown"})()
    assert await runtime_registry.record_work_artifacts(event, ["a.txt"]) is False


@pytest.mark.asyncio
async def test_the_work_loop_reports_through_the_conversation_loop():
    delivered: list[tuple] = []
    reported: list[tuple] = []

    async def dispatcher(event):
        delivered.append(event)

    async def reporter(event, session_id):
        reported.append((event, session_id))

    async def finalizer(event):
        return None

    loop = WorkLoop(executor=None, sessions=WorkSessionManager())
    loop.configure_detached_execution(
        background_tasks=set(),
        result_dispatcher=dispatcher,
        event_finalizer=finalizer,
        result_reporter=reporter,
    )
    event = FakeEvent()
    await loop._deliver(event, "session-1")
    assert reported == [(event, "session-1")]
    assert delivered == []


@pytest.mark.asyncio
async def test_the_work_loop_delivers_itself_without_a_reporter():
    delivered: list[object] = []

    async def dispatcher(event):
        delivered.append(event)

    async def finalizer(event):
        return None

    loop = WorkLoop(executor=None, sessions=WorkSessionManager())
    loop.configure_detached_execution(
        background_tasks=set(),
        result_dispatcher=dispatcher,
        event_finalizer=finalizer,
    )
    event = FakeEvent()
    await loop._deliver(event, "session-1")
    assert delivered == [event]


@pytest.mark.asyncio
async def test_the_conversation_loop_composes_before_delivering():
    loop = ConversationLoop(agent_request=None)
    loop._report_via_conversation = True
    sent: list[object] = []

    async def dispatcher(event):
        sent.append(_plain_text(event.get_result()))

    loop._result_dispatcher = dispatcher
    session = await loop.work_sessions.create("umo-1", "task")
    await loop.work_sessions.record_artifacts(session.id, ["out/file.txt"])
    event = FakeEvent(result=_result("the answer"))
    await loop.report_work_result(event, session.id)
    assert sent and sent[0].startswith("the answer")
    assert "工作任务已完成" in sent[0]
    assert "- out/file.txt" in sent[0]


@pytest.mark.asyncio
async def test_the_conversation_loop_needs_a_dispatcher_to_report():
    loop = ConversationLoop(agent_request=None)
    with pytest.raises(RuntimeError):
        await loop.report_work_result(FakeEvent(), "session-1")


@pytest.mark.asyncio
async def test_an_expired_session_still_reports_its_status():
    loop = ConversationLoop(agent_request=None)
    sent: list[str] = []

    async def dispatcher(event):
        sent.append(_plain_text(event.get_result()))

    loop._result_dispatcher = dispatcher
    await loop.report_work_result(FakeEvent(result=_result("the answer")), "gone")
    assert sent and "工作任务已完成" in sent[0]
