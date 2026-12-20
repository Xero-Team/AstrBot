import json
import zipfile
from dataclasses import dataclass
from typing import Any

from astrbot.core.config.default import VERSION
from astrbot.utils.version_comparator import VersionComparator


@dataclass(frozen=True)
class VersionCheckResult:
    status: str
    can_import: bool
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "can_import": self.can_import,
            "message": self.message,
        }


class ManifestLoadError(ValueError):
    """Raised when the backup manifest is missing or invalid."""


def get_major_version(version_str: str) -> str:
    """Extract the major.minor portion of a version string.

    Args:
        version_str: Version string such as ``4.9.1`` or ``v4.10.0-beta``.

    Returns:
        The normalized major version string.
    """

    if not version_str:
        return "0.0"

    version = version_str.lower().replace("v", "").split("-")[0].split("+")[0]
    parts = [part for part in version.split(".") if part]
    if not parts:
        return "0.0"

    major = parts[0]
    minor = parts[1] if len(parts) > 1 else "0"
    return f"{major}.{minor}"


def load_manifest(zf: zipfile.ZipFile) -> dict[str, Any]:
    """Load and parse the backup manifest.

    Args:
        zf: Backup archive.

    Returns:
        The decoded manifest payload.

    Raises:
        ManifestLoadError: If the manifest is missing or malformed.
    """

    try:
        return json.loads(zf.read("manifest.json"))
    except KeyError as exc:
        raise ManifestLoadError(
            "备份文件缺少 manifest.json，不是有效的 AstrBot 备份"
        ) from exc
    except json.JSONDecodeError as exc:
        raise ManifestLoadError(f"manifest.json 格式错误: {exc}") from exc


def build_backup_summary(
    manifest: dict[str, Any],
    archive_names: set[str] | None = None,
) -> dict[str, Any]:
    """Validate manifest summary fields and build the pre-check summary.

    Args:
        manifest: Parsed backup manifest.
        archive_names: Optional archive member names used to infer content flags
            for older manifests that predate ``has_config`` and
            ``has_knowledge_bases``.

    Returns:
        A frontend-friendly summary of the backup content.

    Raises:
        ValueError: If any manifest summary field has an invalid type.
    """

    tables = manifest.get("tables")
    if tables is None:
        tables = {}
    statistics = manifest.get("statistics")
    if statistics is None:
        statistics = {}
    directories = manifest.get("directories")
    if directories is None:
        directories = []

    if (
        not isinstance(tables, dict)
        or not isinstance(statistics, dict)
        or not isinstance(directories, list)
        or not all(isinstance(entry, str) for entry in directories)
        or len(set(directories)) != len(directories)
    ):
        raise ValueError("manifest.json summary fields have invalid types")

    if "main_db" in tables and tables["main_db"] is not None:
        declared_main = tables["main_db"]
        if not isinstance(declared_main, list) or not all(
            isinstance(table, str) for table in declared_main
        ):
            raise ValueError("manifest.json tables.main_db must be a list of strings")

    raw_has_kb = manifest.get("has_knowledge_bases")
    raw_has_config = manifest.get("has_config")
    if raw_has_kb is not None and not isinstance(raw_has_kb, bool):
        raise ValueError("manifest.json has_knowledge_bases must be boolean")
    if raw_has_config is not None and not isinstance(raw_has_config, bool):
        raise ValueError("manifest.json has_config must be boolean")

    names = set(archive_names or ())
    checksums = manifest.get("checksums")
    if isinstance(checksums, dict):
        names.update(name for name in checksums if isinstance(name, str))

    kb_stats = statistics.get("kb_metadata")
    if raw_has_kb is None:
        has_knowledge_bases = (
            bool(tables.get("kb_documents"))
            or bool(isinstance(kb_stats, dict) and kb_stats.get("knowledge_bases"))
            or any(
                name.startswith("databases/kb_")
                and name != "databases/kb_metadata.json"
                for name in names
            )
        )
    else:
        has_knowledge_bases = raw_has_kb

    if raw_has_config is None:
        has_config = (
            "config/cmd_config.json" in names or "config/mcp_server.json" in names
        )
    else:
        has_config = raw_has_config

    return {
        "tables": list(tables.keys()),
        "has_knowledge_bases": has_knowledge_bases,
        "has_config": has_config,
        "directories": directories,
    }


def check_version_compatibility(
    backup_version: str,
    current_version: str = VERSION,
) -> VersionCheckResult:
    """Check whether a backup version can be imported.

    Args:
        backup_version: Version recorded in the backup manifest.
        current_version: Current AstrBot version.

    Returns:
        A structured compatibility result.
    """

    if not backup_version:
        return VersionCheckResult(
            status="major_diff",
            can_import=False,
            message="备份文件缺少版本信息",
        )

    backup_major = get_major_version(backup_version)
    current_major = get_major_version(current_version)
    if VersionComparator.compare_version(backup_major, current_major) != 0:
        return VersionCheckResult(
            status="major_diff",
            can_import=False,
            message=(
                f"主版本不兼容: 备份版本 {backup_version}, 当前版本 {current_version}。"
                "跨主版本导入可能导致数据损坏，请使用相同主版本的 AstrBot。"
            ),
        )

    if VersionComparator.compare_version(backup_version, current_version) != 0:
        return VersionCheckResult(
            status="minor_diff",
            can_import=True,
            message=f"小版本差异: 备份版本 {backup_version}, 当前版本 {current_version}。",
        )

    return VersionCheckResult(
        status="match",
        can_import=True,
        message="版本匹配",
    )
