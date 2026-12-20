import os
import shutil
import uuid
import zipfile
from pathlib import Path
from typing import Any

from astrbot import logger
from astrbot.core.utils.error_redaction import redact_sensitive_text, safe_error
from astrbot.core.utils.io import ensure_dir
from astrbot.utils.version_comparator import VersionComparator

from .constants import get_backup_directories

MAX_ARCHIVE_MEMBER_BYTES = 512 * 1024 * 1024


def validate_path_within(target_path: Path, base_dir: Path) -> bool:
    """Validate that a resolved target path stays within its base directory.

    Args:
        target_path: Candidate extraction target.
        base_dir: Allowed root directory for the extracted file.

    Returns:
        True when the resolved target path is inside the resolved base directory.
    """

    try:
        resolved = target_path.resolve(strict=False)
        base_resolved = base_dir.resolve(strict=False)
        return resolved.is_relative_to(base_resolved)
    except OSError, ValueError:
        return False


def import_attachments(
    zf: zipfile.ZipFile,
    attachments: list[dict[str, Any]],
    config_path: str,
) -> int:
    """Import attachment files from the archive.

    Args:
        zf: Backup archive.
        attachments: Attachment metadata rows from the main database backup.
        config_path: Runtime config file path used to locate the data directory.

    Returns:
        The number of successfully restored attachment files.
    """

    count = 0
    attachments_dir = Path(config_path).parent / "attachments"
    attachments_dir.mkdir(parents=True, exist_ok=True)
    attachment_targets = _build_attachment_targets(attachments)

    for name in list_directory_archive_files(zf, "files/attachments/"):
        try:
            original_path = attachment_targets.get(Path(name).stem)
            target_name = (
                original_path.name if original_path is not None else Path(name).name
            )
            target_path = attachments_dir / target_name
            if not validate_path_within(target_path, attachments_dir):
                logger.warning("附件路径越界，已跳过")
                continue

            _extract_archive_member(zf, name, target_path)
            count += 1
        except Exception as exc:
            logger.warning("导入附件失败: %s", safe_error("", exc))

    return count


def import_directories(
    zf: zipfile.ZipFile,
    manifest: dict[str, Any],
    add_warning: Any,
) -> dict[str, int]:
    """Import backed-up directories such as plugins and plugin data.

    Args:
        zf: Backup archive.
        manifest: Backup manifest.
        add_warning: Callback used to record non-fatal import warnings.

    Returns:
        Per-directory imported file counts.
    """

    dir_stats: dict[str, int] = {}
    if VersionComparator.compare_version(manifest.get("version", "1.0"), "1.1") < 0:
        logger.info("备份版本不支持目录备份，跳过目录导入")
        return dir_stats

    backup_directories = get_backup_directories()
    for dir_name in manifest.get("directories") or []:
        target_dir_str = backup_directories.get(dir_name)
        if target_dir_str is None:
            add_warning(f"未知的目录类型: {redact_sensitive_text(str(dir_name))}")
            continue

        archive_prefix = f"directories/{dir_name}/"
        dir_files = list_directory_archive_files(zf, archive_prefix)
        if not dir_files:
            continue

        target_dir = Path(target_dir_str)
        backup_path = None
        keep_backup = False
        try:
            backup_path = backup_existing_directory(target_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            file_count = extract_directory_files(
                zf,
                dir_files,
                archive_prefix,
                target_dir,
                add_warning,
                fail_on_error=True,
            )
            dir_stats[dir_name] = file_count
            logger.debug("导入目录完成: %d 个文件", file_count)
        except Exception as exc:
            logger.warning("导入目录失败: %s", safe_error("", exc))
            add_warning("导入目录失败")
            dir_stats[dir_name] = 0
            if backup_path is not None and backup_path.exists():
                if target_dir.exists():
                    shutil.rmtree(target_dir, ignore_errors=True)
                try:
                    shutil.move(str(backup_path), str(target_dir))
                except OSError as restore_exc:
                    keep_backup = True
                    logger.error(
                        "恢复原目录失败，备份保留在 %s: %s",
                        backup_path,
                        safe_error("", restore_exc),
                    )
                else:
                    backup_path = None
        finally:
            if not keep_backup and backup_path is not None and backup_path.exists():
                shutil.rmtree(backup_path, ignore_errors=True)

    return dir_stats


def list_directory_archive_files(zf: zipfile.ZipFile, archive_prefix: str) -> list[str]:
    return [
        name
        for name in zf.namelist()
        if name.startswith(archive_prefix) and name != archive_prefix
    ]


def _extract_archive_member(
    zf: zipfile.ZipFile,
    name: str,
    target_path: Path,
) -> None:
    info = zf.getinfo(name)
    if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
        raise ValueError("archive member exceeds the size limit")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with zf.open(name) as src, open(temporary, "wb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        os.replace(temporary, target_path)
    finally:
        temporary.unlink(missing_ok=True)


def backup_existing_directory(target_dir: Path) -> Path | None:
    if not target_dir.exists():
        return None

    backup_path = target_dir.with_name(f".{target_dir.name}.bak-{uuid.uuid4().hex[:8]}")
    shutil.move(str(target_dir), str(backup_path))
    logger.debug("已备份现有目录")
    return backup_path


def extract_directory_files(
    zf: zipfile.ZipFile,
    dir_files: list[str],
    archive_prefix: str,
    target_dir: Path,
    add_warning: Any,
    *,
    fail_on_error: bool = False,
) -> int:
    file_count = 0
    failed = 0
    for name in dir_files:
        try:
            rel_path = name[len(archive_prefix) :]
            if not rel_path:
                continue

            target_path = target_dir / rel_path
            if not validate_path_within(target_path, target_dir):
                add_warning("文件路径越界，已跳过")
                failed += 1
                continue

            if zf.getinfo(name).is_dir():
                ensure_dir(target_path)
                continue

            _extract_archive_member(zf, name, target_path)
            file_count += 1
        except Exception as exc:
            failed += 1
            logger.warning("导入文件失败: %s", safe_error("", exc))
            add_warning("导入文件失败")
    if fail_on_error and failed:
        raise RuntimeError(f"{failed} directory entries could not be imported")
    return file_count


def _build_attachment_targets(
    attachments: list[dict[str, Any]],
) -> dict[str, Path]:
    targets: dict[str, Path] = {}
    for attachment in attachments:
        attachment_id = attachment.get("attachment_id")
        original_path = attachment.get("path")
        if (
            isinstance(attachment_id, str)
            and attachment_id
            and attachment_id not in targets
            and isinstance(original_path, str)
            and original_path
        ):
            targets[attachment_id] = Path(original_path)
    return targets
