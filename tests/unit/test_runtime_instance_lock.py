import logging
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import pytest
from click.testing import CliRunner
from filelock import Timeout

from astrbot.application import ApplicationOptions, run_application
from astrbot.cli.commands import cmd_init, cmd_run
from astrbot.runtime_instance_lock import (
    LOCK_FILENAME,
    RuntimeInstanceLockHeld,
    directory_lock_supported,
    runtime_instance_lock,
    runtime_instance_lock_path,
)

_HOLD_LOCK_SCRIPT = """
from pathlib import Path
import sys
import time

from astrbot.runtime_instance_lock import runtime_instance_lock

with runtime_instance_lock(Path(sys.argv[1]), timeout=5):
    print("held", flush=True)
    time.sleep(60)
"""


@contextmanager
def hold_runtime_instance_lock(data_dir: Path) -> Iterator[None]:
    """Hold the instance lock in a child process until the context exits."""
    data_dir.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen(
        [sys.executable, "-c", _HOLD_LOCK_SCRIPT, str(data_dir)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        ready = process.stdout.readline()
        if process.poll() is not None or "held" not in ready:
            stderr = process.stderr.read() if process.stderr else ""
            raise AssertionError(
                f"lock holder failed: stdout={ready!r} stderr={stderr!r}"
            )
        yield
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def test_second_process_times_out_on_the_same_data_dir(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    with hold_runtime_instance_lock(data_dir):
        with pytest.raises(RuntimeInstanceLockHeld) as excinfo:
            with runtime_instance_lock(data_dir, timeout=0.05):
                pass
        assert excinfo.value.lock_path == runtime_instance_lock_path(data_dir)


def test_leftover_lock_file_is_still_acquirable(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    lock_path = runtime_instance_lock_path(data_dir)
    lock_path.write_text("stale", encoding="utf-8")

    with runtime_instance_lock(data_dir, timeout=0.05):
        assert lock_path.exists()
    assert lock_path.exists()


def test_timeout_after_acquire_is_not_rewritten(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    caught: Timeout | None = None
    try:
        with runtime_instance_lock(data_dir, timeout=0.05):
            raise Timeout("other.lock")
    except RuntimeInstanceLockHeld:
        pytest.fail("held-section Timeout was rewritten as RuntimeInstanceLockHeld")
    except Timeout as exc:
        caught = exc
    assert caught is not None
    assert caught.lock_file == "other.lock"


@pytest.mark.skipif(
    not directory_lock_supported(),
    reason="data-directory flock is POSIX-only",
)
def test_unlinked_lock_file_does_not_admit_second_instance(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    lock_path = runtime_instance_lock_path(data_dir)
    with hold_runtime_instance_lock(data_dir):
        lock_path.unlink()
        with pytest.raises(RuntimeInstanceLockHeld) as excinfo:
            with runtime_instance_lock(data_dir, timeout=0.05):
                pass
        assert excinfo.value.lock_path == lock_path


def test_lock_path_is_under_the_data_directory(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    assert runtime_instance_lock_path(data_dir) == data_dir / LOCK_FILENAME


@pytest.mark.skipif(
    not directory_lock_supported(),
    reason="data-directory flock is POSIX-only",
)
def test_unlock_failure_is_observable_at_debug(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    class _FakeFcntl:
        LOCK_EX = 2
        LOCK_NB = 4
        LOCK_UN = 8

        def __init__(self) -> None:
            self.calls: list[int] = []

        def flock(self, _fd: int, operation: int) -> None:
            self.calls.append(operation)
            if operation == self.LOCK_UN:
                raise OSError("unlock failed")

    fake = _FakeFcntl()
    monkeypatch.setattr("astrbot.runtime_instance_lock.fcntl", fake)

    with caplog.at_level(logging.DEBUG, logger="astrbot"):
        with runtime_instance_lock(data_dir, timeout=0.05):
            pass

    assert fake.calls == [fake.LOCK_EX | fake.LOCK_NB, fake.LOCK_UN]
    assert "Failed to unlock the runtime data directory" in caplog.text


@pytest.mark.asyncio
async def test_run_application_exits_before_services_when_lock_held(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(
        "astrbot.application.prepare_runtime_environment",
        mock.Mock(
            side_effect=AssertionError(
                "runtime path setup must not run while the lock is held"
            )
        ),
    )
    monkeypatch.setattr(
        "astrbot.application.get_astrbot_data_path", lambda: str(data_dir)
    )
    monkeypatch.setattr("astrbot.runtime_instance_lock.LOCK_TIMEOUT_SECONDS", 0.05)

    async def fake_resolve_dashboard_assets(webui_dir: str | None = None) -> str | None:
        raise AssertionError("dashboard resolution must not run while the lock is held")

    monkeypatch.setattr(
        "astrbot.application.resolve_dashboard_assets",
        fake_resolve_dashboard_assets,
    )
    monkeypatch.setattr(
        "astrbot.application.create_runtime_services",
        mock.Mock(
            side_effect=AssertionError(
                "runtime services must not start while the lock is held"
            )
        ),
    )

    with (
        hold_runtime_instance_lock(data_dir),
        caplog.at_level(logging.ERROR, logger="astrbot"),
        pytest.raises(RuntimeInstanceLockHeld) as excinfo,
    ):
        await run_application(ApplicationOptions())

    assert excinfo.value.lock_path == runtime_instance_lock_path(data_dir)
    assert str(runtime_instance_lock_path(data_dir)) not in caplog.text
    assert "[REDACTED_PATH]" in caplog.text
    assert "already owns this data directory" in caplog.text


def test_cmd_run_source_does_not_construct_filelock() -> None:
    source = Path(cmd_run.__file__).read_text(encoding="utf-8")
    assert "FileLock" not in source
    assert "from filelock" not in source


def test_cmd_run_fails_when_runtime_lock_held(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (tmp_path / ".astrbot").touch()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    monkeypatch.setattr(cmd_run, "_initialize_runtime_bootstrap", lambda: None)
    monkeypatch.setattr("astrbot.runtime_instance_lock.LOCK_TIMEOUT_SECONDS", 0.05)
    original_sys_path = list(sys.path)
    original_cli = os.environ.get("ASTRBOT_CLI")

    try:
        with (
            hold_runtime_instance_lock(data_dir),
            caplog.at_level(logging.ERROR, logger="astrbot"),
        ):
            result = CliRunner().invoke(cmd_run.run)
    finally:
        sys.path[:] = original_sys_path
        if original_cli is None:
            os.environ.pop("ASTRBOT_CLI", None)
        else:
            os.environ["ASTRBOT_CLI"] = original_cli

    assert result.exit_code == 1
    assert str(runtime_instance_lock_path(data_dir)) in result.output
    assert "another instance is running" in result.output
    assert str(runtime_instance_lock_path(data_dir)) not in caplog.text
    assert "[REDACTED_PATH]" in caplog.text
    assert "already owns this data directory" in caplog.text


def test_cmd_init_fails_when_runtime_lock_held(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv(cmd_init.DASHBOARD_INITIAL_PASSWORD_ENV, raising=False)
    monkeypatch.setattr(
        "astrbot.cli.utils.basic.get_astrbot_root",
        lambda: tmp_path,
    )
    monkeypatch.setattr("astrbot.runtime_instance_lock.LOCK_TIMEOUT_SECONDS", 0.05)
    data_dir = tmp_path / "data"

    with hold_runtime_instance_lock(data_dir):
        result = CliRunner().invoke(cmd_init.init, ["--yes"])

    assert result.exit_code != 0
    assert "Cannot acquire lock file" in result.output
    assert not (tmp_path / ".astrbot").exists()
