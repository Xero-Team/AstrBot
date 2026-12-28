"""Tests for the work loop's delegation tool."""

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.btw import coding_runner, runtime_registry
from astrbot.core.agent.btw.work_sessions import WorkSessionManager
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
from astrbot.core.tools.coding_tools import (
    NO_AGENT_REPLY,
    DelegateCodingTaskTool,
)
from astrbot.core.tools.function_tool_manager import FunctionToolManager

UMO = "webchat:FriendMessage:webchat!user!session"
RUNNER_CODE = (
    "import pathlib; pathlib.Path('report.md').write_text('ok', encoding='utf-8')"
)


class FakeEvent:
    def __init__(self, session_id: str = "session-1") -> None:
        self.unified_msg_origin = UMO
        self.message_str = "task"
        self.extras = {"btw_work_session_id": session_id}
        self._stopped = False

    def set_extra(self, key, value) -> None:
        self.extras[key] = value

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def is_stopped(self) -> bool:
        return self._stopped


def _profile(agents: list, **work_overrides) -> dict:
    work = {"enabled": True, "coding_agents": agents, "computer_use_runtime": "local"}
    work.update(work_overrides)
    return {"btw": {"enabled": True, "work_loop": work}}


def _fake_agent(**overrides) -> dict:
    entry = {
        "id": "fake",
        "type": "custom",
        "enabled": True,
        "command": sys.executable,
        "extra_args": ["-c", RUNNER_CODE],
    }
    entry.update(overrides)
    return entry


def _context(profile: dict, event: FakeEvent):
    runtime = SimpleNamespace(get_config=lambda umo=None: profile)
    return SimpleNamespace(context=SimpleNamespace(event=event, context=runtime))


@pytest.mark.asyncio
async def test_delegation_without_an_agent_answers_with_a_reason():
    tool = DelegateCodingTaskTool()
    reply = await tool.call(_context({"btw": {"enabled": True}}, FakeEvent()), task="x")
    assert reply == NO_AGENT_REPLY


