"""Contract tests for normalized coding-agent streams and run artifacts."""

import asyncio
import json
import os
import sys
import threading
from types import SimpleNamespace

import pytest

from astrbot.core.agent.btw import coding_events, coding_runner
from astrbot.core.agent.btw.coding_agents import CodingInvocation
from astrbot.core.agent.btw.coding_events import (
    EVENTS_LOG_NAME,
    RUN_SUMMARY_NAME,
    CodingAgentEvent,
    CodingRunObserver,
    adapter_for,
)
from tests.unit.coding_agent_support import (
    CASES,
    FAKE_CLI,
    FIXTURES,
    normalized_agent,
)


@pytest.mark.parametrize("case", CASES, ids=[case.agent_type for case in CASES])
def test_each_agent_stream_normalizes_to_the_same_event_model(case):
    adapter = adapter_for(case.agent_type)
    assert adapter is not None
    events = []
    for line in case.fixture.read_text(encoding="utf-8").splitlines():
        events.extend(adapter.feed(line))

    types = {event.type for event in events}
    assert {"lifecycle", "message", "usage"} <= types
    assert "tool_result" in types
    assert "file_change" in types
    # The real ``opencode run --format json`` stream only reports tool calls
    # once they finish, so a ``tool_call`` here would invent a running state.
    if case.agent_type == "opencode":
        assert "tool_call" not in types
    else:
        assert "tool_call" in types
    assert adapter.final_text == case.stream_final_text
    assert adapter.usage


def test_opencode_completed_tool_calls_are_counted_and_keep_the_call_id():
    adapter = adapter_for("opencode")
    assert adapter is not None
    events = []
    for line in CASES[2].fixture.read_text(encoding="utf-8").splitlines():
        events.extend(adapter.feed(line))

    result = next(event for event in events if event.type == "tool_result")
    assert result.tool == "write"
    assert result.call_id == "call-1"
    assert result.status == "completed"


def test_opencode_usage_accumulates_across_steps():
    adapter = adapter_for("opencode")
    assert adapter is not None
    for line in CASES[2].fixture.read_text(encoding="utf-8").splitlines():
        adapter.feed(line)

    assert adapter.usage == {
        "total": 26085,
        "input": 11480,
        "output": 138,
        "reasoning": 3,
        "cache_write": 0,
        "cache_read": 14464,
        "cost": 0.03,
    }


@pytest.mark.parametrize(
    ("agent_type", "message"),
    [
        ("codex", {"item": {"type": "agent_message", "text": "VALUE"}}),
        ("claude_code", {"type": "result", "result": "VALUE"}),
        ("opencode", {"type": "text", "part": {"messageID": "ID", "text": "VALUE"}}),
    ],
)
def test_stream_replaces_old_text_without_growing_history(agent_type, message):
    adapter = adapter_for(agent_type)
    assert adapter is not None
    template = json.dumps(message)
    for index in range(500):
        value = f"message-{index}-" + "x" * 500
        adapter.feed(template.replace('"ID"', f'"{index}"').replace("VALUE", value))
    adapter.feed(template.replace("VALUE", value + "more"))
    adapter.feed(template.replace("VALUE", ""))
    assert adapter.final_text == value + "more"
    assert "message-0-" not in repr(vars(adapter))
    assert len(repr(vars(adapter))) < 4096


