import asyncio
import threading
from types import SimpleNamespace

import pytest

from astrbot.core.utils import process_tree as pt


def test_bind_blocking_is_a_noop_without_a_windows_job(monkeypatch) -> None:
    monkeypatch.setattr(pt, "_KERNEL32", None)
    assert pt.ProcessTree.create()._bind_blocking(1) is True
    assert pt.ProcessTree()._bind_blocking(1) is True


def test_assignment_handle_can_verify_job_membership() -> None:
    """IsProcessInJob needs query access, which assignment alone does not grant."""
    assert pt._PROCESS_ASSIGN_ACCESS & 0x00001000


@pytest.mark.asyncio
async def test_assigner_waits_for_a_pid_across_a_slow_arm_to_spawn_gap(
    monkeypatch,
) -> None:
    monkeypatch.setattr(pt, "_ASSIGNER_CLOSE_TIMEOUT", 0.05)
    assigner = pt.ThreadAssigner(SimpleNamespace(_job=1))
    assigned: list[tuple[int, int]] = []
    monkeypatch.setattr(
        pt.ThreadAssigner,
        "_assign",
        lambda _self, job, pid, **_kwargs: assigned.append((job, pid)) or True,
    )
    assigner.start()
    try:
        assert await assigner.ready() is True
        await asyncio.sleep(0.15)

        assert await assigner.assign(4242) is True
        assert assigned == [(1, 4242)]
    finally:
        await assigner.close()


@pytest.mark.asyncio
async def test_assigner_resumes_the_child_when_no_listener_is_available(
    monkeypatch,
) -> None:
    resumed: list[int] = []
    monkeypatch.setattr(pt, "_resume", lambda pid: resumed.append(pid))
    assigner = pt.ThreadAssigner(SimpleNamespace(_job=1))
    assigner.start()
    assert await assigner.ready() is True
    await assigner.close()

    assert await assigner.assign(77) is False
    assert resumed == [77]


@pytest.mark.asyncio
async def test_arm_closes_the_assigner_when_cancelled(monkeypatch) -> None:
    monkeypatch.setattr(pt, "_KERNEL32", object())
    started = asyncio.Event()
    closed = asyncio.Event()

    class FakeAssigner:
        def __init__(self, _tree) -> None:
            pass

        def start(self) -> None:
            started.set()

        async def ready(self) -> bool:
            await asyncio.Event().wait()
            return True

        async def close(self) -> None:
            closed.set()

    monkeypatch.setattr(pt, "ThreadAssigner", FakeAssigner)
    tree = pt.ProcessTree(1)
    task = asyncio.create_task(tree.arm())
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert closed.is_set()
    assert tree._assigner is None


@pytest.mark.asyncio
async def test_spawn_fails_closed_when_binding_is_required(monkeypatch) -> None:
    killed: list[bool] = []
    waited: list[bool] = []

    class FakeProcess:
        pid = 123

        def kill(self) -> None:
            killed.append(True)

        async def wait(self) -> int:
            waited.append(True)
            return 0

    async def fake_exec(*_argv, **_kwargs):
        return FakeProcess()

    async def fake_assign(_pid: int, **_kwargs) -> bool:
        return False

    monkeypatch.setattr(pt.asyncio, "create_subprocess_exec", fake_exec)
    tree = pt.ProcessTree()
    tree._assigner = SimpleNamespace(assign=fake_assign)

    with pytest.raises(pt.ProcessTreeBindingError):
        await tree.spawn("cmd", require_binding=True)

    assert killed == [True]
    assert waited == [True]


@pytest.mark.asyncio
async def test_spawn_keeps_best_effort_binding_by_default(monkeypatch) -> None:
    class FakeProcess:
        pid = 123

    async def fake_exec(*_argv, **_kwargs):
        return FakeProcess()

    async def fake_assign(_pid: int, **_kwargs) -> bool:
        return False

    monkeypatch.setattr(pt.asyncio, "create_subprocess_exec", fake_exec)
    tree = pt.ProcessTree()
    tree._assigner = SimpleNamespace(assign=fake_assign)

    process = await tree.spawn("cmd")

    assert isinstance(process, FakeProcess)


@pytest.mark.asyncio
async def test_spawn_requires_an_armed_job_before_starting(monkeypatch) -> None:
    started: list[bool] = []

    async def fake_exec(*_argv, **_kwargs):
        started.append(True)

    monkeypatch.setattr(pt.asyncio, "create_subprocess_exec", fake_exec)
    tree = pt.ProcessTree(1)

    with pytest.raises(pt.ProcessTreeBindingError):
        await tree.spawn("cmd", require_binding=True)

    assert started == []


@pytest.mark.asyncio
async def test_assigner_keeps_the_child_suspended_for_required_binding(
    monkeypatch,
) -> None:
    resumed: list[int] = []
    monkeypatch.setattr(pt, "_resume", lambda pid: resumed.append(pid))
    assigner = pt.ThreadAssigner(SimpleNamespace(_job=1))
    assigner.start()
    assert await assigner.ready() is True
    await assigner.close()

    assert await assigner.assign(77, resume_on_failure=False) is False
    assert resumed == []


@pytest.mark.asyncio
async def test_cancelling_unarmed_binding_stops_the_whole_unbound_tree(
    monkeypatch,
) -> None:
    bind_entered = threading.Event()
    release_bind = threading.Event()
    taskkill_calls: list[list[str]] = []

    class FakeProcess:
        pid = 4321

        def __init__(self) -> None:
            self.killed = False
            self.waited = False

        def kill(self) -> None:
            self.killed = True

        async def wait(self) -> int:
            self.waited = True
            return 0

    process = FakeProcess()

    async def fake_exec(*_argv, **_kwargs):
        return process

    def blocking_bind(_self, _pid: int) -> bool:
        bind_entered.set()
        assert release_bind.wait(2)
        return False

    def fake_run(argv, **_kwargs):
        taskkill_calls.append(list(argv))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pt, "_KERNEL32", object())
    monkeypatch.setattr(pt.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(pt.ProcessTree, "_bind_blocking", blocking_bind)
    monkeypatch.setattr(pt.subprocess, "run", fake_run)
    tree = pt.ProcessTree(1)
    spawn_task = asyncio.create_task(tree.spawn("cmd"))
    try:
        assert await asyncio.to_thread(bind_entered.wait, 2)
        spawn_task.cancel()
        # The tree stop starts while the bind thread is still blocked, so a
        # descendant cannot escape by outrunning cancellation cleanup.
        for _ in range(50):
            if taskkill_calls:
                break
            await asyncio.sleep(0.01)
        assert taskkill_calls
    finally:
        release_bind.set()
    with pytest.raises(asyncio.CancelledError):
        await spawn_task

    assert taskkill_calls[0] == [
        "taskkill",
        "/F",
        "/T",
        "/PID",
        "4321",
    ]
    assert process.killed
    assert process.waited


@pytest.mark.asyncio
async def test_close_claims_the_job_once(monkeypatch) -> None:
    """Concurrent cleanup paths must not close the same handle twice."""
    closed: list[int] = []

    class FakeKernel32:
        @staticmethod
        def CloseHandle(handle: int) -> None:
            closed.append(handle)

    monkeypatch.setattr(pt, "_KERNEL32", FakeKernel32)
    tree = pt.ProcessTree(123)
    assert tree.has_job is True

    await tree.close()
    await tree.close()

    assert closed == [123]
    assert tree.has_job is False