@pytest.mark.asyncio
async def test_delegation_without_a_task_answers_with_a_reason(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    tool = DelegateCodingTaskTool()
    reply = await tool.call(
        _context(_profile([_fake_agent()]), FakeEvent()), task="   "
    )
    assert reply.startswith("error: the task was empty")


@pytest.mark.asyncio
async def test_delegation_reports_the_folder_the_artifacts_and_the_run(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    manager = WorkSessionManager()
    session = await manager.create(UMO, "task")
    runtime_registry._managers["cfg"] = manager
    try:
        event = FakeEvent(session.id)
        event.resource = SimpleNamespace(config_id="cfg")
        tool = DelegateCodingTaskTool()
        reply = await tool.call(
            _context(_profile([_fake_agent()]), event), task="write report.md"
        )
    finally:
        runtime_registry._managers.pop("cfg", None)

    assert "status: completed" in reply
    assert "agent: fake (fake)" in reply
    assert "exit_code: 0" in reply
    workspace = (
        coding_runner.workspace_root({"btw": {}})
        / reply.splitlines()[2].split(": ", 1)[1]
    )
    # Named through its folder, so a run that also wrote into a project dir --
    # which is not inside the workspace root -- cannot read as the same place.
    assert f"- {workspace.name}/report.md" in reply
    assert (workspace / coding_runner.OUTPUT_LOG_NAME).is_file()
    assert session.artifacts == [f"{workspace.name}/report.md"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outer", "inner", "status", "source"),
    [
        (1, 5, "timed_out", "tool_call_timeout"),
        (5, 1, "timed_out", "coding_agent.timeout_seconds"),
        (5, 5, "completed", "coding_agent.timeout_seconds"),
    ],
)
async def test_executor_and_delegation_share_a_deadline(
    tmp_path, monkeypatch, outer, inner, status, source
):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    manager = WorkSessionManager()
    session = await manager.create(UMO, "task")
    monkeypatch.setitem(runtime_registry._managers, "cfg", manager)
    event = FakeEvent(session.id)
    event.resource = SimpleNamespace(config_id="cfg")
    event.subject = SimpleNamespace(id="test", authenticated=True)
    event.auth_context = SimpleNamespace()
    event.set_extra("btw_loop", "work")
    project = tmp_path / "external"
    project.mkdir()
    code = """
import sys, time
from pathlib import Path
time.sleep(1.5)
Path("same.txt").write_text("task")
(Path(sys.argv[1]) / "same.txt").write_text("project")
(Path(sys.argv[1]) / "only.txt").write_text("other")
"""
    profile = _profile(
        [
            _fake_agent(
                timeout_seconds=inner,
                project_dir=str(project),
                extra_args=["-IB", "-c", code, str(project)],
            )
        ]
    )
    ctx = _context(profile, event).context
    ctx.context.authorization = SimpleNamespace(
        authorize=AsyncMock(return_value=SimpleNamespace(allowed=True))
    )
    context = ContextWrapper(context=ctx, tool_call_timeout=outer)
    tool = FunctionToolManager().get_builtin_tool(DelegateCodingTaskTool)
    replies = [
        item.content[0].text
        async for item in FunctionToolExecutor.execute(tool, context, task="write")
    ]
    assert len(replies) == 1
    reply = replies[0]
    (delegation,) = session.delegations
    folder = coding_runner.workspace_root(profile) / delegation.workspace
    disk = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    assert disk["status"] == delegation.status == status
    assert disk["timeout_seconds"] == min(outer, inner)
    assert disk["timeout_source"] == source
    assert f"timeout: {min(outer, inner)}s ({source})" in reply
    assert f"status: {status}" in reply
    assert str(tmp_path) not in reply
    if status == "timed_out":
        assert source in delegation.detail
        # The child writes at 1.5s; wait past that before checking that the
        # stopped or timed-out tree left no files behind.
        await asyncio.sleep(1.5)
        assert not list(project.iterdir())
        assert not (folder / "same.txt").exists()
        return

    paths = [f"{folder.name}/same.txt", "project/only.txt", "project/same.txt"]
    assert session.artifacts == delegation.artifacts == disk["artifacts"] == paths
    assert all(f"- {path}" in reply for path in paths)
    assert (folder / "same.txt").read_text() == "task"
    assert (project / "same.txt").read_text() == "project"
    assert (project / "only.txt").read_text() == "other"
    assert not (folder / "only.txt").exists()


@pytest.mark.asyncio
async def test_an_ordinary_tool_with_the_same_name_keeps_the_executor_timeout():
    async def sleep(_event):
        await asyncio.sleep(10)

    tool = FunctionTool(
        name=DelegateCodingTaskTool().name,
        description="ordinary tool",
        parameters={},
        handler=sleep,
    )
    context = _context({}, FakeEvent())
    context.tool_call_timeout = 0.02
    with pytest.raises(Exception, match="execution timeout after 0.02 seconds"):
        async for _ in FunctionToolExecutor._execute_local(tool, context):
            pytest.fail("ordinary tool ran beyond its limit")


@pytest.mark.asyncio
async def test_delegation_limit_covers_setup_without_mutating_context(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    manager = WorkSessionManager()
    session = await manager.create(UMO, "task")
    monkeypatch.setitem(runtime_registry._managers, "cfg", manager)
    event = FakeEvent(session.id)
    event.resource = SimpleNamespace(config_id="cfg")
    profile = _profile([_fake_agent()])
    context = _context(profile, event)
    context.tool_call_timeout = 5

    async def blocked(_path):
        await asyncio.sleep(2)
        return coding_runner.ArtifactBaseline(started_at=0)

    monkeypatch.setattr(coding_runner, "snapshot_artifacts", blocked)
    replies = [
        item.content[0].text
        async for item in FunctionToolExecutor._execute_local(
            DelegateCodingTaskTool(), context, task="test", tool_call_timeout=1
        )
    ]
    assert context.tool_call_timeout == 5
    assert replies[0].startswith("status: timed_out")
    assert "timeout: 1s (tool_call_timeout)" in replies[0]
    (delegation,) = session.delegations
    folder = coding_runner.workspace_root(profile) / delegation.workspace
    assert not (folder / "report.md").exists()
    assert delegation.status == "timed_out"
    assert delegation.exit_code is None


@pytest.mark.asyncio
async def test_delegation_records_nothing_without_a_session(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    runtime_registry._managers["cfg"] = WorkSessionManager()
    try:
        event = FakeEvent("missing-session")
        event.resource = SimpleNamespace(config_id="cfg")
        tool = DelegateCodingTaskTool()
        reply = await tool.call(
            _context(_profile([_fake_agent()]), event), task="write report.md"
        )
    finally:
        runtime_registry._managers.pop("cfg", None)
    assert "status: completed" in reply


@pytest.mark.asyncio
async def test_a_runner_that_raises_becomes_a_reported_error(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))

    async def _explode(*args, **kwargs):
        raise RuntimeError("provider token leaked")

    monkeypatch.setattr(coding_runner, "run_coding_task", _explode)
    tool = DelegateCodingTaskTool()
    reply = await tool.call(
        _context(_profile([_fake_agent()]), FakeEvent()), task="write report.md"
    )
    assert reply.startswith("error: the coding agent could not be run")


@pytest.mark.asyncio
async def test_a_named_agent_is_used_when_it_is_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    profile = _profile(
        [
            _fake_agent(id="first", command="does-not-exist"),
            _fake_agent(id="second"),
        ]
    )
    tool = DelegateCodingTaskTool()
    reply = await tool.call(_context(profile, FakeEvent()), task="t", agent_id="second")
    assert "agent: second (second)" in reply
    assert "status: completed" in reply


@pytest.mark.asyncio
async def test_an_unknown_agent_id_is_not_substituted(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    tool = DelegateCodingTaskTool()
    reply = await tool.call(
        _context(_profile([_fake_agent()]), FakeEvent()), task="t", agent_id="nope"
    )
    assert reply == NO_AGENT_REPLY


@pytest.mark.asyncio
async def test_an_empty_artifact_list_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    agent = _fake_agent(extra_args=["-c", "pass"])
    tool = DelegateCodingTaskTool()
    reply = await tool.call(_context(_profile([agent]), FakeEvent()), task="t")
    assert "artifacts: none reported" in reply
    assert "exit_code: 0" in reply
    folder = reply.splitlines()[2].split(": ", 1)[1]
    root = coding_runner.workspace_root({"btw": {}})
    assert (root / folder).is_dir()


@pytest.mark.asyncio
async def test_cancelling_a_delegation_finalizes_its_work_session(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    manager = WorkSessionManager()
    session = await manager.create(UMO, "task")
    runtime_registry._managers["cfg"] = manager
    started = asyncio.Event()

    async def wait_forever(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(coding_runner, "run_coding_task", wait_forever)
    try:
        event = FakeEvent(session.id)
        event.resource = SimpleNamespace(config_id="cfg")
        tool = DelegateCodingTaskTool()
        task = asyncio.create_task(
            tool.call(_context(_profile([_fake_agent()]), event), task="write")
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        runtime_registry._managers.pop("cfg", None)

    assert len(session.delegations) == 1
    delegation = session.delegations[0]
    assert delegation.status == "cancelled"
    assert delegation.latest_action == "cancelled"
    assert delegation.detail == "The coding agent was stopped."
