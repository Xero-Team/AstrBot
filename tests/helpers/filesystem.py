"""Filesystem capability probes for platform-portable tests."""

from pathlib import Path


def is_case_insensitive_filesystem(directory: Path) -> bool:
    """Return whether ``directory`` lives on a case-insensitive filesystem."""
    probe = directory / ".astrbot-case-probe"
    probe.write_text("", encoding="utf-8")
    try:
        return (directory / ".ASTRBOT-CASE-PROBE").exists()
    finally:
        probe.unlink(missing_ok=True)