@pytest.mark.asyncio
async def test_progress_coalesces_summaries_but_preserves_all_events(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(coding_events, "SUMMARY_INTERVAL_SECONDS", 60)
    replacements = 0
    replace = os.replace

    def count_replace(source, target):
        nonlocal replacements
        if target == tmp_path / RUN_SUMMARY_NAME:
            replacements += 1
        replace(source, target)

    monkeypatch.setattr(os, "replace", count_replace)
    observer = CodingRunObserver(agent={}, workspace=tmp_path, run_id="run")
    try:
        for index in range(1024):
            await observer.record(CodingAgentEvent(type="message", summary=str(index)))
        # Initial + one time-triggered write + every interval refresh (32 each).
        assert replacements >= 1 + 1024 // coding_events.SUMMARY_INTERVAL_EVENTS
        running = json.loads((tmp_path / RUN_SUMMARY_NAME).read_text())
        assert running["status"] == "running"
        assert running["event_count"] == 1024
        assert running["latest_action"] == "1023"
        summary = observer.finish(status="completed", exit_code=0, artifacts=[])
        assert json.loads((tmp_path / RUN_SUMMARY_NAME).read_text()) == summary
        assert summary["event_count"] == 1024
        assert summary["latest_action"] == "1023"
    finally:
        observer.close()
    lines = (tmp_path / EVENTS_LOG_NAME).read_text().splitlines()
    assert [json.loads(line)["seq"] for line in lines] == list(range(1, 1025))


@pytest.mark.asyncio
async def test_cancel_joins_progress_write_before_sealing_summary(
    tmp_path, monkeypatch
):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    writes = []
    old_write = CodingRunObserver._write_summary

    def block_progress(self):
        status = self.status
        if status == "running" and self.events:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        old_write(self)
        writes.append(status)

    def invocation(agent, *, workspace):
        line = json.dumps({"type": "result", "result": "progress"})
        code = f"import time; print({line!r}, flush=True); time.sleep(20)"
        return CodingInvocation(argv=(sys.executable, "-c", code), cwd=workspace)

    monkeypatch.setattr(CodingRunObserver, "_write_summary", block_progress)
    monkeypatch.setattr(coding_runner, "build_invocation", invocation)
    task = asyncio.create_task(
        coding_runner.run_coding_task(
            normalized_agent(CASES[0]), workspace=tmp_path, task="cancel"
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert writes == ["running", "running", "cancelled"]
    summary = json.loads((tmp_path / RUN_SUMMARY_NAME).read_text())
    assert summary["status"] == "cancelled"
    assert summary["event_count"] == 1
    assert len((tmp_path / EVENTS_LOG_NAME).read_text().splitlines()) == 1


@pytest.mark.asyncio
async def test_record_joins_a_summary_write_across_repeated_cancellation(
    tmp_path, monkeypatch
):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    writes = []
    old_write = CodingRunObserver._write_summary

    def block_progress(self):
        status = self.status
        if status == "running" and self.events:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        old_write(self)
        writes.append(status)

    monkeypatch.setattr(CodingRunObserver, "_write_summary", block_progress)
    observer = CodingRunObserver(agent={}, workspace=tmp_path, run_id="run")
    writes.clear()
    try:
        task = asyncio.create_task(
            observer.record(CodingAgentEvent(type="message", summary="event"))
        )
        try:
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0.05)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert writes == ["running"]
        assert observer.events == 1
        summary = json.loads((tmp_path / RUN_SUMMARY_NAME).read_text())
        assert summary["status"] == "running"
        assert summary["event_count"] == 1
        assert summary["latest_action"] == "event"
        assert len((tmp_path / EVENTS_LOG_NAME).read_text().splitlines()) == 1
    finally:
        observer.close()


def test_claude_assistant_message_assembles_all_text_parts():
    adapter = adapter_for("claude_code")
    assert adapter is not None
    message = json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "first part"},
                    {"type": "tool_use", "name": "Read", "input": {}},
                    {"type": "text", "text": "second part"},
                ]
            },
        }
    )
    events = adapter.feed(message)
    assert [event.detail for event in events if event.type == "message"] == [
        "first part",
        "second part",
    ]
    assert adapter.final_text == "first part\nsecond part"

    later = json.dumps(
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "new answer"}]},
        }
    )
    adapter.feed(later)
    assert adapter.final_text == "new answer"


