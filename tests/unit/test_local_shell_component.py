import asyncio
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from astrbot.core.astr_agent_runtime.computer.booters import local as local_booter
from astrbot.core.astr_agent_runtime.computer.booters.local import LocalShellComponent
from astrbot.core.astr_agent_runtime.computer.local_policy import (
    LocalNetworkPolicy,
    LocalSandboxPolicy,
    LocalUnixSocketPolicy,
)
from astrbot.core.utils import runtime_env


def _powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _python_command(code: str) -> str:
    """Build a shell-safe Python command for the current operating system."""
    if os.name == "nt":
        # PowerShell re-parses the whole command text: invoke the executable
        # through the call operator (&) so quoted paths with spaces survive.
        return f"& {_powershell_quote(sys.executable)} -u -c {_powershell_quote(code)}"
    return shlex.join([sys.executable, "-u", "-c", code])


class _FakePopen:
    def __init__(self, stdout: bytes, stderr: bytes = b"", returncode: int = 0):
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode
        self.pid = 12345

    def communicate(self, timeout=None):
        return self._stdout, self._stderr

    def wait(self, timeout=None):
        pass


class _FakeTaskkillResult:
    def __init__(self, returncode: int):
        self.returncode = returncode


def test_local_shell_component_decodes_utf8_output(monkeypatch):
    def fake_run(*args, **kwargs):
        _ = args, kwargs
        return _FakePopen(stdout="技能内容".encode())

    monkeypatch.setattr(subprocess, "Popen", fake_run)

    result = asyncio.run(LocalShellComponent().exec("dummy"))

    assert result["stdout"] == "技能内容"
    assert result["stderr"] == ""
    assert result["exit_code"] == 0


def test_local_shell_component_prefers_utf8_before_windows_locale(
    monkeypatch,
):
    def fake_run(*args, **kwargs):
        _ = args, kwargs
        return _FakePopen(stdout="技能内容".encode())

    monkeypatch.setattr(subprocess, "Popen", fake_run)
    monkeypatch.setattr(local_booter.os, "name", "nt", raising=False)
    monkeypatch.setattr(
        local_booter.locale,
        "getpreferredencoding",
        lambda _do_setlocale=False: "cp936",
    )

    result = asyncio.run(LocalShellComponent().exec("dummy"))

    assert result["stdout"] == "技能内容"
    assert result["stderr"] == ""
    assert result["exit_code"] == 0


def test_trim_incomplete_utf8_keeps_invalid_trailing_byte():
    # A genuinely invalid byte must advance the cursor; trimming it would make
    # every poll return nothing and block later output.
    assert local_booter._trim_incomplete_utf8(b"abc\xff") == b"abc\xff"


def test_trim_incomplete_utf8_drops_truncated_sequence():
    truncated = "中".encode()[:-1]
    assert local_booter._trim_incomplete_utf8(truncated) == b""


def test_trim_incomplete_utf8_consumes_truncated_sequence_at_eof():
    truncated = "中".encode()[:-1]
    assert local_booter._trim_incomplete_utf8(truncated, final=True) == truncated


def test_local_shell_component_uses_windows_locale_for_gbk(monkeypatch):
    def fake_run(*args, **kwargs):
        _ = args, kwargs
        return _FakePopen(stdout="微博热搜".encode("gbk"))

    monkeypatch.setattr(subprocess, "Popen", fake_run)
    monkeypatch.setattr(local_booter.os, "name", "nt", raising=False)
    monkeypatch.setattr(
        local_booter.locale,
        "getpreferredencoding",
        lambda _do_setlocale=False: "cp936",
    )

    result = asyncio.run(LocalShellComponent().exec("dummy"))

    assert result["stdout"] == "微博热搜"
    assert result["stderr"] == ""
    assert result["exit_code"] == 0


