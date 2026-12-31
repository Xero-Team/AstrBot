"""Tool calls that outlive the tool call timeout."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.mcp_wire_types import CallToolResult, TextContent
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
from astrbot.core.tools import tool_tasks
from astrbot.core.tools.tool_tasks import (
    FINISHED_TASK_TTL_SECONDS,
    MAX_TASKS_PER_CHAT,
    NO_RETURN_VALUE_TEXT,
    TOOL_TASK_TOOL_NAME,
    ToolTaskTool,
    get_tool_task,
    register_tool_task,
)
from astrbot.core.utils.active_event_registry import ActiveEventRegistry


@pytest.fixture(autouse=True)
def _clear_tool_tasks():
    tool_tasks._tasks.clear()
    tool_tasks._reports.clear()
    yield
    for entry in list(tool_tasks._tasks.values()):
        entry.task.cancel()
    tool_tasks._tasks.clear()
    tool_tasks._reports.clear()


class _Event:
    def __init__(self, sender_id: str = "user-1", umo: str = "chat:FriendMessage:c"):
        self.unified_msg_origin = umo
        self.extras: dict[str, object] = {}
        self._sender_id = sender_id
        self.subject = SimpleNamespace(kind="user", id=f"im:{sender_id}")
        self.resource = SimpleNamespace(config_id="default")
        self.auth_context = SimpleNamespace()

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key, value) -> None:
        self.extras[key] = value

    def get_sender_id(self) -> str:
        return self._sender_id


def _context(
    event: _Event,
    *,
    timeout: int = 120,
    tool_tasks_enabled: bool = True,
    allowed: bool = True,
):
    authorization = SimpleNamespace(
        authorize=AsyncMock(return_value=SimpleNamespace(allowed=allowed))
    )
    ctx = SimpleNamespace(
        event=event,
        context=SimpleNamespace(
            authorization=authorization,
            active_event_registry=ActiveEventRegistry(),
            background_tasks=set(),
        ),
    )
    return ContextWrapper(
        context=ctx,
        tool_call_timeout=timeout,
        tool_tasks=tool_tasks_enabled,
    )


def _text_result(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)])


def _slow_tool(release: asyncio.Event) -> FunctionTool:
    async def handler(event, **kwargs):
        await release.wait()
        return "finished"

    return FunctionTool(
        name="slow_tool",
        description="slow tool",
        parameters={"type": "object", "properties": {}},
        handler=handler,
        required_actions=("tool.file_read",),
    )


async def _run_to_timeout(
    run_context: ContextWrapper,
    release: asyncio.Event,
    *,
    call_timeout: float = 0.05,
):
    tool = _slow_tool(release)
    results = [
        result
        async for result in FunctionToolExecutor._execute_local(
            tool,
            run_context,
            tool_call_timeout=call_timeout,
        )
    ]
    return tool, results


@pytest.mark.asyncio
async def test_local_tool_timeout_hands_the_running_call_over_to_a_task():
    event = _Event()
    run_context = _context(event)
    release = asyncio.Event()

    tool, results = await _run_to_timeout(run_context, release)

    assert len(results) == 1
    reminder = results[0].content[0].text
    assert tool.name in reminder
    assert TOOL_TASK_TOOL_NAME in reminder
    task_id = next(
        entry.id for entry in tool_tasks._tasks.values() if entry.tool_name == tool.name
    )
    assert task_id in reminder
    entry = get_tool_task(task_id, event.unified_msg_origin)
    assert entry is not None
    assert not entry.done

    management = ToolTaskTool()
    status = await management.call(run_context, task_id=task_id, action="status")
    assert "still running" in status.content[0].text

    release.set()
    collected = await management.call(
        run_context, task_id=task_id, action="wait", wait_seconds=10
    )
    assert collected.content[0].text == "finished"
    assert collected.is_error is False
    assert get_tool_task(task_id, event.unified_msg_origin) is None
    assert task_id not in tool_tasks._tasks


@pytest.mark.asyncio
async def test_handed_over_tool_that_already_yielded_keeps_running_and_reports():
    event = _Event()
    run_context = _context(event)
    release = asyncio.Event()

    async def handler(event, **kwargs):
        yield "first"
        await release.wait()
        yield "second"

    tool = FunctionTool(
        name="stream_tool",
        description="streaming tool",
        parameters={"type": "object", "properties": {}},
        handler=handler,
        required_actions=("tool.file_read",),
    )
    results = [
        result
        async for result in FunctionToolExecutor._execute_local(
            tool,
            run_context,
            tool_call_timeout=0.05,
        )
    ]
    assert results[0].content[0].text == "first"
    assert TOOL_TASK_TOOL_NAME in results[1].content[0].text
    task_id = next(iter(tool_tasks._tasks))
    entry = get_tool_task(task_id, event.unified_msg_origin)
    assert entry is not None
    assert not entry.done

    waiter = asyncio.create_task(
        ToolTaskTool().call(
            run_context, task_id=task_id, action="wait", wait_seconds=10
        )
    )
    await asyncio.sleep(0)
    release.set()
    collected = await waiter

    assert collected.content[0].text == "second"
    assert entry.done


@pytest.mark.asyncio
async def test_cancelled_local_tool_call_stops_its_driver():
    event = _Event()
    run_context = _context(event)
    release = asyncio.Event()
    tool = _slow_tool(release)

    async def consume():
        async for _ in FunctionToolExecutor._execute_local(
            tool,
            run_context,
            tool_call_timeout=10,
        ):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.02)
    background_tasks = run_context.context.context.background_tasks
    assert len(background_tasks) == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)

    assert background_tasks == set()
    assert not release.is_set()


@pytest.mark.asyncio
async def test_stop_request_cancels_an_in_flight_local_tool_call():
    event = _Event()
    run_context = _context(event)
    release = asyncio.Event()
    tool = _slow_tool(release)
    registry = run_context.context.context.active_event_registry

    async def consume():
        async for _ in FunctionToolExecutor._execute_local(
            tool,
            run_context,
            tool_call_timeout=10,
        ):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.02)
    assert registry.has_background_tasks(event)

    registry.request_agent_stop_all(event.unified_msg_origin)
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)

    assert not registry.has_background_tasks(event)
    assert not release.is_set()


@pytest.mark.asyncio
async def test_handed_over_tool_task_is_tracked_for_shutdown():
    from astrbot.core.utils.task_utils import cancel_tracked_tasks

    event = _Event()
    run_context = _context(event)
    release = asyncio.Event()

    _, results = await _run_to_timeout(run_context, release)
    assert len(results) == 1
    background_tasks = run_context.context.context.background_tasks
    assert len(background_tasks) == 1

    await cancel_tracked_tasks(background_tasks)

    assert background_tasks == set()
    assert not release.is_set()


@pytest.mark.asyncio
async def test_local_tool_timeout_without_tool_tasks_still_cancels_the_tool():
    event = _Event()
    run_context = _context(event, tool_tasks_enabled=False)
    release = asyncio.Event()

    with pytest.raises(Exception, match="execution timeout"):
        await _run_to_timeout(run_context, release)

    assert tool_tasks._tasks == {}
    assert release.is_set() is False


@pytest.mark.asyncio
async def test_unclaimed_finished_tool_task_reports_its_result_once():
    release = asyncio.Event()
    reported: list[tuple[str, str]] = []

    async def report(entry, result):
        reported.append((entry.id, result.content[0].text))

    driver = asyncio.create_task(release.wait())
    entry = register_tool_task(
        tool_name="slow_tool",
        umo="chat:FriendMessage:c",
        started_at=time.time(),
        task=driver,
        outputs=[_text_result("done")],
        delivered=0,
        on_unclaimed=report,
    )
    assert entry is not None
    release.set()
    await asyncio.sleep(0.02)

    assert reported == [(entry.id, "done")]
    assert entry.id not in tool_tasks._tasks


@pytest.mark.asyncio
async def test_tool_task_wait_claims_the_result_and_suppresses_the_report():
    release = asyncio.Event()
    reported: list[str] = []

    async def report(entry, result):
        reported.append(entry.id)

    event = _Event()
    run_context = _context(event)
    driver = asyncio.create_task(release.wait())
    entry = register_tool_task(
        tool_name="slow_tool",
        umo=event.unified_msg_origin,
        started_at=time.time(),
        task=driver,
        outputs=[_text_result("done")],
        delivered=0,
        sender_id=event.get_sender_id(),
        required_actions=("tool.file_read",),
        on_unclaimed=report,
    )
    assert entry is not None

    waiter = asyncio.create_task(
        ToolTaskTool().call(
            run_context, task_id=entry.id, action="wait", wait_seconds=10
        )
    )
    await asyncio.sleep(0)
    release.set()
    result = await waiter
    await asyncio.sleep(0.02)

    assert result.content[0].text == "done"
    assert reported == []
    assert entry.id not in tool_tasks._tasks


@pytest.mark.asyncio
async def test_cancelled_wait_still_reports_the_finished_result():
    release = asyncio.Event()
    reported: list[str] = []

    async def report(entry, result):
        reported.append(entry.id)

    event = _Event()
    run_context = _context(event)
    driver = asyncio.create_task(release.wait())
    entry = register_tool_task(
        tool_name="slow_tool",
        umo=event.unified_msg_origin,
        started_at=time.time(),
        task=driver,
        outputs=[_text_result("done")],
        delivered=0,
        sender_id=event.get_sender_id(),
        required_actions=("tool.file_read",),
        on_unclaimed=report,
    )
    assert entry is not None

    waiter = asyncio.create_task(
        ToolTaskTool().call(
            run_context, task_id=entry.id, action="wait", wait_seconds=10
        )
    )
    await asyncio.sleep(0)
    assert entry.waiters == 1
    release.set()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await asyncio.sleep(0.02)

    assert reported == [entry.id]
    assert entry.id not in tool_tasks._tasks


@pytest.mark.asyncio
async def test_stopped_tool_task_is_dropped_from_the_registry():
    event = _Event()
    registry = ActiveEventRegistry()
    registry.get_background_stop_signal(event).set()
    reported: list[str] = []

    async def report(entry, result):
        reported.append(entry.id)

    driver = asyncio.create_task(asyncio.sleep(0))
    entry = register_tool_task(
        tool_name="slow_tool",
        umo=event.unified_msg_origin,
        started_at=time.time(),
        task=driver,
        outputs=[_text_result("done")],
        delivered=0,
        on_unclaimed=report,
        event=event,
        active_event_registry=registry,
    )
    assert entry is not None
    await asyncio.sleep(0.02)

    assert reported == []
    assert entry.id not in tool_tasks._tasks


@pytest.mark.asyncio
async def test_finished_tool_task_error_is_redacted():
    from astrbot.core.tools.tool_tasks import _finished_result

    async def failing():
        raise RuntimeError("request failed with token=abcdef1234567890")

    driver = asyncio.create_task(failing())
    entry = register_tool_task(
        tool_name="slow_tool",
        umo="chat:FriendMessage:c",
        started_at=time.time(),
        task=driver,
        outputs=[],
        delivered=0,
    )
    assert entry is not None
    await asyncio.sleep(0.02)

    result = _finished_result(entry)

    text = result.content[0].text
    assert result.is_error
    assert "abcdefghijklmnop" not in text
    assert "[REDACTED]" in text


@pytest.mark.asyncio
async def test_cancelled_tool_task_reports_nothing():
    release = asyncio.Event()
    reported: list[str] = []

    async def report(entry, result):
        reported.append(entry.id)

    driver = asyncio.create_task(release.wait())
    entry = register_tool_task(
        tool_name="slow_tool",
        umo="chat:FriendMessage:c",
        started_at=time.time(),
        task=driver,
        outputs=[],
        delivered=0,
        on_unclaimed=report,
    )
    assert entry is not None
    entry.task.cancel()
    await asyncio.sleep(0.02)

    assert reported == []
    assert entry.id not in tool_tasks._tasks


@pytest.mark.asyncio
async def test_cancel_action_stops_the_running_tool_and_keeps_no_task():
    event = _Event()
    run_context = _context(event)
    release = asyncio.Event()
    driver = asyncio.create_task(release.wait())
    entry = register_tool_task(
        tool_name="slow_tool",
        umo=event.unified_msg_origin,
        started_at=time.time(),
        task=driver,
        outputs=[],
        delivered=0,
        sender_id=event.get_sender_id(),
        required_actions=("tool.file_read",),
    )
    assert entry is not None

    result = await ToolTaskTool().call(run_context, task_id=entry.id, action="cancel")

    assert "was cancelled" in result.content[0].text
    assert driver.cancelled()
    assert get_tool_task(entry.id, event.unified_msg_origin) is None


@pytest.mark.asyncio
async def test_finished_tool_task_without_output_uses_the_no_return_text():
    event = _Event()
    run_context = _context(event)
    driver = asyncio.create_task(asyncio.sleep(0))
    entry = register_tool_task(
        tool_name="slow_tool",
        umo=event.unified_msg_origin,
        started_at=time.time(),
        task=driver,
        outputs=[None],
        delivered=0,
        sender_id=event.get_sender_id(),
    )
    assert entry is not None
    await asyncio.sleep(0.01)

    result = await ToolTaskTool().call(
        run_context, task_id=entry.id, action="wait", wait_seconds=0
    )

    assert result.content[0].text == NO_RETURN_VALUE_TEXT


@pytest.mark.asyncio
async def test_other_sender_needs_the_started_tools_permission():
    event = _Event()
    context_owner = _context(event)
    release = asyncio.Event()
    driver = asyncio.create_task(release.wait())
    entry = register_tool_task(
        tool_name="slow_tool",
        umo=event.unified_msg_origin,
        started_at=time.time(),
        task=driver,
        outputs=[],
        delivered=0,
        sender_id=event.get_sender_id(),
        required_actions=("tool.file_read",),
    )
    assert entry is not None
    other = _context(_Event(sender_id="user-2"), allowed=False)

    denied = await ToolTaskTool().call(other, task_id=entry.id, action="cancel")
    assert denied.is_error
    assert "permission denied" in denied.content[0].text
    assert not driver.done()

    allowed = await ToolTaskTool().call(
        context_owner, task_id=entry.id, action="cancel"
    )
    assert "was cancelled" in allowed.content[0].text


@pytest.mark.asyncio
async def test_tool_task_registry_caps_one_chat_and_purges_finished_tasks(
    monkeypatch,
):
    umo = "chat:FriendMessage:c"
    tasks = []
    for _ in range(MAX_TASKS_PER_CHAT):
        driver = asyncio.create_task(asyncio.sleep(60))
        entry = register_tool_task(
            tool_name="slow_tool",
            umo=umo,
            started_at=time.time(),
            task=driver,
            outputs=[],
            delivered=0,
        )
        assert entry is not None
        tasks.append((entry, driver))
    extra_driver = asyncio.create_task(asyncio.sleep(60))
    assert (
        register_tool_task(
            tool_name="slow_tool",
            umo=umo,
            started_at=time.time(),
            task=extra_driver,
            outputs=[],
            delivered=0,
        )
        is None
    )
    extra_driver.cancel()

    entry, driver = tasks[0]
    driver.cancel()
    await asyncio.sleep(0.01)
    assert entry.id in tool_tasks._tasks
    monkeypatch.setattr(
        tool_tasks, "FINISHED_TASK_TTL_SECONDS", FINISHED_TASK_TTL_SECONDS
    )
    entry.finished_at = time.time() - FINISHED_TASK_TTL_SECONDS - 1
    tool_tasks._purge()
    assert entry.id not in tool_tasks._tasks

    for _, driver in tasks[1:]:
        driver.cancel()
    await asyncio.sleep(0.01)
    for entry, _ in tasks[1:]:
        tool_tasks._tasks.pop(entry.id, None)


@pytest.mark.asyncio
async def test_unknown_or_foreign_tool_task_is_not_reachable():
    event = _Event()
    run_context = _context(event)
    others_umo = "chat:FriendMessage:other"
    driver = asyncio.create_task(asyncio.sleep(60))
    entry = register_tool_task(
        tool_name="slow_tool",
        umo=others_umo,
        started_at=time.time(),
        task=driver,
        outputs=[],
        delivered=0,
        sender_id=event.get_sender_id(),
    )
    assert entry is not None

    result = await ToolTaskTool().call(run_context, task_id=entry.id, action="status")

    assert result.is_error
    assert "no tool task" in result.content[0].text
    driver.cancel()
    await asyncio.sleep(0)
    tool_tasks._tasks.pop(entry.id, None)


def test_tool_task_tool_is_declared_as_a_builtin_tool():
    from astrbot.core.astr_agent_runtime.tools.registry import (
        BUILTIN_TOOL_DECLARATION_ATTR,
    )

    declaration = getattr(ToolTaskTool, BUILTIN_TOOL_DECLARATION_ATTR)
    assert declaration.name == TOOL_TASK_TOOL_NAME
    assert declaration.required_actions == ("tool.task_manage",)


def test_tool_task_name_stays_in_the_assembled_catalog():
    from astrbot.core.skills._skill_snapshot import SkillSnapshot
    from astrbot.core.tool_catalog import (
        ToolCatalogInputs,
        assemble_tool_catalog_names,
    )

    names = assemble_tool_catalog_names(
        ToolCatalogInputs(
            snapshot=SkillSnapshot(skills=(), runtime="none"),
            prompt_tools=[],
            surface="conversation",
            computer_use_runtime="none",
            plugin_names=None,
            registered_tools={TOOL_TASK_TOOL_NAME: ToolTaskTool()},
            builtin_tool_names=frozenset({TOOL_TASK_TOOL_NAME}),
        )
    )

    assert TOOL_TASK_TOOL_NAME in names


@pytest.mark.asyncio
async def test_reported_tool_task_is_not_collected_twice():
    event = _Event()
    run_context = _context(event)
    reported: list[str] = []

    async def report(entry, result):
        reported.append(entry.id)

    driver = asyncio.create_task(asyncio.sleep(0))
    entry = register_tool_task(
        tool_name="slow_tool",
        umo=event.unified_msg_origin,
        started_at=time.time(),
        task=driver,
        outputs=[_text_result("done")],
        delivered=0,
        sender_id=event.get_sender_id(),
        on_unclaimed=report,
    )
    assert entry is not None
    await asyncio.sleep(0.02)
    assert reported == [entry.id]

    result = await ToolTaskTool().call(
        run_context, task_id=entry.id, action="wait", wait_seconds=0
    )

    assert result.is_error
    assert "no tool task" in result.content[0].text
    assert reported == [entry.id]


def test_claim_finished_returns_the_result_only_once():
    from astrbot.core.tools.tool_tasks import _claim_finished

    async def _check():
        driver = asyncio.create_task(asyncio.sleep(0))
        await driver
        return register_tool_task(
            tool_name="slow_tool",
            umo="chat:FriendMessage:c",
            started_at=time.time(),
            task=driver,
            outputs=[_text_result("done")],
            delivered=0,
        )

    entry = asyncio.run(_check())
    assert entry is not None
    first = _claim_finished(entry)
    assert first is not None
    assert first.content[0].text == "done"
    assert _claim_finished(entry) is None
