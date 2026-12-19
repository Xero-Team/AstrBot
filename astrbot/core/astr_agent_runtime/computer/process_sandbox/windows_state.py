"""Windows sandbox runtime paths and startup readiness state."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import win32api

from astrbot.core.utils.runtime_env import resolve_windows_shell

_attempted = False
_ready = False
_error = (
    "Windows sandbox initialization has not run. Restart AstrBot with Local enabled."
)


def shell_path() -> Path:
    """Return the installed PowerShell executable.

    Returns:
        PowerShell 7 when available, otherwise Windows PowerShell.
    """
    if resolve_windows_shell() == "pwsh.exe":
        pwsh = shutil.which("pwsh.exe")
        if pwsh is not None:
            return Path(pwsh).resolve()
    return (
        Path(win32api.GetSystemDirectory()) / "WindowsPowerShell/v1.0/powershell.exe"
    ).resolve()


def runtime_paths() -> tuple[Path, ...]:
    """Collect runtime directories that sandbox processes need to read.

    Returns:
        Existing Python and PowerShell directories, excluding Windows itself.
    """
    windows = Path(win32api.GetWindowsDirectory()).resolve()
    paths = {
        Path(sys.prefix).resolve(),
        Path(sys.base_prefix).resolve(),
        Path(sys.executable).resolve().parent,
        shell_path().parent,
    }
    return tuple(
        sorted(p for p in paths if p.is_dir() and not p.is_relative_to(windows))
    )


def require_windows_sandbox_ready() -> None:
    """Fail closed without ever requesting elevation from a tool call.

    Raises:
        RuntimeError: If startup preparation has not succeeded.
    """
    if not _ready:
        raise RuntimeError(_error)