@pytest.mark.asyncio
async def test_failed_event_write_is_reported_and_not_counted(
    tmp_path, caplog, monkeypatch
):
    observer = CodingRunObserver(agent={}, workspace=tmp_path, run_id="run")
    old_persist = CodingRunObserver._persist_event
    failed = {"done": False}

    def fail_once(self, payload, event):
        if not failed["done"]:
            failed["done"] = True
            raise OSError(
                "disk full at /Users/me/private/secret.txt?token=sk-abcdefghijklmnop"
            )
        old_persist(self, payload, event)

    monkeypatch.setattr(CodingRunObserver, "_persist_event", fail_once)
    try:
        with caplog.at_level("WARNING"):
            await observer.record(CodingAgentEvent(type="message", summary="one"))
            await observer.record(CodingAgentEvent(type="message", summary="two"))
            await observer.record(CodingAgentEvent(type="message", summary="three"))
        summary = observer.finish(status="completed", exit_code=0, artifacts=[])
    finally:
        observer.close()

    lines = (tmp_path / EVENTS_LOG_NAME).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["seq"] for line in lines] == [1, 2]
    assert [json.loads(line)["summary"] for line in lines] == ["two", "three"]
    assert observer.events == summary["event_count"] == 2
    assert summary["latest_action"] == "three"
    assert "Event log persistence failed" in summary["detail"]
    assert "sk-abcdefghijklmnop" not in caplog.text
    assert "/Users/me/private/secret.txt" not in caplog.text
    assert "Could not persist coding run events" in caplog.text


@pytest.mark.asyncio
async def test_runner_details_include_event_persistence_failure(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    old_persist = CodingRunObserver._persist_event
    failed = {"done": False}

    def fail_once(self, payload, event):
        if not failed["done"]:
            failed["done"] = True
            raise OSError("No space left on device")
        old_persist(self, payload, event)

    def fake_invocation(agent, *, workspace):
        del agent
        return CodingInvocation(
            argv=(sys.executable, str(FAKE_CLI), str(CASES[0].fixture)),
            cwd=workspace,
        )

    monkeypatch.setattr(CodingRunObserver, "_persist_event", fail_once)
    monkeypatch.setattr(coding_runner, "build_invocation", fake_invocation)
    result = await coding_runner.run_coding_task(
        normalized_agent(CASES[0]), workspace=workspace, task="fail write"
    )

    assert result.status == coding_runner.STATUS_COMPLETED
    assert "Event log persistence failed" in result.detail
    assert result.summary["detail"] == result.detail
    lines = (workspace / EVENTS_LOG_NAME).read_text().splitlines()
    assert result.event_count == result.summary["event_count"] == len(lines)
    assert [json.loads(line)["seq"] for line in lines] == list(range(1, len(lines) + 1))


@pytest.mark.asyncio
async def test_opencode_v2_tool_ids_are_counted(tmp_path):
    adapter = adapter_for("opencode")
    assert adapter is not None
    events = []
    for line in (
        (FIXTURES / "opencode" / "v2_tool.ndjson")
        .read_text(encoding="utf-8")
        .splitlines()
    ):
        events.extend(adapter.feed(line))

    result = next(event for event in events if event.type == "tool_result")
    assert result.call_id == "call-v2"
    assert adapter.final_text == "opencode v2 final"

    observer = CodingRunObserver(
        agent={
            "id": "oc",
            "name": "OpenCode",
            "type": "opencode",
            "command": "opencode",
        },
        workspace=tmp_path,
        run_id="run-v2",
    )
    for event in events:
        await observer.record(event)
    observer.finish(
        status=coding_runner.STATUS_COMPLETED,
        exit_code=0,
        artifacts=[],
    )
    observer.close()

    assert observer.tool_calls == 1


def test_claude_tool_results_keep_the_call_id_separate_from_the_tool():
    adapter = adapter_for("claude_code")
    assert adapter is not None
    events = []
    for line in CASES[0].fixture.read_text(encoding="utf-8").splitlines():
        events.extend(adapter.feed(line))

    call = next(event for event in events if event.type == "tool_call")
    result = next(event for event in events if event.type == "tool_result")
    assert call.tool == "Write"
    assert call.call_id == "tool-1"
    assert result.tool == ""
    assert result.call_id == "tool-1"


@pytest.mark.asyncio
async def test_completed_only_tool_events_count_as_one_call(tmp_path):
    adapter = adapter_for("codex")
    assert adapter is not None
    observer = CodingRunObserver(
        agent={"id": "codex", "name": "Codex", "type": "codex", "command": "codex"},
        workspace=tmp_path,
        run_id="run-1",
    )
    events = adapter.feed(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "id": "ws-1",
                    "type": "web_search",
                    "status": "completed",
                    "result": {"title": "result"},
                },
            }
        )
    )
    for event in events:
        await observer.record(event)
    observer.finish(
        status=coding_runner.STATUS_COMPLETED,
        exit_code=0,
        artifacts=[],
    )
    observer.close()

    assert observer.tool_calls == 1