def test_local_shell_component_preserves_western_windows_output(monkeypatch):
    def fake_run(*args, **kwargs):
        _ = args, kwargs
        return _FakePopen(stdout="caféA".encode("cp1252"))

    monkeypatch.setattr(subprocess, "Popen", fake_run)
    monkeypatch.setattr(local_booter.os, "name", "nt", raising=False)
    monkeypatch.setattr(
        local_booter.locale,
        "getpreferredencoding",
        lambda _do_setlocale=False: "cp1252",
    )

    result = asyncio.run(LocalShellComponent().exec("dummy"))

    assert result["stdout"] == "caféA"
    assert result["stderr"] == ""
    assert result["exit_code"] == 0


def test_local_shell_component_falls_back_to_utf8_replace(monkeypatch):
    def fake_run(*args, **kwargs):
        _ = args, kwargs
        return _FakePopen(stdout=b"\xffabc")

    monkeypatch.setattr(subprocess, "Popen", fake_run)
    monkeypatch.setattr(local_booter.os, "name", "posix", raising=False)
    monkeypatch.setattr(
        local_booter.locale,
        "getpreferredencoding",
        lambda _do_setlocale=False: "utf-8",
    )

    result = asyncio.run(LocalShellComponent().exec("dummy"))

    assert result["stdout"] == "\ufffdabc"


def test_local_shell_component_falls_back_when_windows_taskkill_fails(monkeypatch):
    class TimeoutPopen:
        pid = 12345

        def __init__(self):
            self.killed = False
            self.wait_timeout = None

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="dummy", timeout=timeout)

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            self.wait_timeout = timeout

    proc = TimeoutPopen()

    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: proc)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: _FakeTaskkillResult(returncode=1),
    )
    monkeypatch.setattr(
        subprocess,
        "CREATE_NEW_PROCESS_GROUP",
        0x00000200,
        raising=False,
    )
    monkeypatch.setattr(local_booter.sys, "platform", "win32")
    monkeypatch.setattr(runtime_env.shutil, "which", lambda _cmd: None)

    with pytest.raises(subprocess.TimeoutExpired):
        asyncio.run(LocalShellComponent().exec("dummy", timeout_seconds=1))

    assert proc.killed
    assert proc.wait_timeout == 5


def test_terminate_process_ignores_windows_process_lookup(monkeypatch):
    class DeadProcess:
        pid = 12345
        returncode = None

        def terminate(self):
            raise ProcessLookupError

        def kill(self):
            raise ProcessLookupError

        async def wait(self):
            self.returncode = 0
            return 0

    monkeypatch.setattr(local_booter.sys, "platform", "win32")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: _FakeTaskkillResult(returncode=1),
    )

    async def scenario() -> None:
        process = DeadProcess()
        session = SimpleNamespace(
            process=process,
            sandboxed=False,
            wait_task=asyncio.create_task(process.wait()),
        )
        await LocalShellComponent()._terminate_process(session)

    asyncio.run(scenario())


def test_terminate_process_ignores_posix_killpg_permission(monkeypatch):
    class DeadProcess:
        pid = 12345
        returncode = None

        def terminate(self):
            raise ProcessLookupError

        def kill(self):
            raise ProcessLookupError

        async def wait(self):
            self.returncode = 0
            return 0

    def fake_killpg(_pid, _sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(local_booter.sys, "platform", "darwin")
    monkeypatch.setattr(local_booter.os, "killpg", fake_killpg, raising=False)

    async def scenario() -> None:
        process = DeadProcess()
        session = SimpleNamespace(
            process=process,
            sandboxed=False,
            wait_task=asyncio.create_task(process.wait()),
        )
        await LocalShellComponent()._terminate_process(session)

    asyncio.run(scenario())


def test_local_shell_component_kills_posix_process_group_on_timeout(monkeypatch):
    """A shell timeout must reap commands spawned by the shell as well."""

    class TimeoutPopen:
        pid = 12345

        def __init__(self):
            self.killed = False
            self.wait_timeout = None

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="dummy", timeout=timeout)

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            self.wait_timeout = timeout

    proc = TimeoutPopen()
    popen_kwargs = {}
    killed_groups = []
    expected_signal = getattr(signal, "SIGKILL", signal.SIGTERM)

    def fake_popen(*_args, **kwargs):
        popen_kwargs.update(kwargs)
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(local_booter.sys, "platform", "linux")
    monkeypatch.setattr(
        local_booter.signal,
        "SIGKILL",
        expected_signal,
        raising=False,
    )
    monkeypatch.setattr(
        local_booter.os,
        "killpg",
        lambda pid, sig: killed_groups.append((pid, sig)),
        raising=False,
    )

    with pytest.raises(subprocess.TimeoutExpired):
        asyncio.run(LocalShellComponent().exec("dummy", timeout_seconds=1))

    assert popen_kwargs["start_new_session"] is True
    assert killed_groups == [(proc.pid, expected_signal)]
    assert proc.killed is False
    assert proc.wait_timeout == 5


