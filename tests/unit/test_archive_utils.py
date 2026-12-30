import errno
import zipfile
from pathlib import Path

import pytest

from astrbot import logger
from astrbot.core.utils.archive import (
    RollbackError,
    _exists,
    _publish_move,
    _raise_rollback_error,
    _remove_path,
    is_macos_metadata,
    replace_dir_with_rollback,
    safe_extract_zip,
    staging_dir,
)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("", True),
        ("__MACOSX", True),
        ("__MACOSX/skill/SKILL.md", True),
        (".DS_Store", True),
        ("folder/.DS_Store", True),
        ("folder/SKILL.md", False),
        ("folder/__MACOSX.txt", False),
    ],
)
def test_is_macos_metadata_detects_finder_entries(path: str, expected: bool) -> None:
    assert is_macos_metadata(path) is expected


def test_safe_extract_zip_rejects_unicode_normalization_collisions(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "collision.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("caf\u00e9/SKILL.md", "nfc")
        zf.writestr("cafe\u0301/SKILL.md", "nfd")

    with zipfile.ZipFile(archive) as zf:
        with pytest.raises(ValueError, match="Case-conflicting archive directory"):
            safe_extract_zip(zf, tmp_path / "out")


def test_safe_extract_zip_rejects_normalized_duplicate_files(tmp_path: Path) -> None:
    archive = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("caf\u00e9.txt", "nfc")
        zf.writestr("cafe\u0301.txt", "nfd")

    with zipfile.ZipFile(archive) as zf:
        with pytest.raises(ValueError, match="Duplicate or conflicting archive entry"):
            safe_extract_zip(zf, tmp_path / "out")


def test_exists_detects_dangling_symlink(tmp_path: Path) -> None:
    link = tmp_path / "dangling"
    link.symlink_to(tmp_path / "missing")

    assert _exists(link) is True


def test_replace_dir_with_rollback_restores_original_on_failure(tmp_path: Path) -> None:
    target = tmp_path / "target"
    staged = tmp_path / "staged"
    backup = tmp_path / "backup" / "previous"
    target.mkdir()
    (target / "old.txt").write_text("old", encoding="utf-8")
    staged.mkdir()
    (staged / "new.txt").write_text("new", encoding="utf-8")

    with pytest.raises(RuntimeError, match="boom"):
        with replace_dir_with_rollback(staged, target, backup_dir=backup, label="Test"):
            raise RuntimeError("boom")

    assert (target / "old.txt").read_text(encoding="utf-8") == "old"
    assert not (target / "new.txt").exists()
    assert (staged / "new.txt").read_text(encoding="utf-8") == "new"
    assert not backup.exists()


def test_raise_rollback_error_survives_broken_logger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_critical(*args: object, **kwargs: object) -> None:
        raise RuntimeError("log failure")

    monkeypatch.setattr(logger, "critical", failing_critical)
    cause = ValueError("cause")
    with pytest.raises(RollbackError, match="rollback message") as excinfo:
        _raise_rollback_error("failed: %s", "rollback message", cause, "detail")

    assert excinfo.value.__cause__ is cause


def test_publish_move_falls_back_to_copy_on_exdev(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    (src / "file.txt").write_text("content", encoding="utf-8")
    original_replace = Path.replace
    calls = 0

    def fake_replace(self: Path, target: Path) -> Path:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(errno.EXDEV, "cross-device link")
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", fake_replace)

    assert _publish_move(src, dst) is True
    assert (dst / "file.txt").read_text(encoding="utf-8") == "content"
    assert (src / "file.txt").read_text(encoding="utf-8") == "content"

    _remove_path(src)
    assert not src.exists()


def test_staging_dir_is_kept_after_rollback_error(tmp_path: Path) -> None:
    root: Path | None = None
    with pytest.raises(RollbackError):
        with staging_dir(tmp_path, ".stage-") as (root, _):
            raise RollbackError("keep backup")

    assert root is not None
    assert root.exists()