@pytest.mark.asyncio
async def test_run_summary_bounds_the_latest_action(tmp_path):
    observer = CodingRunObserver(
        agent={"id": "codex", "name": "Codex", "type": "codex", "command": "codex"},
        workspace=tmp_path,
        run_id="run-1",
    )
    summary = observer.finish(
        status=coding_runner.STATUS_COMPLETED,
        exit_code=0,
        artifacts=[],
        latest_action="x" * 10_000,
    )
    observer.close()

    assert len(summary["latest_action"]) < 300
    assert "characters truncated" in summary["latest_action"]


@pytest.mark.asyncio
async def test_the_observer_writes_redacted_events_and_a_run_summary(tmp_path):
    trace_calls = []
    trace = SimpleNamespace(
        record=lambda action, **fields: trace_calls.append((action, fields))
    )
    observer = CodingRunObserver(
        agent={"id": "codex", "name": "Codex", "type": "codex", "command": "codex"},
        workspace=tmp_path,
        run_id="run-1",
        trace=trace,
    )
    await observer.record(
        CodingAgentEvent(
            type="tool_call",
            summary="fetch https://private.example/api?api_key=sk-abcdefghijklmnop",
            detail='{"api_key":"sk-abcdefghijklmnop","file_path":"/Users/me/private.txt"}',
            tool="fetch",
            status="running",
        )
    )
    summary = observer.finish(
        status=coding_runner.STATUS_COMPLETED,
        exit_code=0,
        artifacts=["report.md"],
    )
    observer.close()

    events_text = (tmp_path / EVENTS_LOG_NAME).read_text(encoding="utf-8")
    summary_text = (tmp_path / RUN_SUMMARY_NAME).read_text(encoding="utf-8")
    assert "sk-abcdefghijklmnop" not in events_text
    assert "/Users/me/private.txt" not in events_text
    assert "private.example" not in events_text
    assert "[REDACTED]" in events_text
    assert summary["status"] == "completed"
    assert summary["event_count"] == 1
    assert json.loads(summary_text)["artifacts"] == ["report.md"]
    assert [action for action, _ in trace_calls] == [
        "coding_agent_start",
        "coding_agent_event",
        "coding_agent_end",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=[case.agent_type for case in CASES])
async def test_the_runner_parses_live_events_and_collects_the_result(
    tmp_path, monkeypatch, case
):
    workspace = tmp_path / f"workspace-{case.agent_type}"
    workspace.mkdir()
    received = []

    def fake_invocation(agent, *, workspace):
        del agent
        return CodingInvocation(
            argv=(sys.executable, str(FAKE_CLI), str(case.fixture)),
            cwd=workspace,
        )

    monkeypatch.setattr(coding_runner, "build_invocation", fake_invocation)

    async def on_event(event):
        received.append(event)

    result = await coding_runner.run_coding_task(
        normalized_agent(case),
        workspace=workspace,
        task="write the report",
        on_event=on_event,
    )

    assert result.status == coding_runner.STATUS_COMPLETED
    assert result.output == case.result_final_text
    assert result.event_count == len(received)
    assert result.tool_call_count >= 1
    if case.agent_type == "opencode":
        assert result.usage["input"] == 11480
        assert result.usage["cost"] == 0.03
    assert f"{workspace.name}/report.md" in result.artifacts
    assert (workspace / "report.md").read_text(encoding="utf-8") == "write the report"
    assert (workspace / EVENTS_LOG_NAME).is_file()
    summary = json.loads((workspace / RUN_SUMMARY_NAME).read_text(encoding="utf-8"))
    assert summary["run_id"] == workspace.name
    assert summary["status"] == "completed"
    assert summary["event_count"] == len(received)
    assert summary["workspace"] == workspace.name
    assert str(tmp_path) not in json.dumps(summary)