def test_local_shell_component_starts_a_windows_process_group(monkeypatch):
    """Windows commands need a group so their complete tree is controllable."""
    popen_kwargs = {}

    def fake_popen(*_args, **kwargs):
        popen_kwargs.update(kwargs)
        return _FakePopen(stdout=b"")

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        subprocess,
        "CREATE_NEW_PROCESS_GROUP",
        0x00000200,
        raising=False,
    )
    monkeypatch.setattr(local_booter.sys, "platform", "win32")
    monkeypatch.setattr(runtime_env.shutil, "which", lambda _cmd: None)

    result = asyncio.run(LocalShellComponent().exec("dummy"))

    assert result["exit_code"] == 0
    assert popen_kwargs["creationflags"] == subprocess.CREATE_NEW_PROCESS_GROUP
    assert "start_new_session" not in popen_kwargs


def test_local_shell_component_prefers_powershell_on_windows(monkeypatch):
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return _FakePopen(stdout=b"")

    monkeypatch.setattr(subprocess, "Popen", fake_run)
    monkeypatch.setattr(local_booter.sys, "platform", "win32")
    monkeypatch.setattr(
        runtime_env.shutil,
        "which",
        lambda cmd: "C:/pwsh.exe" if cmd == "pwsh" else None,
    )

    result = asyncio.run(LocalShellComponent().exec("Get-ChildItem"))

    assert result["exit_code"] == 0
    assert calls[0][0][0] == [
        "pwsh.exe",
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "Get-ChildItem",
    ]
    assert calls[0][1]["shell"] is False


