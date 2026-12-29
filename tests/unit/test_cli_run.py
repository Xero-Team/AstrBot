import os
import subprocess
import sys

import pytest
from click.testing import CliRunner

from astrbot.cli.commands import cmd_run


@pytest.mark.parametrize(
    ("flags", "env_reset", "expected"),
    [
        (["--reset-password"], "0", True),
        ([], " True ", True),
        ([], "off", False),
    ],
)
def test_run_forwards_dashboard_password_reset_once(
    monkeypatch, tmp_path, flags, env_reset, expected
):
    (tmp_path / ".astrbot").touch()
    monkeypatch.delenv("ASTRBOT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(cmd_run.DASHBOARD_RESET_PASSWORD_ENV, env_reset)
    original_sys_path = list(sys.path)

    called = False
    calls: list[str] = []

    def fake_bootstrap() -> None:
        calls.append("bootstrap")

    async def fake_run_application(*, reset_password: bool = False) -> None:
        nonlocal called
        called = True
        calls.append("application")
        assert reset_password is expected
        assert cmd_run.DASHBOARD_RESET_PASSWORD_ENV not in os.environ

    monkeypatch.setattr(cmd_run, "_initialize_runtime_bootstrap", fake_bootstrap)
    monkeypatch.setattr(cmd_run, "_run_application", fake_run_application)

    try:
        result = CliRunner().invoke(cmd_run.run, flags)
    finally:
        sys.path[:] = original_sys_path

    assert result.exit_code == 0, result.output
    assert called is True
    assert calls == ["bootstrap", "application"]


def test_run_redacts_sensitive_runtime_traceback(monkeypatch, tmp_path):
    """CLI startup diagnostics must not echo a provider credential."""
    (tmp_path / ".astrbot").touch()
    monkeypatch.delenv("ASTRBOT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)

    def fake_bootstrap() -> None:
        return None

    async def failing_run_application(**kwargs) -> None:
        raise RuntimeError("api_key=super-secret-token")

    monkeypatch.setattr(cmd_run, "_initialize_runtime_bootstrap", fake_bootstrap)
    monkeypatch.setattr(cmd_run, "_run_application", failing_run_application)

    result = CliRunner().invoke(cmd_run.run)

    assert result.exit_code != 0
    assert "super-secret-token" not in result.output
    assert "Runtime failed. See AstrBot logs for details." in result.output


def test_cli_entry_bootstraps_without_importing_core() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import astrbot.cli.__main__; "
            "assert 'astrbot.core' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