@pytest.mark.asyncio
@pytest.mark.parametrize(("chunk_size", "later"), [(64, ""), (4096, ""), (64, "done")])
async def test_an_oversized_result_does_not_replay_an_earlier_message(
    tmp_path, monkeypatch, chunk_size, later
):
    monkeypatch.setattr(coding_runner, "MAX_STREAM_LINE_CHARS", 160)
    monkeypatch.setattr(coding_runner, "READ_CHUNK_BYTES", chunk_size)
    lines = [
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "working"}]},
        },
        {"type": "result", "result": "x" * 512},
    ]
    if later:
        lines.append({"type": "result", "result": later})
    stream = "\n".join(json.dumps(line) for line in lines)

    def invocation(agent, *, workspace):
        return CodingInvocation(
            argv=(sys.executable, "-IB", "-c", f"print({stream!r})"),
            cwd=workspace,
        )

    monkeypatch.setattr(coding_runner, "build_invocation", invocation)
    result = await coding_runner.run_coding_task(
        normalized_agent(CASES[0]), workspace=tmp_path, task="t"
    )
    assert result.status == coding_runner.STATUS_COMPLETED
    assert result.output == later
    assert "incomplete" in result.detail
    assert result.summary["detail"] == result.detail
    assert "working" not in result.summary["latest_action"]
    assert (tmp_path / coding_runner.OUTPUT_LOG_NAME).read_text().strip() == stream