@pytest.mark.asyncio
async def test_managed_shell_uses_powershell_exec_on_windows(monkeypatch, tmp_path):
    calls = []

    class FakeStdout:
        async def read(self, _limit):
            if hasattr(self, "done"):
                return b""
            self.done = True
            return b"done\n"

    class FakeProcess:
        pid = 12345
        returncode = None
        stdin = None
        stdout = FakeStdout()

        async def wait(self):
            self.returncode = 0
            return 0

    async def fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeProcess()

    class FakeTree:
        has_job = True

        @classmethod
        def create(cls, **_kwargs):
            return cls()

        async def arm(self) -> None:
            return None

        async def spawn(self, *args, require_binding=False, **kwargs):
            assert require_binding is True
            kwargs.setdefault("creationflags", 0)
            return await fake_exec(*args, **kwargs)

        def stop(self, process, *, force: bool) -> None:
            return None

        def active_processes(self) -> int:
            return 0

        async def close(self) -> None:
            return None

    monkeypatch.setattr(local_booter.sys, "platform", "win32")
    monkeypatch.setattr(
        runtime_env.shutil,
        "which",
        lambda cmd: "C:/pwsh.exe" if cmd == "pwsh" else None,
    )
    monkeypatch.setattr(local_booter.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(local_booter, "ProcessTree", FakeTree)

    result = await LocalShellComponent().exec_managed(
        "Get-ChildItem",
        owner_id="owner-a",
        cwd=str(tmp_path),
        allowed_root=str(tmp_path),
        yield_time_ms=5_000,
    )

    assert result["status"] == "completed"
    assert result["stdout"] == "done\n"
    assert calls[0][0] == (
        "pwsh.exe",
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "Get-ChildItem",
    )
    assert "creationflags" in calls[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("yield_time_ms", [-1, 300_001])
async def test_managed_shell_rejects_invalid_poll_wait(yield_time_ms):
    with pytest.raises(ValueError, match="must be between 0 and 300000"):
        await LocalShellComponent().poll_session(
            owner_id="owner-a",
            sender_id="user-a",
            session_id="missing",
            yield_time_ms=yield_time_ms,
        )


def test_managed_shell_captures_output_and_supports_incremental_poll(tmp_path):
    async def scenario() -> None:
        shell = LocalShellComponent(session_ttl_seconds=60)
        result = await shell.exec_managed(
            _python_command("print('managed-output')"),
            owner_id="umo-a",
            sender_id="sender-a",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            yield_time_ms=30_000,
        )
        assert result["status"] == "completed"
        assert "managed-output" in result["stdout"]
        assert result["session_closed"] is True
        await shell.shutdown_sessions()

    asyncio.run(scenario())


def test_managed_shell_consumes_a_truncated_tail_after_exit(tmp_path):
    async def scenario() -> None:
        shell = LocalShellComponent(session_ttl_seconds=60)
        result = await shell.exec_managed(
            _python_command(
                r"import sys; sys.stdout.buffer.write(b'abc\xe4\xb8'); "
                "sys.stdout.buffer.flush()"
            ),
            owner_id="owner",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            yield_time_ms=30_000,
        )
        assert result["status"] == "completed"
        assert "abc" in result["stdout"]
        # The trailing incomplete sequence cannot be completed after exit; it
        # must be consumed so the session is not stuck reporting has_more.
        assert result["session_closed"] is True
        await shell.shutdown_sessions()

    asyncio.run(scenario())


def test_managed_shell_owner_isolation_and_write(tmp_path):
    async def scenario() -> None:
        shell = LocalShellComponent(session_ttl_seconds=60)
        result = await shell.exec_managed(
            _python_command(
                "import sys; line=sys.stdin.readline(); print('got:'+line.strip(), flush=True)"
            ),
            owner_id="umo-a",
            sender_id="sender-a",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            yield_time_ms=0,
        )
        session_id = result["session_id"]
        with pytest.raises(ValueError):
            await shell.poll_session(
                owner_id="umo-b",
                sender_id="sender-b",
                session_id=session_id,
            )
        await shell.write_session(
            owner_id="umo-a",
            sender_id="sender-a",
            session_id=session_id,
            chars="hello\n",
        )
        polled = await shell.poll_session(
            owner_id="umo-a",
            sender_id="sender-a",
            session_id=session_id,
            yield_time_ms=5_000,
        )
        assert "got:hello" in polled["stdout"]
        await shell.shutdown_sessions()

    asyncio.run(scenario())


def test_managed_shell_rejects_cwd_outside_allowed_workspace(tmp_path):
    async def scenario() -> None:
        shell = LocalShellComponent()
        with pytest.raises(PermissionError, match="outside the allowed workspace"):
            await shell.exec_managed(
                "pwd",
                owner_id="owner",
                cwd=str(tmp_path / "outside"),
                allowed_root=str(tmp_path / "allowed"),
                yield_time_ms=0,
            )

    asyncio.run(scenario())


def test_managed_shell_enforces_session_count_and_shutdown(tmp_path):
    async def scenario() -> None:
        shell = LocalShellComponent(max_sessions=1, session_ttl_seconds=60)
        first = await shell.exec_managed(
            _python_command("import time; time.sleep(10)"),
            owner_id="owner",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            yield_time_ms=0,
        )
        assert first["status"] == "running"
        with pytest.raises(ValueError, match="session limit"):
            await shell.exec_managed(
                "echo second",
                owner_id="owner",
                cwd=str(tmp_path),
                allowed_root=str(tmp_path),
                yield_time_ms=0,
            )
        await shell.shutdown_sessions()
        assert (await shell.list_sessions("owner"))["sessions"] == []

    asyncio.run(scenario())


def test_sandboxed_session_limit_rejects_before_creating_proxy_lease(tmp_path):
    created = []
    dropped = []

    class FakeLease:
        token = "lease-token"

    class FakeProxy:
        http_socket = tmp_path / "http.sock"
        socks_socket = tmp_path / "socks.sock"
        http_port = 1234
        socks_port = 1235

        def create_lease(self, policy):
            created.append(policy)
            return FakeLease()

        def drop_lease(self, lease):
            dropped.append(lease)

    async def scenario() -> None:
        shell = LocalShellComponent(
            max_sessions=1,
            session_ttl_seconds=60,
            proxy_provider=lambda: FakeProxy(),
        )
        await shell.exec_managed(
            _python_command("import time; time.sleep(10)"),
            owner_id="owner",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            yield_time_ms=0,
        )
        try:
            with pytest.raises(ValueError, match="session limit"):
                await shell.exec_managed(
                    "echo second",
                    owner_id="owner",
                    cwd=str(tmp_path),
                    allowed_root=str(tmp_path),
                    yield_time_ms=0,
                    spec=local_booter.SandboxSpec(
                        workspace=tmp_path,
                        policy=LocalSandboxPolicy(
                            allow_execution=True,
                            filesystem_scope="workspace",
                            network=LocalNetworkPolicy(
                                mode="allowlist",
                                allowed_domains=("example.com",),
                            ),
                            unix_sockets=LocalUnixSocketPolicy(mode="deny"),
                        ),
                    ),
                )
        finally:
            await shell.shutdown_sessions()

    asyncio.run(scenario())
    assert created == []
    assert dropped == []


def test_managed_shell_timeout_marks_session_and_terminates(tmp_path):
    async def scenario() -> None:
        shell = LocalShellComponent(session_ttl_seconds=60)
        result = await shell.exec_managed(
            _python_command("import time; time.sleep(5)"),
            owner_id="owner",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            timeout=1,
            yield_time_ms=0,
        )
        polled = await shell.poll_session(
            owner_id="owner",
            session_id=result["session_id"],
            yield_time_ms=3_000,
        )
        assert polled["status"] == "timed_out"
        await shell.shutdown_sessions()

    asyncio.run(scenario())


def test_managed_shell_output_is_bounded(tmp_path):
    async def scenario() -> None:
        shell = LocalShellComponent(
            max_output_bytes=32,
            session_ttl_seconds=60,
        )
        result = await shell.exec_managed(
            _python_command("print('x' * 100, flush=True)"),
            owner_id="owner",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            yield_time_ms=5_000,
            max_output_chars=1000,
        )
        assert len(result["stdout"].encode()) <= 32
        # The reader can terminate the process at the quota boundary, but a
        # short-lived command may win the race and exit normally.  The quota
        # invariant is the bounded output, not one particular exit status.
        assert result["status"] in {
            "completed",
            "terminated",
            "failed",
            "output_limited",
        }
        await shell.shutdown_sessions()

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_managed_shell_poll_propagates_cancellation_and_shutdowns(tmp_path):
    shell = LocalShellComponent(session_ttl_seconds=60)
    started = await shell.exec_managed(
        _python_command("import time; time.sleep(10)"),
        owner_id="owner",
        runtime_id="runtime-a",
        sender_id="sender-a",
        cwd=str(tmp_path),
        allowed_root=str(tmp_path),
        yield_time_ms=0,
    )
    poll_task = asyncio.create_task(
        shell.poll_session(
            owner_id="owner",
            runtime_id="runtime-a",
            sender_id="sender-a",
            session_id=started["session_id"],
            yield_time_ms=30_000,
        )
    )
    await asyncio.sleep(0)
    poll_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await poll_task

    await shell.shutdown_sessions()
    assert (await shell.list_sessions("owner", runtime_id="runtime-a"))[
        "sessions"
    ] == []


@pytest.mark.asyncio
async def test_exec_managed_skips_blocklist_inside_sandbox(tmp_path, monkeypatch):
    class FakeSandbox:
        async def spawn_shell(self, command, spec, *, env=None):
            raise RuntimeError(f"sandbox-reached:{command}")

    monkeypatch.setattr(local_booter, "create_process_sandbox", lambda: FakeSandbox())
    shell = LocalShellComponent()
    spec = local_booter.SandboxSpec(
        workspace=tmp_path,
        policy=LocalSandboxPolicy(
            allow_execution=True,
            filesystem_scope="workspace",
            network=LocalNetworkPolicy(mode="off"),
            unix_sockets=LocalUnixSocketPolicy(mode="deny"),
        ),
    )
    with pytest.raises(PermissionError, match="Blocked unsafe shell command"):
        await shell.exec_managed(
            "rm -rf workspace-file",
            owner_id="owner",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
        )
    with pytest.raises(RuntimeError, match="sandbox-reached:rm -rf workspace-file"):
        await shell.exec_managed(
            "rm -rf workspace-file",
            owner_id="owner",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            spec=spec,
        )
    with pytest.raises(PermissionError, match="Blocked unsafe shell command"):
        await shell.exec_managed(
            "echo not-allowed",
            owner_id="owner",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            spec=spec,
            command_mode="allowlist",
            commands=("pwd",),
        )
    with pytest.raises(PermissionError, match="Blocked unsafe shell command"):
        await shell.exec_managed(
            "echo custom-blocked",
            owner_id="owner",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            spec=spec,
            command_mode="blocklist",
            commands=("echo custom-blocked",),
        )
    with pytest.raises(RuntimeError, match="sandbox-reached:echo not-allowed"):
        await shell.exec_managed(
            "echo not-allowed",
            owner_id="owner",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            spec=spec,
            command_mode="allowlist",
            commands=("echo not-allowed",),
        )


@pytest.mark.asyncio
async def test_poll_session_keeps_a_truncated_tail_until_the_reader_finishes():
    shell = LocalShellComponent()
    output = tempfile.TemporaryFile(mode="w+b")
    output.write("中".encode()[:2])
    output.flush()
    output_lock = threading.Lock()

    async def finish_reader() -> None:
        await asyncio.sleep(0.05)
        with output_lock:
            output.seek(0, os.SEEK_END)
            output.write("中".encode()[2:])
            output.flush()

    session = local_booter._LocalShellSession(
        session_id="session-a",
        runtime_id="local",
        umo="owner",
        sender_id="",
        creator_is_admin=False,
        sandboxed=False,
        process=SimpleNamespace(returncode=0, pid=12345),
        output_file=output,
        output_lock=output_lock,
        started_at=0.0,
        output_event=asyncio.Event(),
        reader_task=asyncio.create_task(finish_reader()),
        wait_task=asyncio.create_task(asyncio.sleep(0)),
        last_activity=0.0,
    )
    shell._sessions[session.session_id] = session

    result = await shell.poll_session(
        owner_id="owner",
        session_id=session.session_id,
        max_output_chars=100,
    )

    assert result["stdout"] == "中"
    assert result["has_more"] is False


@pytest.mark.asyncio
async def test_windows_shell_spawn_failure_releases_tree_and_output(
    monkeypatch, tmp_path
):
    """A spawn failure closes the armed tree and the output handle."""
    closed = []
    outputs = []

    class FakeTree:
        has_job = True

        @classmethod
        def create(cls, **_kwargs):
            return cls()

        async def arm(self) -> None:
            return None

        async def spawn(self, *args, **kwargs):
            raise OSError("spawn failed")

        async def close(self) -> None:
            closed.append(True)

    original_output = local_booter.tempfile.TemporaryFile

    def capture_output(*args, **kwargs):
        handle = original_output(*args, **kwargs)
        outputs.append(handle)
        return handle

    monkeypatch.setattr(local_booter.sys, "platform", "win32")
    monkeypatch.setattr(local_booter, "resolve_windows_shell", lambda: "pwsh")
    monkeypatch.setattr(local_booter, "ProcessTree", FakeTree)
    monkeypatch.setattr(local_booter.tempfile, "TemporaryFile", capture_output)
    shell = LocalShellComponent()

    with pytest.raises(OSError, match="spawn failed"):
        await shell.exec_managed(
            "Write-Output hi",
            owner_id="spawn-failure",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            yield_time_ms=0,
        )

    assert closed == [True]
    assert outputs and outputs[0].closed
    assert not shell._sessions


@pytest.mark.asyncio
async def test_windows_shell_spawn_failure_closes_output_when_tree_close_fails(
    monkeypatch, tmp_path, caplog
):
    """A failing tree close must not skip output and lease cleanup."""
    closed = []
    outputs = []

    class FakeTree:
        has_job = True

        @classmethod
        def create(cls, **_kwargs):
            return cls()

        async def arm(self) -> None:
            return None

        async def spawn(self, *args, **kwargs):
            raise OSError("spawn failed")

        async def close(self) -> None:
            closed.append(True)
            raise RuntimeError("close failed")

    original_output = local_booter.tempfile.TemporaryFile

    def capture_output(*args, **kwargs):
        handle = original_output(*args, **kwargs)
        outputs.append(handle)
        return handle

    monkeypatch.setattr(local_booter.sys, "platform", "win32")
    monkeypatch.setattr(local_booter, "resolve_windows_shell", lambda: "pwsh")
    monkeypatch.setattr(local_booter, "ProcessTree", FakeTree)
    monkeypatch.setattr(local_booter.tempfile, "TemporaryFile", capture_output)
    shell = LocalShellComponent()

    with caplog.at_level("WARNING"):
        with pytest.raises(OSError, match="spawn failed"):
            await shell.exec_managed(
                "Write-Output hi",
                owner_id="spawn-close-failure",
                cwd=str(tmp_path),
                allowed_root=str(tmp_path),
                yield_time_ms=0,
            )

    assert closed == [True]
    assert outputs and outputs[0].closed
    assert not shell._sessions
    assert "Failed to close the Windows shell process tree" in caplog.text


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="Native Windows job ownership.")
async def test_windows_managed_shell_cleans_children_after_leader_exits(tmp_path):
    import psutil

    child = tmp_path / "job_child.py"
    child.write_text(
        "import os, pathlib, time\n"
        f"marker = pathlib.Path({str(tmp_path / 'child.pid')!r})\n"
        "pending = marker.with_suffix('.tmp')\n"
        "pending.write_text(str(os.getpid()))\n"
        "pending.replace(marker)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    launcher = tmp_path / "job_launcher.py"
    launcher.write_text(
        f"import subprocess, sys\nsubprocess.Popen([sys.executable, {str(child)!r}])\n",
        encoding="utf-8",
    )
    command = "& " + " ".join(
        _powershell_quote(item) for item in (sys.executable, str(launcher))
    )
    shell = LocalShellComponent()
    result = await shell.exec_managed(
        command,
        owner_id="job-test",
        cwd=str(tmp_path),
        allowed_root=str(tmp_path),
        creator_is_admin=True,
        permission_check=lambda: True,
        yield_time_ms=0,
    )
    session = shell._sessions[result["session_id"]]
    child_pid = None
    try:
        for _ in range(500):
            if (
                tmp_path / "child.pid"
            ).exists() and session.process.returncode is not None:
                break
            await asyncio.sleep(0.01)
        child_pid = int((tmp_path / "child.pid").read_text())
        assert session.process.returncode is not None
        assert psutil.pid_exists(child_pid)
        child_process = psutil.Process(child_pid)
        assert not session.reader_task.done()
        await asyncio.wait_for(shell.shutdown_sessions(), 5)
        await asyncio.to_thread(child_process.wait, 5)
        assert session.reader_task.done() and session.output_file.closed
        assert not shell._sessions
    finally:
        if child_pid is not None and psutil.pid_exists(child_pid):
            psutil.Process(child_pid).kill()
        await asyncio.wait_for(shell.shutdown_sessions(), 8)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="Native Windows job ownership.")
async def test_windows_shell_timeout_cleans_children_after_wait_finishes(
    monkeypatch, tmp_path
):
    """Keep enforcing the deadline after the Shell's wait has completed."""
    import psutil

    async def wait_for_leader(process):
        for _ in range(1500):
            if process.returncode is not None:
                return process.returncode
            await asyncio.sleep(0.01)
        raise TimeoutError("Shell leader did not exit")

    clock_offset = 0.0
    real_monotonic = time.monotonic
    monkeypatch.setattr(
        local_booter,
        "time",
        SimpleNamespace(
            time=time.time,
            monotonic=lambda: real_monotonic() + clock_offset,
        ),
    )
    monkeypatch.setattr(asyncio.subprocess.Process, "wait", wait_for_leader)
    marker = tmp_path / "timeout-child.pid"
    launcher = tmp_path / "timeout_launcher.py"
    launcher.write_text(
        "import pathlib, subprocess, sys\n"
        f"marker = pathlib.Path({str(marker)!r})\n"
        "proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "pending = marker.with_suffix('.tmp')\n"
        "pending.write_text(str(proc.pid), encoding='utf-8')\n"
        "pending.replace(marker)\n",
        encoding="utf-8",
    )
    command = "& " + " ".join(
        _powershell_quote(item) for item in (sys.executable, str(launcher))
    )
    shell = LocalShellComponent()
    try:
        result = await asyncio.wait_for(
            shell.exec_managed(
                command,
                owner_id="timeout-test",
                cwd=str(tmp_path),
                allowed_root=str(tmp_path),
                creator_is_admin=True,
                permission_check=lambda: True,
                timeout=30,
                yield_time_ms=0,
            ),
            15,
        )
        session = shell._sessions[result["session_id"]]
        await asyncio.wait_for(asyncio.shield(session.wait_task), 15)
        child_process = psutil.Process(int(marker.read_text(encoding="utf-8")))
        assert session.wait_task.done()
        assert child_process.is_running()
        assert not session.reader_task.done()
        assert not session.timed_out
        # Advance only local_booter's monotonic clock past the 30s deadline so
        # the timeout fires deterministically without racing process startup.
        # poll_session refreshes last_activity in this fork, so let the timeout
        # task observe the expired inactivity window before polling.
        clock_offset = 35.0
        assert session.timeout_task is not None
        await asyncio.wait_for(asyncio.shield(session.timeout_task), 5)
        result = await asyncio.wait_for(
            shell.poll_session(
                owner_id="timeout-test",
                session_id=session.session_id,
            ),
            5,
        )
        assert session.timed_out
        assert result["status"] == "timed_out"
        assert result["session_closed"]
        await asyncio.to_thread(child_process.wait, 5)
        assert session.reader_task.done() and session.output_file.closed
        assert not shell._sessions
    finally:
        await asyncio.wait_for(shell.shutdown_sessions(), 8)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="Native Windows job ownership.")
async def test_windows_managed_shell_rejects_an_unbound_child(monkeypatch, tmp_path):
    """A refused job assignment kills the child instead of registering it."""
    import astrbot.core.utils.process_tree as process_tree_module

    real_kernel = process_tree_module._KERNEL32

    class UnbindableKernel:
        def __getattr__(self, name):
            return getattr(real_kernel, name)

        def OpenProcess(self, *_args):
            return 0

    monkeypatch.setattr(process_tree_module, "_KERNEL32", UnbindableKernel())
    shell = LocalShellComponent()
    marker = tmp_path / "must-not-run"
    command = _python_command(
        f"from pathlib import Path; Path({str(marker)!r}).touch()"
    )

    with pytest.raises(process_tree_module.ProcessTreeBindingError):
        await shell.exec_managed(
            command,
            owner_id="bind-failure",
            cwd=str(tmp_path),
            allowed_root=str(tmp_path),
            yield_time_ms=0,
        )

    assert not marker.exists()
    assert not shell._sessions
