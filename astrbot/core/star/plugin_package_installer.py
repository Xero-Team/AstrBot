"""Download, stage, validate, and update plugin packages."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import unicodedata
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from astrbot import logger
from astrbot.core.runtime_catalogs import RuntimeCatalogs
from astrbot.core.utils.astrbot_path import get_astrbot_system_tmp_path
from astrbot.core.utils.io import remove_dir
from astrbot.core.utils.pip_installer import PipInstaller

from .plugin_catalog import PluginCatalog
from .plugin_runtime_common import (
    PluginVersionUnsupportedError,
    ensure_plugin_requirements,
    validate_astrbot_version_specifier,
)
from .updator import PluginUpdator

if TYPE_CHECKING:
    from astrbot.core.execution_context import CoreExecutionContext

    from .star import StarMetadata


class PluginLoaderPort(Protocol):
    """Minimal loader surface needed while staging a plugin package."""

    @staticmethod
    def plugin_dir_name_from_metadata(plugin_path: str) -> str: ...

    @staticmethod
    def load_metadata(plugin_path: str) -> StarMetadata: ...

    def record_failed_install(
        self,
        *,
        dir_name: str,
        plugin_path: str,
        error: Exception,
    ) -> None: ...

    def failed_plugin(self, dir_name: str) -> dict[str, Any] | None: ...

    def restore_failed_plugin_record(
        self, dir_name: str, record: dict[str, Any] | None
    ) -> None: ...

    def remove_failed_plugin(self, dir_name: str) -> None: ...


LoadPlugin = Callable[..., Awaitable[tuple[bool, str | None]]]
ReloadPlugin = Callable[[str | None], Awaitable[tuple[bool, str | None]]]
TerminatePlugin = Callable[["StarMetadata"], Awaitable[None]]


class RenameUndo:
    """Rollback hooks for a case-rename state migration.

    Awaiting the object restores the migrated state after a failed
    replacement. ``commit`` releases temporary snapshots once the replacement
    is accepted, and ``discard_replacement`` tears down a replacement
    generation that was published before a later rollback step failed.
    """

    def __init__(
        self,
        restore: Callable[[], Awaitable[None]],
        *,
        commit: Callable[[], Awaitable[None]] | None = None,
        discard_replacement: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._restore = restore
        self._commit = commit
        self._discard_replacement = discard_replacement

    async def __call__(self) -> None:
        await self._restore()

    async def commit(self) -> None:
        """Release snapshots kept for a rollback that is no longer needed."""
        if self._commit is not None:
            await self._commit()

    async def discard_replacement(self) -> None:
        """Tear down a replacement published before a late rename failure."""
        if self._discard_replacement is not None:
            await self._discard_replacement()


BeginRename = Callable[
    ["StarMetadata", "StarMetadata"],
    Awaitable[RenameUndo],
]
STAGED_PLUGIN_DIR_PREFIXES = (
    ".plugin-install-",
    ".plugin-upload-",
    ".plugin-backup-",
)


class PluginPackageInstaller:
    """Own package-file mutations for one runtime's plugin store."""

    def __init__(
        self,
        *,
        execution_context: CoreExecutionContext,
        catalogs: RuntimeCatalogs,
        pip_installer: PipInstaller,
        plugin_store_path: str,
        plugin_config_path: str,
        background_tasks: set[asyncio.Task[Any]],
    ) -> None:
        self._execution_context = execution_context
        self._catalogs = catalogs
        self._pip_installer = pip_installer
        self._plugin_store_path = plugin_store_path
        self._plugin_config_path = plugin_config_path
        self._background_tasks = background_tasks
        self._updator = PluginUpdator()

    @property
    def store_path(self) -> str:
        """Return the user-plugin root owned by this package installer."""
        return self._plugin_store_path

    @property
    def config_path(self) -> str:
        """Return the plugin configuration root owned by this installer."""
        return self._plugin_config_path

    async def ensure_requirements(
        self,
        plugin_dir_path: str,
        plugin_label: str,
    ) -> None:
        """Install the requirement set for a staged or installed plugin."""
        await ensure_plugin_requirements(
            plugin_dir_path=plugin_dir_path,
            plugin_label=plugin_label,
            pip_installer=self._pip_installer,
        )

    def prefer_installed_dependencies(self, requirements_path: str) -> None:
        """Prioritize already installed plugin dependencies during import recovery."""
        self._pip_installer.prefer_installed_dependencies(
            requirements_path=requirements_path,
        )

    def install_import_guard(self) -> AbstractAsyncContextManager[None]:
        """Serialize plugin imports with active package installation subprocesses."""
        return self._pip_installer.install_import_guard()

    @staticmethod
    def _read_plugin_info(plugin_path: str, plugin) -> dict[str, str | None] | None:
        readme_content = None
        readme_path = Path(plugin_path, "README.md")
        if not readme_path.exists():
            readme_path = Path(plugin_path, "readme.md")
        if readme_path.exists():
            try:
                readme_content = readme_path.read_text(encoding="utf-8")
            except OSError as exc:
                logger.warning("读取插件 README.md 失败 %s: %s", plugin_path, exc)
        if plugin is None:
            return None
        return {
            "repo": plugin.repo,
            "readme": readme_content,
            "name": plugin.name,
        }

    def _plugin_for_directory(self, dir_name: str):
        return next(
            (
                plugin
                for plugin in self._catalogs.plugins.all()
                if plugin.root_dir_name == dir_name
            ),
            None,
        )

    def _plugin_for_name(self, name: str):
        return self._catalogs.plugins.get_by_name(name)

    @staticmethod
    def _matches_ignoring_case(left: str, right: str) -> bool:
        """Return whether two names match under Unicode case folding.

        macOS stores names in decomposed form, so an NFC metadata name must
        match an NFD directory entry for case-variant replacement.
        """
        return (
            unicodedata.normalize("NFC", left).casefold()
            == unicodedata.normalize("NFC", right).casefold()
        )

    def _case_variant_plugin(self, name: str, loader: PluginLoaderPort | None = None):
        """Return a loaded plugin matching a letter-case variant of its name.

        Metadata names take priority over directory names. A directory-only
        candidate is accepted only when its on-disk metadata confirms the same
        identity, so an unrelated plugin stored under a matching directory name
        is never selected for an update.
        """
        plugins = [
            plugin for plugin in self._catalogs.plugins.all() if not plugin.reserved
        ]
        matches = [
            plugin
            for plugin in plugins
            if plugin.name and self._matches_ignoring_case(plugin.name, name)
        ]
        if len(matches) > 1:
            raise Exception(f"安装失败：存在多个大小写变体插件 {name}。")
        if matches:
            return matches[0]
        if loader is None:
            return None
        for plugin in plugins:
            if not plugin.root_dir_name or not self._matches_ignoring_case(
                plugin.root_dir_name, name
            ):
                continue
            try:
                plugin_path = self._join_under_root(
                    self._plugin_store_path,
                    plugin.root_dir_name,
                )
                metadata_name = loader.plugin_dir_name_from_metadata(plugin_path)
            except Exception:
                continue
            if isinstance(metadata_name, str) and self._matches_ignoring_case(
                metadata_name, name
            ):
                matches.append(plugin)
        if len(matches) > 1:
            raise Exception(f"安装失败：存在多个大小写变体插件 {name}。")
        return matches[0] if matches else None

    def _find_existing_plugin_entry(
        self,
        name: str,
        *,
        exact: bool = False,
    ) -> Path | None:
        """Return the on-disk store entry matching a name or its case variant.

        A failed-install residue must only match its recorded directory name;
        case-insensitive fallback there could select an unrelated plugin.
        Canonical Unicode equivalence still applies for exact lookups, and all
        matching entries are collected so a case variant or normalization alias
        is rejected as ambiguous instead of being replaced silently.
        """
        normalized_name = unicodedata.normalize("NFC", name)
        matches: list[Path] = []
        try:
            entries = list(Path(self._plugin_store_path).iterdir())
        except OSError:
            return None
        for entry in entries:
            normalized_entry = unicodedata.normalize("NFC", entry.name)
            if normalized_entry == normalized_name or (
                not exact and self._matches_ignoring_case(entry.name, name)
            ):
                matches.append(entry)
        if len(matches) > 1:
            raise Exception(f"安装失败：存在多个大小写变体目录 {name}。")
        return matches[0] if matches else None

    def _staging_root(self) -> Path:
        temp_root = Path(get_astrbot_system_tmp_path())
        temp_root.mkdir(parents=True, exist_ok=True)
        return temp_root

    @staticmethod
    def _is_within_root(fullpath: str, base_path: str) -> bool:
        """Return True when `fullpath` is `base_path` or a child of it."""
        if not fullpath.startswith(base_path):
            return False
        return fullpath == base_path or fullpath.startswith(base_path + os.sep)

    @staticmethod
    def _join_under_root(base_path: str, *parts: str) -> str:
        """Join `parts` onto `base_path` and reject values that escape it."""
        base_path = os.path.normpath(base_path)
        fullpath = os.path.normpath(os.path.join(base_path, *parts))
        if not fullpath.startswith(base_path):
            raise Exception("插件路径不合法。")
        if not PluginPackageInstaller._is_within_root(fullpath, base_path):
            raise Exception("插件路径不合法。")
        return fullpath

    @staticmethod
    def _confine_path(path: str | Path, *roots: Path) -> str:
        """Normalize `path` and reject values that escape every allowed root."""
        fullpath = os.path.normpath(str(path))
        for root in roots:
            base_path = os.path.normpath(str(root))
            if not fullpath.startswith(base_path):
                continue
            if PluginPackageInstaller._is_within_root(fullpath, base_path):
                return fullpath
        raise Exception("插件路径不合法。")

    @staticmethod
    def _log_token(value: str) -> str:
        return value.replace("\r", "").replace("\n", "")

    @staticmethod
    def _failed_residue_metadata(
        loader: PluginLoaderPort,
        *,
        existing_plugin_path: str,
        original_dir_name: str,
        dir_name: str,
    ):
        """Derive old plugin metadata for a failed residue being replaced."""
        from .star import StarMetadata

        record = loader.failed_plugin(original_dir_name)
        if record is None and dir_name != original_dir_name:
            record = loader.failed_plugin(dir_name)
        if isinstance(record, dict):
            return StarMetadata(
                name=str(record.get("name") or original_dir_name),
                author=(
                    str(record["author"]) if record.get("author") is not None else None
                ),
                root_dir_name=original_dir_name,
                module_path=f"data.plugins.{original_dir_name}.main",
            )
        try:
            metadata = loader.load_metadata(plugin_path=existing_plugin_path)
        except Exception:
            return None
        if metadata is None or isinstance(metadata, dict):
            return None
        if not getattr(metadata, "name", None):
            metadata.name = original_dir_name
        if not getattr(metadata, "root_dir_name", None):
            metadata.root_dir_name = original_dir_name
        if not getattr(metadata, "module_path", None):
            metadata.module_path = f"data.plugins.{original_dir_name}.main"
        return metadata

    def _plugin_is_published(self, plugin) -> bool:
        """Return whether the catalog still publishes this plugin generation."""
        name = getattr(plugin, "name", None)
        if not name:
            return False
        return self._catalogs.plugins.get_by_name(name) is plugin

    async def _commit_rename_undo(
        self,
        undo_rename: RenameUndo | None,
        dir_name: str,
    ) -> None:
        """Release rename snapshots once the replacement is accepted."""
        if not isinstance(undo_rename, RenameUndo):
            return
        try:
            await undo_rename.commit()
        except Exception:
            logger.warning(
                "清理插件 %s 的改名快照失败",
                dir_name,
                exc_info=True,
            )

    async def _discard_rename_replacement(
        self,
        loader: PluginLoaderPort,
        dir_name: str,
        undo_rename: RenameUndo | None,
    ) -> None:
        """Tear down a replacement generation published before a failed rename."""
        if isinstance(undo_rename, RenameUndo):
            try:
                await undo_rename.discard_replacement()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "停用失败的替换插件 %s 失败",
                    dir_name,
                    exc_info=True,
                )
        cleanup = getattr(loader, "cleanup_failed_package", None)
        if not callable(cleanup):
            return
        try:
            cleanup(dir_name)
        except Exception:
            logger.warning(
                "清理失败的替换插件 %s 失败",
                dir_name,
                exc_info=True,
            )

    def _clear_plugin_bytecode(
        self,
        loader: PluginLoaderPort,
        dir_name: str,
    ) -> None:
        """Drop plugin bytecode so a new or restored generation imports fresh."""
        clear = getattr(loader, "clear_plugin_bytecode", None)
        if not callable(clear):
            return
        try:
            clear(dir_name)
        except Exception:
            logger.warning(
                "清理插件 %s 的字节码缓存失败",
                dir_name,
                exc_info=True,
            )

    async def install_from_repository(
        self,
        *,
        repo_url: str,
        proxy: str,
        ignore_version_check: bool,
        download_url: str,
        loader: PluginLoaderPort,
        load_plugin: LoadPlugin,
        reload_plugin: ReloadPlugin | None = None,
        terminate_plugin: TerminatePlugin | None = None,
        begin_rename: BeginRename | None = None,
        failed_dir_name: str | None = None,
    ) -> dict[str, str | None] | None:
        """Download a plugin and publish it only after loading succeeds."""
        with tempfile.TemporaryDirectory(
            dir=self._staging_root(),
            prefix=".plugin-install-",
        ) as staging_dir:
            plugin_path = await self._updator.install(
                repo_url,
                proxy,
                download_url=download_url,
                target_dir=Path(staging_dir) / "plugin",
            )
            return await self._install_from_staged_directory(
                plugin_path,
                ignore_version_check=ignore_version_check,
                loader=loader,
                load_plugin=load_plugin,
                reload_plugin=reload_plugin,
                terminate_plugin=terminate_plugin,
                begin_rename=begin_rename,
                failed_dir_name=failed_dir_name,
            )

    async def install_from_file(
        self,
        *,
        zip_file_path: str,
        ignore_version_check: bool,
        loader: PluginLoaderPort,
        load_plugin: LoadPlugin,
        reload_plugin: ReloadPlugin | None = None,
        terminate_plugin: TerminatePlugin | None = None,
        begin_rename: BeginRename | None = None,
    ) -> dict[str, str | None] | None:
        """Extract a plugin upload and publish or replace the same installed plugin."""
        with tempfile.TemporaryDirectory(
            dir=self._staging_root(),
            prefix=".plugin-upload-",
        ) as staging_dir:
            plugin_path = Path(staging_dir) / "plugin"
            if not ignore_version_check:
                inspection = self._updator.inspect_plugin_archive(zip_file_path)
                metadata = inspection["metadata"]
                is_valid, message = validate_astrbot_version_specifier(
                    metadata.get("astrbot_version")
                    if isinstance(metadata, dict)
                    else None
                )
                if not is_valid:
                    raise PluginVersionUnsupportedError(message)
            self._updator.unzip_file(zip_file_path, str(plugin_path))
            plugin_info = await self._install_from_staged_directory(
                str(plugin_path),
                ignore_version_check=ignore_version_check,
                loader=loader,
                load_plugin=load_plugin,
                reload_plugin=reload_plugin,
                terminate_plugin=terminate_plugin,
                begin_rename=begin_rename,
            )
        try:
            Path(zip_file_path).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("删除插件压缩包失败: %s", exc)
        return plugin_info

    async def _install_from_staged_directory(
        self,
        plugin_path: str,
        *,
        ignore_version_check: bool,
        loader: PluginLoaderPort,
        load_plugin: LoadPlugin,
        reload_plugin: ReloadPlugin | None,
        terminate_plugin: TerminatePlugin | None,
        begin_rename: BeginRename | None = None,
        failed_dir_name: str | None = None,
    ) -> dict[str, str | None] | None:
        """Install a staged plugin directory, restoring old code on update failure."""
        plugin_path = self._confine_path(
            plugin_path,
            self._staging_root(),
            Path(self._plugin_store_path),
        )
        desti_dir = plugin_path
        dir_name = Path(plugin_path).name
        track_failed_install = False
        try:
            metadata_dir_name = loader.plugin_dir_name_from_metadata(plugin_path)
            plugin = self._plugin_for_name(metadata_dir_name)
            if plugin is None:
                plugin = self._case_variant_plugin(metadata_dir_name, loader)
            if plugin and plugin.root_dir_name:
                target_dir_name = (
                    metadata_dir_name
                    if self._matches_ignoring_case(
                        plugin.root_dir_name,
                        metadata_dir_name,
                    )
                    else plugin.root_dir_name
                )
            else:
                target_dir_name = metadata_dir_name
            if plugin and plugin.reserved:
                raise Exception("该插件是 AstrBot 保留插件，无法更新。")
            if failed_dir_name is not None:
                # The recorded directory can differ from the package metadata name.
                if plugin or any(
                    star.root_dir_name == failed_dir_name and not star.reserved
                    for star in self._catalogs.plugins.all()
                ):
                    raise Exception("另一个已加载的插件与此更新冲突。")
                target_dir_name = failed_dir_name
            target_plugin_path = self._join_under_root(
                self._plugin_store_path,
                target_dir_name,
            )
            target = Path(target_plugin_path)
            if not ignore_version_check:
                metadata = loader.load_metadata(plugin_path=plugin_path)
                if metadata is not None:
                    is_valid, message = validate_astrbot_version_specifier(
                        metadata.astrbot_version
                    )
                    if not is_valid:
                        raise PluginVersionUnsupportedError(message)
            existing_target = self._find_existing_plugin_entry(
                target.name,
                exact=failed_dir_name is not None,
            )
            if existing_target is not None:
                if (
                    existing_target.is_symlink()
                    or existing_target.is_junction()
                    or existing_target.is_mount()
                    or not existing_target.is_dir()
                ):
                    raise Exception(f"安装失败：目录 {target.name} 已存在。")
                if (
                    plugin is not None
                    and plugin.root_dir_name
                    and plugin.root_dir_name != existing_target.name
                ):
                    # A loaded plugin and the directory being replaced must be
                    # the same store entry, otherwise the replacement would
                    # retire one plugin while overwriting another generation.
                    raise Exception(f"安装失败：目录 {target.name} 已存在。")
                failed_residue = (
                    failed_dir_name is not None
                    or loader.failed_plugin(target.name) is not None
                    or loader.failed_plugin(existing_target.name) is not None
                )
                metadata_mismatch = False
                if not failed_residue:
                    existing_metadata_name = loader.plugin_dir_name_from_metadata(
                        str(existing_target)
                    )
                    metadata_mismatch = not self._matches_ignoring_case(
                        existing_metadata_name,
                        metadata_dir_name,
                    )
                if metadata_mismatch:
                    raise Exception(f"安装失败：目录 {target.name} 已存在。")
                return await self._replace_installed_plugin(
                    plugin_path=plugin_path,
                    target_plugin_path=target_plugin_path,
                    existing_plugin_path=str(existing_target),
                    plugin=plugin,
                    ignore_version_check=ignore_version_check,
                    loader=loader,
                    load_plugin=load_plugin,
                    reload_plugin=reload_plugin,
                    terminate_plugin=terminate_plugin,
                    begin_rename=begin_rename,
                    failed_dir_name=failed_dir_name,
                )

            track_failed_install = True
            dir_name = target.name
            desti_dir = target_plugin_path
            store_root = os.path.normpath(self._plugin_store_path)
            if not desti_dir.startswith(store_root):
                raise Exception("插件路径不合法。")
            if not self._is_within_root(desti_dir, store_root):
                raise Exception("插件路径不合法。")
            shutil.move(plugin_path, desti_dir)
            loader.load_metadata(plugin_path=desti_dir)
            await self.ensure_requirements(desti_dir, dir_name)
            success, error_message = await load_plugin(
                specified_dir_name=dir_name,
                ignore_version_check=ignore_version_check,
            )
            if not success:
                raise Exception(
                    error_message
                    or f"安装插件 {dir_name} 失败，请检查插件依赖或兼容性。"
                )
            return self._read_plugin_info(
                desti_dir, self._plugin_for_directory(dir_name)
            )
        except Exception as exc:
            if track_failed_install:
                loader.record_failed_install(
                    dir_name=dir_name,
                    plugin_path=desti_dir,
                    error=exc,
                )
            logger.warning(
                "安装插件 %s 失败，插件安装目录：%s",
                self._log_token(dir_name),
                self._log_token(desti_dir),
            )
            raise

    async def _replace_installed_plugin(
        self,
        *,
        plugin_path: str,
        target_plugin_path: str,
        existing_plugin_path: str | None = None,
        plugin,
        ignore_version_check: bool,
        loader: PluginLoaderPort,
        load_plugin: LoadPlugin,
        reload_plugin: ReloadPlugin | None,
        terminate_plugin: TerminatePlugin | None,
        begin_rename: BeginRename | None = None,
        failed_dir_name: str | None = None,
    ) -> dict[str, str | None] | None:
        """Replace an installed plugin directory and restore it if loading fails."""
        dir_name = Path(target_plugin_path).name
        original_plugin_path = existing_plugin_path or target_plugin_path
        original_dir_name = Path(original_plugin_path).name
        directory_renamed = original_dir_name != dir_name
        staged_metadata = loader.load_metadata(plugin_path=plugin_path)
        staged_name = getattr(staged_metadata, "name", None)
        old_metadata = plugin
        if old_metadata is None:
            old_metadata = self._failed_residue_metadata(
                loader,
                existing_plugin_path=original_plugin_path,
                original_dir_name=original_dir_name,
                dir_name=dir_name,
            )
        old_name = getattr(old_metadata, "name", None)
        name_changed = bool(
            old_name
            and staged_name
            and old_name != staged_name
            and self._matches_ignoring_case(old_name, staged_name)
        )
        old_failed_record = loader.failed_plugin(original_dir_name)
        if old_failed_record is None and dir_name != original_dir_name:
            old_failed_record = loader.failed_plugin(dir_name)
        await self.ensure_requirements(plugin_path, dir_name)
        backup_dir = Path(
            tempfile.mkdtemp(
                dir=self._staging_root(),
                prefix=".plugin-backup-",
            )
        )
        backup_path = Path(self._join_under_root(str(backup_dir), original_dir_name))
        backup_complete = False
        files_replaced = False
        keep_backup = False
        undo_rename: RenameUndo | None = None
        generation_retired = False
        previous_failure = (
            loader.failed_plugin(dir_name) if failed_dir_name is not None else None
        )
        try:
            if plugin is not None and terminate_plugin is not None:
                try:
                    await terminate_plugin(plugin)
                except Exception:
                    logger.warning("插件 %s 未能干净终止", dir_name, exc_info=True)
            shutil.copytree(original_plugin_path, backup_path, symlinks=True)
            backup_complete = True
            keep_backup = True
            store_root = os.path.normpath(self._plugin_store_path)
            if not original_plugin_path.startswith(
                store_root
            ) or not self._is_within_root(original_plugin_path, store_root):
                raise Exception("插件路径不合法。")
            if (
                (directory_renamed or name_changed)
                and old_metadata is not None
                and getattr(old_metadata, "module_path", None)
                and begin_rename is not None
            ):
                # Mark the old generation retired before the await so a failure
                # after unpublishing still restores its deferred-import state.
                generation_retired = True
                undo_rename = await begin_rename(
                    old_metadata,
                    self._prepare_renamed_metadata(
                        staged_metadata,
                        old_metadata,
                        dir_name,
                    ),
                )
            files_replaced = True
            remove_dir(original_plugin_path)
            shutil.move(plugin_path, target_plugin_path)
            replacement_plugin = (
                None if (directory_renamed or generation_retired) else plugin
            )
            if replacement_plugin is None or reload_plugin is None:
                # A failed residue or direct reload has no published
                # generation to purge, so stale bytecode must be dropped
                # before the new source is imported.
                self._clear_plugin_bytecode(loader, dir_name)
            success, error_message = await self._load_replaced_plugin(
                replacement_plugin,
                dir_name,
                ignore_version_check=ignore_version_check,
                load_plugin=load_plugin,
                reload_plugin=reload_plugin,
                live_import_deferred=(
                    bool(getattr(old_metadata, "import_deferred", False))
                    # Failed residues have no published generation; treating
                    # them as live non-deferred would force an import of a
                    # plugin that is still listed as inactivated.
                    if generation_retired and plugin is not None
                    else None
                ),
            )
            if not success or (
                failed_dir_name is not None
                and not any(
                    star.root_dir_name == dir_name and not star.reserved
                    for star in self._catalogs.plugins.all()
                )
            ):
                raise Exception(error_message or f"更新插件 {dir_name} 失败。")
            if (
                directory_renamed
                or failed_dir_name is not None
                or old_failed_record is not None
            ):
                loader.remove_failed_plugin(original_dir_name)
                if dir_name != original_dir_name:
                    loader.remove_failed_plugin(dir_name)
            await self._commit_rename_undo(undo_rename, dir_name)
            keep_backup = False
            return self._read_plugin_info(
                target_plugin_path,
                self._plugin_for_directory(dir_name) or plugin,
            )
        except BaseException:
            restore_dir_name = original_dir_name if directory_renamed else dir_name
            restore_path = (
                original_plugin_path if directory_renamed else target_plugin_path
            )
            restore_files_failed = False
            try:
                if backup_complete and files_replaced:
                    if Path(target_plugin_path).exists():
                        remove_dir(target_plugin_path)
                    if (
                        restore_path != target_plugin_path
                        and Path(restore_path).exists()
                    ):
                        remove_dir(restore_path)
                    shutil.copytree(backup_path, restore_path, symlinks=True)
            except Exception:
                restore_files_failed = True
                logger.exception(
                    "恢复插件 %s 文件失败；备份目录: %s",
                    restore_dir_name,
                    backup_path,
                )
            if (directory_renamed or generation_retired) and not restore_files_failed:
                await self._discard_rename_replacement(loader, dir_name, undo_rename)
                self._clear_plugin_bytecode(loader, restore_dir_name)
            try:
                if undo_rename is not None:
                    try:
                        await undo_rename()
                    except Exception:
                        logger.warning(
                            "还原插件 %s 的改名状态失败",
                            restore_dir_name,
                            exc_info=True,
                        )
                if not restore_files_failed:
                    if failed_dir_name is not None:
                        # The restored files were already known to fail on load.
                        loader.restore_failed_plugin_record(
                            restore_dir_name,
                            previous_failure,
                        )
                        if directory_renamed and dir_name != restore_dir_name:
                            loader.remove_failed_plugin(dir_name)
                        keep_backup = False
                    elif plugin is None and old_failed_record is not None:
                        loader.restore_failed_plugin_record(
                            restore_dir_name,
                            old_failed_record,
                        )
                        if directory_renamed and dir_name != restore_dir_name:
                            loader.remove_failed_plugin(dir_name)
                        keep_backup = False
                    else:
                        restore_plugin = plugin
                        if restore_plugin is not None and not self._plugin_is_published(
                            restore_plugin
                        ):
                            restore_plugin = None
                        restored, restore_error = await self._load_replaced_plugin(
                            restore_plugin,
                            restore_dir_name,
                            ignore_version_check=True,
                            load_plugin=load_plugin,
                            reload_plugin=reload_plugin,
                            live_import_deferred=(
                                bool(getattr(old_metadata, "import_deferred", False))
                                if generation_retired
                                else None
                            ),
                        )
                        if not restored:
                            logger.error(
                                "恢复插件 %s 失败: %s",
                                restore_dir_name,
                                restore_error,
                            )
                        else:
                            keep_backup = False
                            loader.remove_failed_plugin(restore_dir_name)
                            if directory_renamed:
                                loader.remove_failed_plugin(dir_name)
            except Exception:
                logger.exception(
                    "恢复插件 %s 失败；备份目录: %s",
                    restore_dir_name,
                    backup_path,
                )
            raise
        finally:
            if not keep_backup:
                try:
                    remove_dir(str(backup_dir))
                except Exception:
                    logger.warning("删除插件备份失败: %s", backup_dir, exc_info=True)
            else:
                logger.warning("保留插件备份以便恢复: %s", backup_path)

    @staticmethod
    def _prepare_renamed_metadata(
        staged_metadata,
        plugin,
        dir_name: str,
    ):
        """Fill the metadata the lifecycle needs to migrate a case-only rename."""
        from .star import StarMetadata

        metadata = staged_metadata
        if metadata is None:
            metadata = StarMetadata(
                name=dir_name,
                root_dir_name=dir_name,
                reserved=False,
            )
        if not getattr(metadata, "name", None):
            metadata.name = dir_name
        if not getattr(metadata, "root_dir_name", None):
            metadata.root_dir_name = dir_name
        if not getattr(metadata, "module_path", None):
            old_module_path = getattr(plugin, "module_path", None) or ""
            old_root = getattr(plugin, "root_dir_name", None) or ""
            namespace = (
                "astrbot.builtin_stars"
                if getattr(plugin, "reserved", False)
                else "data.plugins"
            )
            old_prefix = f"{namespace}.{old_root}"
            if old_root and PluginCatalog.is_plugin_module_path(
                old_module_path,
                old_prefix,
            ):
                metadata.module_path = (
                    f"{namespace}.{dir_name}{old_module_path[len(old_prefix) :]}"
                )
        return metadata

    async def _load_replaced_plugin(
        self,
        plugin,
        dir_name: str,
        *,
        ignore_version_check: bool,
        load_plugin: LoadPlugin,
        reload_plugin: ReloadPlugin | None,
        live_import_deferred: bool | None = None,
    ) -> tuple[bool, str | None]:
        if plugin is not None and reload_plugin is not None:
            return await reload_plugin(plugin.name)
        kwargs: dict[str, Any] = {
            "specified_dir_name": dir_name,
            "ignore_version_check": ignore_version_check,
        }
        if live_import_deferred is not None:
            kwargs["live_import_deferred"] = live_import_deferred
        return await load_plugin(**kwargs)

    async def update(
        self,
        plugin_name: str,
        *,
        proxy: str = "",
        download_url: str = "",
        repo_url: str = "",
        loader: PluginLoaderPort,
        load_plugin: LoadPlugin,
        reload_plugin: ReloadPlugin,
        terminate_plugin: TerminatePlugin | None = None,
        begin_rename: BeginRename | None = None,
        failed_dir_name: str | None = None,
    ) -> None:
        """Update an installed non-bundled plugin with rollback on failure."""
        if failed_dir_name is not None:
            failed_record = loader.failed_plugin(failed_dir_name)
            if failed_record is None:
                raise Exception("插件不存在于失败列表中。")
            if failed_record.get("reserved"):
                raise Exception("该插件是 AstrBot 保留插件，无法更新。")
            from .star import StarMetadata

            plugin = StarMetadata(
                name=str(failed_record.get("name") or failed_dir_name),
                root_dir_name=failed_dir_name,
                repo=str(failed_record.get("repo") or repo_url or "").strip() or None,
            )
        else:
            plugin = self._catalogs.plugins.get_by_name(plugin_name)
            if not plugin:
                raise Exception("插件不存在。")
            if plugin.reserved:
                raise Exception("该插件是 AstrBot 保留插件，无法更新。")

        with tempfile.TemporaryDirectory(
            dir=self._staging_root(),
            prefix=".plugin-update-",
        ) as staging_dir:
            staged_plugin_path = Path(staging_dir) / "plugin"
            await self._updator.update(
                plugin,
                proxy=proxy,
                download_url=download_url,
                repo_url=repo_url,
                target_dir=staged_plugin_path,
            )
            await self._install_from_staged_directory(
                str(staged_plugin_path),
                ignore_version_check=False,
                loader=loader,
                load_plugin=load_plugin,
                reload_plugin=reload_plugin,
                terminate_plugin=terminate_plugin,
                begin_rename=begin_rename,
                failed_dir_name=failed_dir_name,
            )

    async def cleanup_optional_artifacts(
        self,
        *,
        root_dir_name: str,
        plugin_label: str,
        plugin_id: str | None,
        delete_config: bool,
        delete_data: bool,
    ) -> None:
        """Delete optional configuration, files, and KV state for an uninstall."""
        if delete_config:
            config_file = os.path.join(
                self._plugin_config_path,
                f"{root_dir_name}_config.json",
            )
            if os.path.exists(config_file):
                try:
                    os.remove(config_file)
                    logger.info("已删除插件 %s 的配置文件", plugin_label)
                except OSError as exc:
                    logger.warning("删除插件配置文件失败 (%s): %s", plugin_label, exc)
            try:
                module_prefix = f"data.plugins.{root_dir_name}"
                database = self._execution_context.database
                handler_names = [
                    config.handler_full_name
                    for config in await database.get_command_configs()
                    if PluginCatalog.is_plugin_module_path(
                        config.module_path,
                        module_prefix,
                    )
                ]
                if handler_names:
                    await database.delete_command_configs(handler_names)
            except Exception as exc:
                logger.warning("删除插件命令配置失败 (%s): %s", plugin_label, exc)

        if not delete_data:
            return
        data_base_dir = os.path.dirname(self._plugin_store_path)
        for data_dir_name in ("plugin_data", "plugins_data"):
            plugin_data_dir = os.path.join(data_base_dir, data_dir_name, root_dir_name)
            if os.path.exists(plugin_data_dir):
                try:
                    remove_dir(plugin_data_dir)
                    logger.info(
                        "已删除插件 %s 的持久化数据 (%s)",
                        plugin_label,
                        data_dir_name,
                    )
                except OSError as exc:
                    logger.warning(
                        "删除插件持久化数据失败 (%s, %s): %s",
                        data_dir_name,
                        plugin_label,
                        exc,
                    )
        if plugin_id:
            try:
                await self._execution_context.database.clear_preferences(
                    "plugin",
                    plugin_id,
                )
                logger.info("已删除插件 %s 的偏好设置 (%s)", plugin_label, plugin_id)
            except Exception as exc:
                logger.warning("删除插件偏好设置失败 (%s): %s", plugin_label, exc)