@pytest.mark.asyncio
async def test_a_relative_project_dir_is_resolved_against_the_workspace(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    seen = []

    def fake_invocation(agent, *, workspace):
        del agent
        return CodingInvocation(argv=(sys.executable, "-c", "pass"), cwd=workspace)

    async def fake_snapshot(project_dir):
        seen.append(("snapshot", project_dir))
        return coding_runner.ArtifactBaseline(started_at=0.0)

    async def fake_collect(baseline, workspace, project_dir=None):
        del baseline, workspace
        seen.append(("collect", project_dir))
        return [], False

    monkeypatch.setattr(coding_runner, "build_invocation", fake_invocation)
    monkeypatch.setattr(coding_runner, "snapshot_artifacts", fake_snapshot)
    monkeypatch.setattr(coding_runner, "collect_artifacts", fake_collect)

    result = await coding_runner.run_coding_task(
        normalized_agent(CASES[0], project_dir="project"),
        workspace=workspace,
        task="write",
    )

    assert result.status == coding_runner.STATUS_COMPLETED
    expected = (workspace / "project").resolve()
    assert seen == [("snapshot", expected), ("collect", expected)]


@pytest.mark.asyncio
async def test_a_failed_run_still_writes_its_summary(tmp_path):
    agent = normalized_agent(
        CASES[0],
        command=sys.executable,
        extra_args=["-c", "raise SystemExit(3)"],
        type="custom",
    )
    result = await coding_runner.run_coding_task(
        agent,
        workspace=tmp_path,
        task="fail",
    )

    assert result.status == coding_runner.STATUS_FAILED
    summary = json.loads((tmp_path / RUN_SUMMARY_NAME).read_text(encoding="utf-8"))
    assert summary["status"] == "failed"
    assert summary["exit_code"] == 3


@pytest.mark.asyncio
async def test_a_cancelled_run_still_writes_its_summary(tmp_path):
    agent = normalized_agent(
        CASES[0],
        command=sys.executable,
        extra_args=["-c", "import time; time.sleep(30)"],
        type="custom",
    )
    task = asyncio.create_task(
        coding_runner.run_coding_task(agent, workspace=tmp_path, task="cancel")
    )
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    summary = json.loads((tmp_path / RUN_SUMMARY_NAME).read_text(encoding="utf-8"))
    assert summary["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancelling_a_blocked_stdin_write_terminates_the_child(tmp_path):
    child_code = """
import os, pathlib, time
p = pathlib.Path.cwd()
(p / 'child.pid').write_text(str(os.getpid()))
for _ in range(80):
    (p / 'heartbeat').write_text(str(time.time_ns()))
    time.sleep(0.05)
"""
    agent = normalized_agent(
        CASES[0],
        command=sys.executable,
        extra_args=["-c", child_code],
        type="custom",
    )
    task = asyncio.create_task(
        coding_runner.run_coding_task(
            agent,
            workspace=tmp_path,
            task="x" * 8_000_000,
        )
    )
    heartbeat = tmp_path / "heartbeat"

    def wait_for_heartbeat() -> None:
        import time

        deadline = time.monotonic() + 5
        while not heartbeat.exists() and time.monotonic() < deadline:
            time.sleep(0.01)

    await asyncio.to_thread(wait_for_heartbeat)
    assert heartbeat.exists()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.sleep(0.2)
    stopped_at = heartbeat.read_text(encoding="utf-8")
    await asyncio.sleep(0.3)
    assert heartbeat.read_text(encoding="utf-8") == stopped_at
    summary = json.loads((tmp_path / RUN_SUMMARY_NAME).read_text(encoding="utf-8"))
    assert summary["status"] == "cancelled"


@pytest.mark.asyncio
async def test_a_cancelled_run_finalizes_before_the_child_starts(tmp_path, monkeypatch):
    started = asyncio.Event()

    async def block(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(coding_runner, "snapshot_artifacts", block)
    agent = normalized_agent(
        CASES[0],
        command=sys.executable,
        extra_args=["-c", "pass"],
        type="custom",
    )
    task = asyncio.create_task(
        coding_runner.run_coding_task(agent, workspace=tmp_path, task="cancel")
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    summary = json.loads((tmp_path / RUN_SUMMARY_NAME).read_text(encoding="utf-8"))
    assert summary["status"] == "cancelled"
    assert summary["finished_at"] is not None


@pytest.mark.asyncio
async def test_a_cancelled_run_finalizes_while_artifacts_are_collected(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = asyncio.Event()

    def fake_invocation(agent, *, workspace):
        del agent
        return CodingInvocation(
            argv=(sys.executable, str(FAKE_CLI), str(CASES[0].fixture)),
            cwd=workspace,
        )

    async def block(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(coding_runner, "build_invocation", fake_invocation)
    monkeypatch.setattr(coding_runner, "collect_artifacts", block)
    task = asyncio.create_task(
        coding_runner.run_coding_task(
            normalized_agent(CASES[0]),
            workspace=workspace,
            task="cancel",
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    summary = json.loads((workspace / RUN_SUMMARY_NAME).read_text(encoding="utf-8"))
    assert summary["status"] == "cancelled"
    assert summary["finished_at"] is not None


@pytest.mark.asyncio
async def test_a_failing_progress_callback_does_not_break_the_observer(tmp_path):
    async def fail(_event):
        raise RuntimeError("dashboard offline")

    def broken_trace(_action, **_fields):
        raise RuntimeError("trace sink offline")

    observer = CodingRunObserver(
        agent={"id": "codex", "name": "Codex", "type": "codex", "command": "codex"},
        workspace=tmp_path,
        run_id="run-1",
        on_event=fail,
        trace=SimpleNamespace(record=broken_trace),
    )
    await observer.record(
        CodingAgentEvent(type="message", summary="still recorded", detail="text")
    )
    observer.finish(
        status=coding_runner.STATUS_COMPLETED,
        exit_code=0,
        artifacts=[],
    )
    observer.close()

    assert (tmp_path / EVENTS_LOG_NAME).is_file()
    assert (tmp_path / RUN_SUMMARY_NAME).is_file()
