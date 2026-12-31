import os
import re
import stat
import zipfile
from pathlib import Path

import yaml

from astrbot import logger
from astrbot.core.utils.archive import (
    is_macos_metadata,
    normalize_zip_entry,
    read_zip_member_bytes,
    replace_dir_with_rollback,
    safe_extract_zip,
    staging_dir,
)
from astrbot.core.utils.astrbot_path import (
    get_astrbot_plugin_path,
    get_astrbot_system_tmp_path,
)
from astrbot.core.utils.io import ensure_dir
from astrbot.core.utils.outbound_http import PLUGIN_DOWNLOAD_URL

from ..star.star import StarMetadata
from ..zip_updator import RepoZipUpdator

PLUGIN_METADATA_FILENAME = "metadata.yaml"
PLUGIN_METADATA_REQUIRED_FIELDS = ("name", "desc", "version", "author")
PLUGIN_METADATA_MAX_BYTES = 1024 * 1024


class PluginUpdator(RepoZipUpdator):
    def __init__(self, repo_mirror: str = "", verify: str | bool | None = None) -> None:
        super().__init__(repo_mirror, verify=verify)
        self.plugin_store_path = get_astrbot_plugin_path()

    def get_plugin_store_path(self) -> str:
        return self.plugin_store_path

    async def install(
        self,
        repo_url: str,
        proxy="",
        download_url: str = "",
        *,
        target_dir: Path | None = None,
    ) -> str:
        """Download or clone a plugin into a new directory.

        Args:
            repo_url: Plugin repository URL.
            proxy: Optional proxy prefix for repository downloads.
            download_url: Optional archive URL to use instead of the repository.
            target_dir: Staging destination supplied by the plugin manager.

        Returns:
            Path to the extracted or cloned plugin.

        Raises:
            Exception: If the destination exists or downloading or validation fails.
        """
        store_root = os.path.normpath(self.plugin_store_path)
        if target_dir is not None:
            plugin_path = os.path.normpath(str(target_dir))
            staging_root = os.path.normpath(get_astrbot_system_tmp_path())
            if plugin_path.startswith(store_root):
                allowed_root = store_root
            elif plugin_path.startswith(staging_root):
                allowed_root = staging_root
            else:
                raise Exception("安装失败：目标目录不合法。")
            if plugin_path != allowed_root and not plugin_path.startswith(
                allowed_root + os.sep
            ):
                raise Exception("安装失败：目标目录不合法。")
            if download_url:
                repo_name = Path(plugin_path).name
            else:
                _, repo_name, _ = self.parse_github_url(repo_url)
                repo_name = self.format_name(repo_name)
                if os.sep in repo_name or (os.altsep and os.altsep in repo_name):
                    raise Exception("安装失败：仓库名不合法。")
        else:
            _, repo_name, _ = self.parse_github_url(repo_url)
            repo_name = self.format_name(repo_name)
            if os.sep in repo_name or (os.altsep and os.altsep in repo_name):
                raise Exception("安装失败：仓库名不合法。")
            plugin_path = os.path.normpath(os.path.join(store_root, repo_name))
            if not plugin_path.startswith(store_root):
                raise Exception("安装失败：目标目录不合法。")
            if plugin_path != store_root and not plugin_path.startswith(
                store_root + os.sep
            ):
                raise Exception("安装失败：目标目录不合法。")
        replace_existing = False
        requested_name = Path(plugin_path).name
        if target_dir is not None:
            if os.path.exists(plugin_path):
                raise Exception(f"安装失败：目录 {requested_name} 已存在。")
        else:
            parent_dir = os.path.dirname(plugin_path)
            try:
                entries = os.listdir(parent_dir)
            except OSError:
                entries = []
            if requested_name in entries:
                raise Exception(f"安装失败：目录 {requested_name} 已存在。")
            case_variants = [
                entry
                for entry in entries
                if entry != requested_name
                and entry.casefold() == requested_name.casefold()
            ]
            if len(case_variants) > 1:
                raise Exception(f"安装失败：存在多个大小写变体目录 {requested_name}。")
            case_variant = case_variants[0] if case_variants else None
            if case_variant is not None:
                variant_path = os.path.join(parent_dir, case_variant)
                existing_path = (
                    plugin_path if os.path.exists(plugin_path) else variant_path
                )
                existing_entry = Path(existing_path)
                try:
                    variant_is_directory = stat.S_ISDIR(os.lstat(existing_path).st_mode)
                except OSError:
                    variant_is_directory = False
                if (
                    not variant_is_directory
                    or existing_entry.is_junction()
                    or existing_entry.is_mount()
                ):
                    raise Exception(f"安装失败：目录 {requested_name} 已存在。")
                if os.path.exists(plugin_path):
                    # Case-insensitive filesystem alias of the same entry.
                    if not os.path.samefile(variant_path, plugin_path):
                        raise Exception(f"安装失败：目录 {requested_name} 已存在。")
                else:
                    # Case-sensitive filesystem: replace the existing variant
                    # entry instead of creating a duplicate generation.
                    plugin_path = os.path.normpath(variant_path)
                    repo_name = Path(plugin_path).name
                replace_existing = True
            elif os.path.exists(plugin_path):
                raise Exception(f"安装失败：目录 {requested_name} 已存在。")
        archive_path = plugin_path + ".zip"
        if download_url:
            logger.info("Downloading plugin archive for %s", repo_name)
            await self._download_file(
                download_url,
                archive_path,
                policy=PLUGIN_DOWNLOAD_URL,
            )
        else:
            await self.download_from_repo_url(plugin_path, repo_url, proxy)
        try:
            if not replace_existing:
                self.unzip_file(archive_path, plugin_path)
                return plugin_path

            archive_name = self._plugin_archive_name(archive_path)
            existing_name = self._installed_plugin_name(plugin_path)
            if (
                not archive_name
                or not existing_name
                or archive_name.casefold() != existing_name.casefold()
            ):
                raise Exception(f"安装失败：目录 {requested_name} 已存在。")

            ensure_dir(store_root)
            with staging_dir(
                Path(store_root),
                ".plugin-install-",
                backup_name="previous-plugin",
            ) as (staging_root, backup_plugin):
                staged_path = str(staging_root / repo_name)
                self.unzip_file(archive_path, staged_path)
                with replace_dir_with_rollback(
                    Path(staged_path),
                    Path(plugin_path),
                    backup_dir=backup_plugin,
                    label=f"Plugin '{repo_name}'",
                ):
                    pass
            return plugin_path
        finally:
            try:
                os.remove(archive_path)
            except OSError:
                # Best-effort cleanup of the downloaded plugin archive.
                pass

    async def update(
        self,
        plugin: StarMetadata,
        proxy="",
        download_url: str = "",
        repo_url: str = "",
        *,
        target_dir: Path | None = None,
    ) -> str:
        """Download and extract a plugin update without discarding the old copy.

        Args:
            plugin: Installed plugin metadata.
            proxy: Optional proxy prefix for repository downloads.
            download_url: Optional archive URL to use instead of the repository.
            repo_url: Optional explicit repository URL.
            target_dir: Staging destination. When omitted, the update is applied
                atomically in place with a temporary backup.

        Returns:
            Path containing the extracted update.

        Raises:
            Exception: If downloading, validation, or extraction fails.
        """
        repo_url = str(repo_url or "").strip() or str(plugin.repo or "").strip()

        if not repo_url and not download_url:
            raise Exception(
                f"Plugin {plugin.name} does not specify a repository URL or download URL."
            )

        if not plugin.root_dir_name:
            raise Exception(
                f"Plugin {plugin.name} does not specify a root directory name."
            )

        plugin_path = os.path.join(self.plugin_store_path, plugin.root_dir_name)

        if target_dir is not None:
            staged_path = os.path.normpath(str(target_dir))
            store_root = os.path.normpath(self.plugin_store_path)
            staging_root = os.path.normpath(get_astrbot_system_tmp_path())
            allowed_root = (
                store_root
                if staged_path.startswith(store_root)
                else staging_root
                if staged_path.startswith(staging_root)
                else None
            )
            if allowed_root is None or (
                staged_path != allowed_root
                and not staged_path.startswith(allowed_root + os.sep)
            ):
                raise Exception("更新失败：目标目录不合法。")
            archive_path = staged_path + ".zip"
        else:
            staged_path = ""
            archive_path = plugin_path + ".zip"

        logger.info(
            f"Updating plugin at path: {plugin_path}, repository URL: {repo_url}",
        )
        if download_url:
            logger.info("Downloading plugin update archive for %s", plugin.name)
            await self._download_file(
                download_url,
                archive_path,
                policy=PLUGIN_DOWNLOAD_URL,
            )
        elif repo_url:
            await self.download_from_repo_url(
                staged_path or plugin_path, repo_url, proxy=proxy
            )

        try:
            self.validate_plugin_archive(archive_path)

            if target_dir is not None:
                self.unzip_file(archive_path, staged_path)
                return staged_path

            ensure_dir(self.plugin_store_path)
            with staging_dir(
                Path(self.plugin_store_path),
                ".plugin-update-",
                backup_name="previous-plugin",
            ) as (staging_root, backup_plugin):
                extracted_path = str(staging_root / os.path.basename(plugin_path))
                self.unzip_file(archive_path, extracted_path)
                with replace_dir_with_rollback(
                    Path(extracted_path),
                    Path(plugin_path),
                    backup_dir=backup_plugin,
                    label=f"Plugin '{plugin.name}'",
                ):
                    pass
            return plugin_path
        finally:
            try:
                os.remove(archive_path)
            except OSError:
                # Best-effort cleanup of the downloaded plugin archive.
                pass

    @classmethod
    def _plugin_archive_name(cls, zip_path: str) -> str | None:
        """Return the metadata plugin name declared by an archive."""
        try:
            inspection = cls.inspect_plugin_archive(zip_path)
        except ValueError:
            return None
        metadata = inspection.get("metadata")
        if not isinstance(metadata, dict):
            return None
        name = metadata.get("name")
        return name.strip() if isinstance(name, str) and name.strip() else None

    @staticmethod
    def _installed_plugin_name(plugin_path: str) -> str | None:
        """Return the metadata plugin name of an installed plugin directory."""
        metadata_path = Path(plugin_path) / PLUGIN_METADATA_FILENAME
        try:
            if metadata_path.is_symlink() or not metadata_path.is_file():
                return None
            if metadata_path.stat().st_size > PLUGIN_METADATA_MAX_BYTES:
                return None
            metadata = yaml.safe_load(metadata_path.read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError, yaml.YAMLError:
            return None
        if not isinstance(metadata, dict):
            return None
        name = metadata.get("name")
        return name.strip() if isinstance(name, str) and name.strip() else None

    @classmethod
    def find_plugin_metadata_entry(cls, entries: list[str]) -> str | None:
        """Find AstrBot plugin metadata in archive entries.

        Args:
            entries: Zip archive member names.

        Returns:
            The original archive entry name for plugin metadata, or None.
        """
        update_dir = cls._resolve_archive_root_dir(entries)
        portable_update_dir = os.path.normpath(update_dir).replace("\\", "/")
        if portable_update_dir == ".":
            portable_update_dir = ""

        entries_by_portable_path = {}
        for entry in entries:
            portable_entry = os.path.normpath(entry).replace("\\", "/")
            if portable_entry in ("", "."):
                continue
            entries_by_portable_path[portable_entry] = entry

        metadata_candidates = (
            [f"{portable_update_dir}/{PLUGIN_METADATA_FILENAME}"]
            if portable_update_dir
            else [PLUGIN_METADATA_FILENAME]
        )
        for candidate in metadata_candidates:
            if candidate in entries_by_portable_path:
                return entries_by_portable_path[candidate]
        return None

    @staticmethod
    def validate_plugin_metadata(metadata: object, metadata_label: str) -> None:
        """Validate AstrBot plugin metadata content.

        Args:
            metadata: Parsed metadata YAML content.
            metadata_label: Metadata filename or archive entry for error messages.

        Raises:
            ValueError: If metadata is malformed or misses required fields.
        """
        if not isinstance(metadata, dict):
            raise ValueError(f"{metadata_label} 格式错误。")

        normalized_metadata = dict(metadata)
        if "desc" not in normalized_metadata and "description" in normalized_metadata:
            normalized_metadata["desc"] = normalized_metadata["description"]

        missing_fields = [
            field
            for field in PLUGIN_METADATA_REQUIRED_FIELDS
            if field not in normalized_metadata
        ]
        if missing_fields:
            raise ValueError(
                f"{metadata_label} 中缺少必需字段: {', '.join(missing_fields)}。"
            )

        invalid_fields = [
            field
            for field in PLUGIN_METADATA_REQUIRED_FIELDS
            if not isinstance(normalized_metadata[field], str)
            or not normalized_metadata[field].strip()
        ]
        if invalid_fields:
            raise ValueError(
                f"{metadata_label} 中字段 {', '.join(invalid_fields)} 必须是非空字符串。"
            )

    @classmethod
    def inspect_plugin_archive(cls, zip_path: str) -> dict[str, object]:
        """Inspect plugin metadata in an AstrBot plugin archive.

        Args:
            zip_path: Path to the plugin archive.

        Returns:
            A dict containing the metadata entry and parsed metadata.

        Raises:
            ValueError: If the archive is not a valid AstrBot plugin.
        """
        try:
            with zipfile.ZipFile(zip_path, "r") as z:
                metadata_entry = cls.find_plugin_metadata_entry(z.namelist())
                if metadata_entry is None:
                    raise ValueError(
                        "压缩包不是合法的 AstrBot 插件：未找到 metadata.yaml。"
                    )

                try:
                    members = [m for m in z.infolist() if m.filename == metadata_entry]
                    if len(members) != 1:
                        raise ValueError(f"{metadata_entry} 存在重复条目。")
                    normalize_zip_entry(members[0])
                    try:
                        raw_bytes = read_zip_member_bytes(
                            z,
                            members[0],
                            max_bytes=PLUGIN_METADATA_MAX_BYTES,
                            label=metadata_entry,
                        )
                    except ValueError as exc:
                        if "exceeds size limit" in str(exc):
                            raise ValueError(f"{metadata_entry} 超过 1MB。") from exc
                        raise
                    metadata = yaml.safe_load(raw_bytes.decode("utf-8"))
                except UnicodeDecodeError as exc:
                    raise ValueError(f"{metadata_entry} 必须使用 UTF-8 编码。") from exc
                except yaml.YAMLError as exc:
                    raise ValueError(f"{metadata_entry} 格式错误。") from exc

                cls.validate_plugin_metadata(metadata, metadata_entry)
                return {
                    "metadata_entry": metadata_entry,
                    "metadata": metadata,
                }
        except zipfile.BadZipFile as exc:
            raise ValueError("插件压缩包格式错误。") from exc

    @classmethod
    def validate_plugin_archive(cls, zip_path: str) -> str:
        """Validate that an archive contains a valid AstrBot plugin.

        Args:
            zip_path: Path to the plugin archive.

        Returns:
            The archive entry name of the plugin metadata file.

        Raises:
            ValueError: If the archive is not a valid AstrBot plugin.
        """
        inspection = cls.inspect_plugin_archive(zip_path)
        return str(inspection["metadata_entry"])

    def unzip_file(self, zip_path: str, target_dir: str) -> None:
        """Extract a validated plugin archive and flatten its repository directory.

        Args:
            zip_path: Path to the downloaded plugin archive.
            target_dir: Directory that will receive the plugin files.

        Raises:
            ValueError: If the archive is not a valid plugin or contains unsafe paths.
            OSError: If extraction or moving the extracted files fails.
            RuntimeError: If the target directory cannot be created.
        """
        self.validate_plugin_archive(zip_path)
        ensure_dir(target_dir)
        logger.info(f"Extracting archive: {zip_path}")
        with zipfile.ZipFile(zip_path, "r") as z:
            update_dir = self._resolve_archive_root_dir(z.namelist())
            root_parts = update_dir.replace("\\", "/").split("/")
            archive_root = root_parts[0]
            rename_root: tuple[str, str] | None = None
            match = re.fullmatch(r"(.+)-([0-9a-fA-F]{40})", archive_root)
            if match and all(
                name == archive_root or name.startswith(archive_root + "/")
                for name in z.namelist()
                if not is_macos_metadata(normalize_zip_entry(name))
            ):
                # Shorten the temporary repository directory before extraction so
                # Windows MAX_PATH is not exceeded.
                short_root = f"{match[1]}-{match[2][:8]}"
                rename_root = (archive_root, short_root)
                update_dir = str(Path(short_root).joinpath(*root_parts[1:]))
            safe_extract_zip(
                z,
                Path(target_dir),
                entry_filter=lambda n: not is_macos_metadata(n),
                rename_root=rename_root,
            )

        self._finalize_extracted_archive(zip_path, target_dir, update_dir)
