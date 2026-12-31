"""Lifecycle ownership for loaded plugin runtimes."""

from __future__ import annotations

import asyncio
import copy
import inspect
import os
import shutil
import sys
import tempfile
import traceback
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol, cast

from astrbot import logger
from astrbot.core.runtime_catalogs import RuntimeCatalogs
from astrbot.core.utils.astrbot_path import get_astrbot_system_tmp_path
from astrbot.core.utils.io import remove_dir
from astrbot.core.utils.plugin_scope import plugin_scope
from astrbot.core.utils.shared_preferences import SharedPreferences
from astrbot.core.utils.task_utils import cancel_tracked_tasks, create_tracked_task

from .dashboard_extension import DashboardExtensionAccess, DashboardExtensionRegistry
from .error_messages import format_plugin_error
from .plugin_catalog import PluginCatalog, PluginPackageSnapshot
from .plugin_context import PluginContext
from .plugin_extension_coordinator import PluginExtensionCoordinator
from .plugin_package_installer import PluginPackageInstaller, RenameUndo
from .plugin_runtime_loader import PluginRuntimeLoader, _PluginDiscoveryFailure
from .star import StarMetadata
from .star_handler import EventType

try:
    from watchfiles import PythonFilter, awatch
except ImportError:
    PythonFilter = None
    awatch = None


_MISSING = object()
PLUGIN_INSTALL_SOURCES_KEY = "plugin_install_sources"
_SESSION_PLUGIN_CONFIG_KEY = "session_plugin_config"


class _SavableProfileConfig(Protocol):
    """Profile configuration mapping that can persist its own changes."""

    def get(self, key: str, default: Any = None) -> Any: ...

    async def save_config_async(
        self,
        replace_config: dict | None = None,
        *,
        indent: int = 2,
        managed_fields: frozenset[str] = frozenset(),
    ) -> bool: ...


def _undo_actions(
    actions: list[Callable[[], Awaitable[None]]],
    plugin_name: str,
) -> Callable[[], Awaitable[None]]:
    async def _undo() -> None:
        for action in reversed(actions):
            try:
                await action()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "还原插件 %s 的改名迁移状态失败",
                    plugin_name,
                    exc_info=True,
                )

    return _undo


async def _rollback_undo_actions(
    actions: list[Callable[[], Awaitable[None]]],
    plugin_name: str,
) -> None:
    """Best-effort undo of migrations that ran before an error."""
    for action in reversed(actions):
        try:
            await action()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "还原插件 %s 的改名迁移状态失败",
                plugin_name,
                exc_info=True,
            )


def _cleanup_actions(
    actions: list[Callable[[], Awaitable[None]]],
    plugin_name: str,
) -> Callable[[], Awaitable[None]]:
    """Release temporary rename snapshots once they are no longer needed."""

    async def _cleanup() -> None:
        for action in reversed(actions):
            try:
                await action()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "清理插件 %s 的改名快照失败",
                    plugin_name,
                    exc_info=True,
                )

    return _cleanup


async def _profile_save_committed(save_task: asyncio.Task[bool]) -> bool:
    """Return whether a profile save task committed its snapshot."""
    if save_task.done():
        if save_task.cancelled():
            return False
        try:
            return save_task.result() is True
        except Exception:
            return False
    try:
        return (await asyncio.shield(save_task)) is True
    except asyncio.CancelledError:
        if save_task.cancelled():
            return False
        raise
    except Exception:
        return False


async def _save_profile_migration(
    *,
    profile: _SavableProfileConfig,
    profile_key: str,
    payload: dict[str, Any],
    build_restore_payload: Callable[[], dict[str, Any] | None],
    undo_actions: list[Callable[[], Awaitable[None]]],
    on_restored: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    """Persist one profile migration and register its rollback before awaiting.

    The rollback payload is built from the live profile so concurrent edits
    made while the replacement loads are preserved instead of overwritten by
    the pre-migration snapshot.
    """
    save_task = asyncio.create_task(profile.save_config_async(payload))

    async def _restore() -> None:
        if not await _profile_save_committed(save_task):
            return
        restore_payload = build_restore_payload()
        if not restore_payload:
            return
        try:
            restored_ok = await profile.save_config_async(restore_payload)
        except Exception:
            logger.warning(
                "还原插件路由配置失败: %s",
                getattr(profile, "config_path", ""),
                exc_info=True,
            )
            return
        if restored_ok is False:
            # A newer snapshot won the save; deleting this scope from
            # the catalog would describe a state that is not persisted.
            logger.warning(
                "还原插件路由配置被更新的保存覆盖: %s",
                getattr(profile, "config_path", ""),
            )
            return
        if on_restored is not None:
            on_restored(restore_payload)

    undo_actions.append(_restore)
    try:
        committed_ok = await asyncio.shield(save_task)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "迁移插件路由配置失败: %s",
            getattr(profile, "config_path", ""),
            exc_info=True,
        )
        raise RuntimeError(f"迁移插件路由配置失败: {profile_key}") from exc
    if committed_ok is False:
        # A newer revision already committed a snapshot that may not
        # contain this rename, so abort the whole rename and let the
        # caller roll the replacement back.
        raise RuntimeError(f"插件路由配置在并发保存中已被替换: {profile_key}")


def _renamed_command_id(command_id: str, old_name: str, new_name: str) -> str:
    if not old_name:
        return command_id
    prefix = f"{old_name}:"
    if command_id.startswith(prefix):
        return f"{new_name}:{command_id[len(prefix) :]}"
    return command_id


def _names_match_ignoring_case(left: str, right: str) -> bool:
    """Return whether two plugin names differ only by case or Unicode form."""
    return (
        unicodedata.normalize("NFC", left).casefold()
        == unicodedata.normalize("NFC", right).casefold()
    )


def _rename_alter_cmd_entries(
    old_entries: Mapping[str, Any],
    old_name: str,
    new_name: str,
) -> list[Any]:
    """Return the command ids that a plugin rename rewrites."""
    prefix = f"{old_name}:"
    return [
        (
            f"{new_name}:{command_id[len(prefix) :]}"
            if isinstance(command_id, str) and command_id.startswith(prefix)
            else command_id
        )
        for command_id in old_entries
    ]


def _rename_alter_cmd_permission_action(
    value: Any,
    old_prefix: str,
    new_prefix: str,
) -> Any:
    """Rewrite a qualified plugin action stored in one alter_cmd entry."""
    if not old_prefix or not new_prefix or not isinstance(value, dict):
        return value
    action = value.get("permission_action")
    if not isinstance(action, str) or not action.startswith(old_prefix):
        return value
    renamed = dict(value)
    renamed["permission_action"] = f"{new_prefix}{action[len(old_prefix) :]}"
    return renamed


def _rename_alter_cmd_plugin(
    alter_cmd: dict[str, Any],
    old_name: str,
    new_name: str,
    *,
    old_plugin_id: str = "",
    new_plugin_id: str = "",
) -> dict[str, Any] | None:
    old_entries = alter_cmd.get(old_name)
    if old_name not in alter_cmd or not isinstance(old_entries, dict):
        return None
    migrated = dict(alter_cmd)
    migrated.pop(old_name)
    existing = migrated.get(new_name)
    merged = dict(existing) if isinstance(existing, dict) else {}
    prefix = f"{old_name}:"
    old_action_prefix = f"plugin:{old_plugin_id}:" if old_plugin_id else ""
    new_action_prefix = f"plugin:{new_plugin_id}:" if new_plugin_id else ""
    for command_id, value in old_entries.items():
        target_id = (
            f"{new_name}:{command_id[len(prefix) :]}"
            if isinstance(command_id, str) and command_id.startswith(prefix)
            else command_id
        )
        merged[target_id] = _rename_alter_cmd_permission_action(
            value,
            old_action_prefix,
            new_action_prefix,
        )
    migrated[new_name] = merged
    return migrated


def _rename_plugin_names(values: Any, old_name: str, new_name: str) -> list[Any] | None:
    if not isinstance(values, list) or old_name not in values:
        return None
    updated: list[Any] = []
    for item in values:
        renamed = new_name if item == old_name else item
        if renamed not in updated:
            updated.append(renamed)
    return updated


def _rename_session_plugin_config(
    session_config: dict[str, Any],
    old_name: str,
    new_name: str,
) -> dict[str, Any] | None:
    migrated = dict(session_config)
    changed = False
    for key in ("enabled_plugins", "disabled_plugins"):
        original = migrated.get(key)
        updated = _rename_plugin_names(original, old_name, new_name)
        if updated is None:
            continue
        migrated[key] = updated
        changed = True
    return migrated if changed else None


def _command_config_snapshot(config: Any) -> dict[str, Any]:
    return {
        "handler_full_name": config.handler_full_name,
        "plugin_name": config.plugin_name,
        "module_path": config.module_path,
        "original_command": config.original_command,
        "command_id": config.command_id,
        "resolved_command": config.resolved_command,
        "enabled": config.enabled,
        "conflict_key": config.conflict_key,
        "resolution_strategy": config.resolution_strategy,
        "note": config.note,
        "extra_data": config.extra_data,
        "auto_managed": config.auto_managed,
    }


def _command_config_undo(
    database: Any,
    handler_full_name: str,
    snapshot: dict[str, Any],
    destination_snapshot: dict[str, Any] | None = None,
) -> Callable[[], Awaitable[None]]:
    async def _restore() -> None:
        await database.delete_command_config(handler_full_name)
        await database.upsert_command_config(**snapshot)
        if destination_snapshot is not None:
            await database.upsert_command_config(**destination_snapshot)

    return _restore


def _command_conflict_snapshot(conflict: Any) -> dict[str, Any]:
    return {
        "id": getattr(conflict, "id", None),
        "config_id": getattr(conflict, "config_id", "") or "",
        "conflict_key": getattr(conflict, "conflict_key", "") or "",
        "handler_full_name": getattr(conflict, "handler_full_name", "") or "",
        "plugin_name": getattr(conflict, "plugin_name", "") or "",
        "command_id": getattr(conflict, "command_id", "") or "",
        "status": getattr(conflict, "status", None),
        "resolution": getattr(conflict, "resolution", None),
        "resolved_command": getattr(conflict, "resolved_command", None),
        "note": getattr(conflict, "note", None),
        "extra_data": getattr(conflict, "extra_data", None),
        "auto_generated": getattr(conflict, "auto_generated", None),
    }


def _command_conflict_undo(
    database: Any,
    snapshot: dict[str, Any],
) -> Callable[[], Awaitable[None]]:
    async def _restore() -> None:
        await database.update_command_conflict(
            snapshot["id"],
            handler_full_name=snapshot["handler_full_name"],
            plugin_name=snapshot["plugin_name"],
            command_id=snapshot["command_id"],
        )

    return _restore


def _command_conflict_restore_undo(
    database: Any,
    snapshot: dict[str, Any],
) -> Callable[[], Awaitable[None]]:
    """Recreate a destination conflict row removed before a rename migration."""

    async def _restore() -> None:
        await database.upsert_command_conflict(
            snapshot["conflict_key"],
            snapshot["handler_full_name"],
            snapshot["plugin_name"],
            config_id=snapshot["config_id"],
            command_id=snapshot["command_id"],
            status=snapshot["status"],
            resolution=snapshot["resolution"],
            resolved_command=snapshot["resolved_command"],
            note=snapshot["note"],
            extra_data=snapshot["extra_data"],
            auto_generated=snapshot["auto_generated"],
        )

    return _restore


class _StagedModuleCache:
    """Keep reload imports private until their generation is promoted.

    Python owns one process-wide ``sys.modules`` mapping, so a full isolated
    import is not available for ordinary plugin packages. This helper narrows
    the unavoidable cache swap to synchronous import/materialization only. It
    restores the old generation before staged ``initialize()`` can await and
    installs the replacement map only as part of the short publish mutation.
    """

    __slots__ = (
        "_namespace",
        "_root_dir_name",
        "_original_modules",
        "_parent_package",
        "_parent_attribute",
        "_active",
        "staged_modules",
    )

    def __init__(
        self,
        *,
        root_dir_name: str,
        reserved: bool,
        original_modules: dict[str, ModuleType],
        parent_package: ModuleType | None,
        parent_attribute: object,
    ) -> None:
        self._namespace = "astrbot.builtin_stars" if reserved else "data.plugins"
        self._root_dir_name = root_dir_name
        self._original_modules = original_modules
        self._parent_package = parent_package
        self._parent_attribute = parent_attribute
        self._active = False
        self.staged_modules: dict[str, ModuleType] = {}

    @property
    def _prefix(self) -> str:
        return f"{self._namespace}.{self._root_dir_name}"

    def _related_module_names(self) -> tuple[str, ...]:
        prefix = self._prefix
        return tuple(
            module_name
            for module_name in sys.modules
            if module_name == prefix or module_name.startswith(f"{prefix}.")
        )

    def _set_parent_attribute(self, modules: dict[str, ModuleType]) -> None:
        if self._parent_package is None:
            return
        package_module = modules.get(self._prefix)
        if package_module is not None:
            setattr(self._parent_package, self._root_dir_name, package_module)
        elif self._parent_attribute is _MISSING:
            self._parent_package.__dict__.pop(self._root_dir_name, None)
        else:
            setattr(self._parent_package, self._root_dir_name, self._parent_attribute)

    def _replace_modules(self, modules: dict[str, ModuleType]) -> None:
        for module_name in self._related_module_names():
            sys.modules.pop(module_name, None)
        sys.modules.update(modules)
        self._set_parent_attribute(modules)

    def import_module(self, *args: Any, **kwargs: Any) -> ModuleType:
        """Import through a short-lived canonical-name cache substitution."""
        if self._active:
            raise RuntimeError("A staged plugin import is already active")
        self._replace_modules({})
        self._active = True
        try:
            return __import__(*args, **kwargs)
        except BaseException:
            self.restore_original_modules()
            raise

    def capture_staged_modules(self) -> None:
        """Retain the imported generation and immediately restore the live one."""
        if not self._active:
            return
        self.staged_modules = {
            module_name: sys.modules[module_name]
            for module_name in self._related_module_names()
            if isinstance(sys.modules.get(module_name), ModuleType)
        }
        self.restore_original_modules()

    def restore_original_modules(self) -> None:
        """Restore the live generation after a stage attempt or rollback."""
        self._replace_modules(self._original_modules)
        self._active = False

    def promote(self) -> None:
        """Publish the captured staged module objects synchronously."""
        if self._active:
            self.capture_staged_modules()
        self._replace_modules(self.staged_modules)

    def discard(self) -> None:
        """Release unpublished module references while retaining live imports."""
        self.restore_original_modules()
        self.staged_modules.clear()


@dataclass(slots=True)
class _StagedPlugin:
    """A fully initialized plugin generation not yet visible to the runtime."""

    metadata: StarMetadata
    catalog: PluginCatalog
    extensions: PluginExtensionCoordinator
    execution_context: Any
    plugin_context: PluginContext
    loader: PluginRuntimeLoader
    module_cache: _StagedModuleCache


@dataclass(slots=True)
class _PromotionJournalEntry:
    """One replacement committed during an all-plugin reload transaction."""

    staged: _StagedPlugin
    previous: PluginPackageSnapshot
    extensions_promoted: bool = False


class PluginLifecycle:
    """Coordinate live plugin mutations under one instance-owned lock."""

    def __init__(
        self,
        *,
        refresh_platform_commands: Callable[[], Awaitable[None]],
        catalog: PluginCatalog,
        loader: PluginRuntimeLoader,
        packages: PluginPackageInstaller,
        extensions: PluginExtensionCoordinator,
        preferences: SharedPreferences,
        plugin_store_path: str,
        reserved_plugin_path: str,
        background_tasks: set[asyncio.Task[Any]],
    ) -> None:
        self._refresh_platform_commands = refresh_platform_commands
        self._catalog = catalog
        self._loader = loader
        self._packages = packages
        self._extensions = extensions
        self._preferences = preferences
        self._plugin_store_path = plugin_store_path
        self._reserved_plugin_path = reserved_plugin_path
        self._lock = asyncio.Lock()
        self._background_tasks = background_tasks
        self._watch_started = False

    def start(self) -> None:
        """Start optional plugin-file monitoring after full composition."""
        if self._watch_started or os.getenv("ASTRBOT_RELOAD", "0") != "1":
            return
        if awatch is None or PythonFilter is None:
            logger.warning("未安装 watchfiles，无法实现插件的热重载。")
            return
        self._watch_started = True
        create_tracked_task(
            self._background_tasks,
            self._watch_plugin_changes(),
            name="plugin-watch",
        )

    async def stop(self) -> None:
        """Cancel lifecycle-owned watcher and metric tasks exactly once."""
        self._watch_started = False
        await cancel_tracked_tasks(self._background_tasks)

    async def _refresh_command_surfaces(self) -> None:
        self._catalog.refresh_command_catalogs()
        await self._refresh_platform_commands()

    async def load(
        self,
        *,
        specified_module_path: str | None = None,
        specified_dir_name: str | None = None,
        ignore_version_check: bool = False,
        specified_reserved: bool | None = None,
    ) -> tuple[bool, str | None]:
        """Load selected plugins and refresh the command-facing runtime."""
        async with self._lock:
            return await self._load_unlocked(
                specified_module_path=specified_module_path,
                specified_dir_name=specified_dir_name,
                ignore_version_check=ignore_version_check,
                specified_reserved=specified_reserved,
            )

    async def _load_unlocked(
        self,
        *,
        specified_module_path: str | None = None,
        specified_dir_name: str | None = None,
        ignore_version_check: bool = False,
        specified_reserved: bool | None = None,
        live_import_deferred: bool | None = None,
    ) -> tuple[bool, str | None]:
        result = await self._loader.load(
            specified_module_path=specified_module_path,
            specified_dir_name=specified_dir_name,
            ignore_version_check=ignore_version_check,
            specified_reserved=specified_reserved,
            live_import_deferred=live_import_deferred,
        )
        await self._refresh_command_surfaces()
        return result

    async def reload_failed_plugin(self, dir_name: str) -> tuple[bool, str | None]:
        """Retry a failed plugin from its recorded plugin root."""
        async with self._lock:
            record = self._loader.failed_plugin(dir_name)
            if record is None:
                return False, "插件不存在于失败列表中"
            reserved = isinstance(record, dict) and bool(record.get("reserved", False))
            self._loader.cleanup_failed_package(dir_name, reserved=reserved)
            root = self._reserved_plugin_path if reserved else self._plugin_store_path
            plugin_path = str(Path(root) / dir_name)
            await self._packages.ensure_requirements(plugin_path, dir_name)
            success, error = await self._load_unlocked(
                specified_dir_name=dir_name,
                specified_reserved=reserved,
            )
            if success:
                remaining = self._loader.pop_failed_plugin(dir_name)
                # A registered plugin already cleared its own failure in load().
                if isinstance(remaining, _PluginDiscoveryFailure):
                    return False, f"No entry module found for plugin {dir_name}."
                return True, None
            return False, error

    async def reload(
        self,
        specified_plugin_name: str | None = None,
        *,
        load_if_missing: bool = False,
    ) -> tuple[bool, str | None]:
        """Terminate, unpublish, and load one plugin or the complete set.

        Args:
            specified_plugin_name: Plugin metadata name to reload. ``None``
                reloads every published plugin.
            load_if_missing: When the named plugin is not published yet, try to
                load it from the ``data/plugins`` directory with the same name.
        """
        async with self._lock:
            if (
                specified_plugin_name is not None
                and self._catalog.plugins.get_by_name(specified_plugin_name) is None
            ):
                if load_if_missing:
                    return await self._load_installed_plugin(specified_plugin_name)
                return False, f"Plugin {specified_plugin_name} was not found."
            return await self._reload_unlocked(specified_plugin_name)

    async def _load_installed_plugin(
        self,
        plugin_name: str,
    ) -> tuple[bool, str | None]:
        """First-load an installed plugin whose directory matches its name."""
        try:
            PluginRuntimeLoader.validate_importable_name(plugin_name)
        except Exception as exc:
            return False, str(exc)

        store = Path(self._plugin_store_path).resolve()
        plugin_dir = store / plugin_name
        try:
            resolved = plugin_dir.resolve(strict=True)
        except OSError:
            return False, f"插件 {plugin_name} 不存在。"
        if resolved != plugin_dir or not plugin_dir.is_dir():
            return False, f"插件 {plugin_name} 不存在。"
        if not (plugin_dir / "main.py").is_file():
            return False, f"插件 {plugin_name} 缺少 main.py 入口文件。"
        try:
            metadata = PluginRuntimeLoader.load_metadata(str(plugin_dir))
        except Exception as exc:
            return False, str(exc)
        if metadata.name != plugin_name:
            return False, f"插件元数据名称必须与插件目录名 {plugin_name} 一致。"

        success, error = await self._load_unlocked(specified_dir_name=plugin_name)
        if success and self._catalog.plugins.get_by_name(plugin_name) is None:
            return False, f"插件 {plugin_name} 未能注册 Star。"
        return success, error

    async def _reload_unlocked(
        self,
        specified_plugin_name: str | None = None,
    ) -> tuple[bool, str | None]:
        """Stage and promote replacement plugin generations.

        The old generation deliberately remains published while the new
        package is imported and initialized in isolated catalogs.  This keeps
        active handlers, tools, adapter descriptors, and Dashboard extension
        actions available if the replacement fails to load.
        """
        selected: list[StarMetadata]
        if specified_plugin_name is None:
            selected = list(self._catalog.plugins.all())
        else:
            plugin = self._catalog.plugins.get_by_name(specified_plugin_name)
            selected = [plugin] if plugin is not None else []

        if not selected:
            # Reloading every plugin with an empty catalog still performs a
            # regular discovery pass.
            return await self._load_unlocked()

        staged_generations: list[_StagedPlugin] = []
        promotion_journal: list[_PromotionJournalEntry] = []
        try:
            for metadata in selected:
                staged, error = await self._stage_reload_generation(metadata)
                if staged is None:
                    await self._discard_staged_generations(staged_generations)
                    return False, error
                staged_generations.append(staged)

            # Every catalog and extension collision is preflighted before an
            # active generation is touched. This makes the following mutation
            # sequence a journaled transaction instead of a series of
            # independently visible reloads.
            self._validate_staged_generations(selected, staged_generations)

            for staged in staged_generations:
                current = self._catalog.plugins.get_by_module(
                    staged.metadata.module_path
                )
                if current is None:
                    raise RuntimeError(
                        "Plugin disappeared while its reload generation was staged",
                    )
                previous = self._catalog.snapshot_package(current)
                try:
                    self._catalog.promote_staged_package(
                        current,
                        staged.catalog,
                        staged.metadata,
                    )
                    self._promote_staged_modules(staged)
                    self._catalog.refresh_plugin_log_modules(staged.metadata)
                    self._promote_staged_context(staged)
                except BaseException:
                    self._catalog.restore_package(previous)
                    self._restore_staged_modules(staged)
                    self._catalog.refresh_plugin_log_modules(previous.metadata)
                    raise
                promotion_journal.append(
                    _PromotionJournalEntry(staged=staged, previous=previous),
                )

            await self._loader.sync_command_configs()
            await self._refresh_command_surfaces()

            for entry in promotion_journal:
                current = entry.previous.metadata
                await self._extensions.promote_staged_generation(
                    entry.staged.extensions,
                    current,
                    entry.staged.metadata,
                    reason="reload",
                )
                entry.extensions_promoted = True

            for entry in promotion_journal:
                try:
                    await self.terminate_plugin(entry.previous.metadata)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(traceback.format_exc())
                    logger.warning(
                        "插件 %s 未被正常终止: %s, 可能会导致该插件运行不正常。",
                        entry.previous.metadata.name,
                        exc,
                    )
            # The transaction can no longer roll back, so hand the promoted
            # contexts the process-wide task registry. Until this point they
            # must keep their staging set so a rollback cannot cancel live work.
            self._adopt_promoted_background_tasks(promotion_journal)
            return True, None
        except asyncio.CancelledError:
            await self._rollback_promotions(promotion_journal)
            await self._discard_staged_generations(staged_generations)
            raise
        except Exception as exc:
            await self._rollback_promotions(promotion_journal)
            await self._discard_staged_generations(staged_generations)
            logger.error("插件热重载 staging/promotion 失败: %s", exc, exc_info=True)
            return False, str(exc)

    @staticmethod
    def _metadata_for_staged_path(
        selected: list[StarMetadata],
        staged_metadata: StarMetadata,
    ) -> StarMetadata:
        """Find the original metadata for a staged entry module."""
        for metadata in selected:
            if metadata.module_path == staged_metadata.module_path:
                return metadata
        raise RuntimeError(
            f"No live plugin generation for {staged_metadata.module_path!r}",
        )

    def _validate_staged_generations(
        self,
        selected: list[StarMetadata],
        staged_generations: list[_StagedPlugin],
    ) -> None:
        """Preflight live and cross-stage declaration collisions."""
        seen_providers: dict[str, str] = {}
        seen_platforms: dict[str, str] = {}
        seen_handlers: dict[str, str] = {}
        seen_tools: dict[str, str] = {}
        seen_extension_ids: dict[str, str] = {}

        def require_unique(
            seen: dict[str, str],
            value: str,
            module_path: str,
            label: str,
        ) -> None:
            previous = seen.setdefault(value, module_path)
            if previous != module_path:
                raise ValueError(
                    f"{label} collision between staged plugins: {value!r}",
                )

        for staged in staged_generations:
            current = self._catalog.plugins.get_by_module(
                staged.metadata.module_path,
            ) or self._metadata_for_staged_path(selected, staged.metadata)
            self._catalog.validate_staged_package(
                current,
                staged.catalog,
                staged.metadata,
            )
            self._extensions.validate_staged_generation(
                staged.extensions,
                current,
                staged.metadata,
            )

            module_path = staged.metadata.module_path or ""
            for (
                registration
            ) in staged.catalog.runtime_catalogs.providers.registrations():
                require_unique(
                    seen_providers,
                    registration.descriptor.type,
                    module_path,
                    "Provider adapter type",
                )
            for (
                registration
            ) in staged.catalog.runtime_catalogs.platforms.registrations():
                require_unique(
                    seen_platforms,
                    registration.descriptor.name,
                    module_path,
                    "Platform adapter name",
                )
            for handler in staged.catalog.runtime_catalogs.handlers:
                require_unique(
                    seen_handlers,
                    handler.handler_full_name,
                    module_path,
                    "Handler",
                )
            for tool in staged.catalog.runtime_catalogs.tools.func_list:
                require_unique(seen_tools, tool.name, module_path, "Tool name")
            for extension in staged.extensions.registry.snapshots():
                require_unique(
                    seen_extension_ids,
                    extension.extension_id,
                    module_path,
                    "Dashboard extension ID",
                )

    async def _rollback_promotions(
        self,
        promotion_journal: list[_PromotionJournalEntry],
    ) -> None:
        """Restore all already-published generations after batch failure."""
        for entry in reversed(promotion_journal):
            try:
                if entry.extensions_promoted:
                    await self._extensions.deactivate(
                        entry.staged.metadata,
                        reason="reload_rollback",
                        release=True,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error(
                    "Failed to deactivate promoted plugin %s during rollback",
                    entry.previous.metadata.name,
                    exc_info=True,
                )
        # Restore catalog declarations in original promotion order. Handler and
        # tool registries preserve stable ordering for equal priorities, so a
        # reverse restore would visibly reorder unrelated plugin commands.
        for entry in promotion_journal:
            try:
                self._catalog.restore_package(entry.previous)
                self._restore_staged_modules(entry.staged)
                self._catalog.refresh_plugin_log_modules(entry.previous.metadata)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error(
                    "Failed to restore promoted plugin %s during rollback",
                    entry.previous.metadata.name,
                    exc_info=True,
                )
        for entry in promotion_journal:
            if not entry.extensions_promoted:
                continue
            try:
                await self._extensions.initialize(entry.previous.metadata)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error(
                    "Failed to restore Dashboard extension for plugin %s",
                    entry.previous.metadata.name,
                    exc_info=True,
                )
        if promotion_journal:
            try:
                await self._refresh_command_surfaces()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error(
                    "Failed to refresh command surfaces after plugin rollback",
                    exc_info=True,
                )

    @staticmethod
    def _promote_staged_modules(staged: _StagedPlugin) -> None:
        module_cache = getattr(staged, "module_cache", None)
        if isinstance(module_cache, _StagedModuleCache):
            module_cache.promote()

    @staticmethod
    def _restore_staged_modules(staged: _StagedPlugin) -> None:
        module_cache = getattr(staged, "module_cache", None)
        if isinstance(module_cache, _StagedModuleCache):
            module_cache.restore_original_modules()

    async def _stage_reload_generation(
        self,
        current: StarMetadata,
    ) -> tuple[_StagedPlugin | None, str | None]:
        """Build a replacement generation without mutating the live catalog."""
        module_path = current.module_path
        root_dir_name = current.root_dir_name
        if not module_path or not root_dir_name:
            return None, "插件缺少重载所需的模块路径或根目录信息"

        namespace = "astrbot.builtin_stars" if current.reserved else "data.plugins"
        parent_package = sys.modules.get(namespace)
        parent_attribute = (
            getattr(parent_package, root_dir_name, _MISSING)
            if isinstance(parent_package, ModuleType)
            else _MISSING
        )
        original_modules = {
            name: sys.modules[name]
            for name in self._loader.related_modules(
                root_dir_name,
                reserved=current.reserved,
            )
            if isinstance(sys.modules.get(name), ModuleType)
        }
        module_cache = _StagedModuleCache(
            root_dir_name=root_dir_name,
            reserved=current.reserved,
            original_modules=original_modules,
            parent_package=(
                parent_package if isinstance(parent_package, ModuleType) else None
            ),
            parent_attribute=parent_attribute,
        )

        staging_catalogs = RuntimeCatalogs()
        staging_registry = DashboardExtensionRegistry()
        staging_extensions = PluginExtensionCoordinator(staging_registry)
        staging_execution_context = copy.copy(self._loader._execution_context)
        staging_execution_context.catalogs = staging_catalogs
        # ``copy.copy`` is only appropriate for the immutable/shared service
        # ports. These containers receive registrations or task ownership and
        # must never be shared with the published execution context.
        staging_execution_context._register_tasks = []
        staging_execution_context.background_tasks = set()
        staging_execution_context._star_manager = None
        staging_execution_context.dashboard_extension_registry = staging_registry
        staging_execution_context.dashboard_extensions = DashboardExtensionAccess(
            staging_registry,
        )
        staging_context = PluginContext.from_execution_context(
            staging_execution_context,
        )
        staging_context._bind_plugin_lifecycle_control(self)
        staging_catalog = PluginCatalog(staging_catalogs, live_logging=False)
        staging_loader = PluginRuntimeLoader(
            execution_context=staging_execution_context,
            catalog=staging_catalog,
            extensions=staging_extensions,
            plugin_context=staging_context,
            preferences=self._preferences,
            packages=self._packages,
            plugin_store_path=self._plugin_store_path,
            plugin_config_path=self._loader._plugin_config_path,
            reserved_plugin_path=self._reserved_plugin_path,
            module_importer=module_cache.import_module,
            after_module_materialized=module_cache.capture_staged_modules,
        )

        inactivated_plugins = await self._preferences.global_get(
            "inactivated_plugins",
            [],
        )
        deferred_activation = (
            current.import_deferred and module_path not in inactivated_plugins
        )
        self._loader.clear_plugin_bytecode(
            root_dir_name,
            reserved=current.reserved,
        )
        try:
            success, error = await staging_loader.load(
                specified_module_path=module_path,
                specified_dir_name=root_dir_name,
                sync_command_configs_after_load=False,
                deferred_activation=deferred_activation,
                live_import_deferred=current.import_deferred,
            )
            replacement = staging_catalog.plugins.get_by_module(module_path)
            if not success or replacement is None:
                await self._discard_staged_generation(
                    catalog=staging_catalog,
                    extensions=staging_extensions,
                    metadata=replacement,
                    root_dir_name=root_dir_name,
                    reserved=current.reserved,
                    execution_context=staging_execution_context,
                )
                return None, error or "插件重载 staging 未产生新的运行时"
            return (
                _StagedPlugin(
                    metadata=replacement,
                    catalog=staging_catalog,
                    extensions=staging_extensions,
                    execution_context=staging_execution_context,
                    plugin_context=staging_context,
                    loader=staging_loader,
                    module_cache=module_cache,
                ),
                None,
            )
        except asyncio.CancelledError:
            await self._discard_staged_generation(
                catalog=staging_catalog,
                extensions=staging_extensions,
                metadata=staging_catalog.plugins.get_by_module(module_path),
                root_dir_name=root_dir_name,
                reserved=current.reserved,
                execution_context=staging_execution_context,
            )
            raise
        except Exception as exc:
            await self._discard_staged_generation(
                catalog=staging_catalog,
                extensions=staging_extensions,
                metadata=staging_catalog.plugins.get_by_module(module_path),
                root_dir_name=root_dir_name,
                reserved=current.reserved,
                execution_context=staging_execution_context,
            )
            return None, str(exc)
        finally:
            # If materialization failed before the loader's hook ran, this
            # still restores the old generation before another coroutine can
            # observe the failed import cache.
            module_cache.restore_original_modules()

    async def _discard_staged_generations(
        self,
        staged_generations: list[_StagedPlugin],
    ) -> None:
        """Dispose unpromoted generations and restore their module objects."""
        for staged in reversed(staged_generations):
            current = self._catalog.plugins.get_by_module(staged.metadata.module_path)
            if current is staged.metadata:
                continue
            await self._discard_staged_generation(
                catalog=staged.catalog,
                extensions=staged.extensions,
                metadata=staged.metadata,
                root_dir_name=staged.metadata.root_dir_name or "",
                reserved=staged.metadata.reserved,
                execution_context=staged.execution_context,
            )
            module_cache = getattr(staged, "module_cache", None)
            if isinstance(module_cache, _StagedModuleCache):
                module_cache.discard()

    async def _discard_staged_generation(
        self,
        *,
        catalog: PluginCatalog,
        extensions: PluginExtensionCoordinator,
        metadata: StarMetadata | None,
        root_dir_name: str,
        reserved: bool,
        execution_context: Any | None = None,
    ) -> None:
        """Terminate one unpublished generation and remove its staging state."""
        if metadata is not None:
            try:
                await extensions.deactivate(
                    metadata,
                    reason="reload_rollback",
                    release=True,
                )
                instance = metadata.star_cls
                terminate = getattr(instance, "terminate", None)
                if callable(terminate):
                    result = terminate()
                    if isinstance(result, Awaitable):
                        await result
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Failed to terminate staged plugin %s during rollback",
                    metadata.name,
                    exc_info=True,
                )
        self._close_staged_registered_tasks(execution_context)
        background_tasks = getattr(execution_context, "background_tasks", None)
        if isinstance(background_tasks, set):
            await cancel_tracked_tasks(background_tasks)
        if root_dir_name:
            # A staging catalog is private, while the process module cache is
            # live. Do not call ``PluginRuntimeLoader.cleanup_failed_package``
            # here: it would purge the restored live generation.
            catalog.cleanup_failed_package(root_dir_name, reserved=reserved)
        else:
            # A malformed metadata object cannot be discovered by prefix, but
            # the temporary catalog is still private and safe to clear.
            catalog.runtime_catalogs.handlers.clear()
            catalog.runtime_catalogs.tools.func_list.clear()
            catalog.runtime_catalogs.plugins.clear()

    @staticmethod
    def _close_staged_registered_tasks(execution_context: Any | None) -> None:
        """Close deprecated staged task registrations instead of leaking them."""
        registered_tasks = getattr(execution_context, "_register_tasks", ())
        for task in registered_tasks:
            close = getattr(task, "close", None)
            if callable(close):
                close()
        if isinstance(registered_tasks, list):
            registered_tasks.clear()

    def _adopt_promoted_background_tasks(
        self,
        promotion_journal: list[_PromotionJournalEntry],
    ) -> None:
        """Move promoted generations onto the process-wide task registry."""
        live_tasks = getattr(
            self._loader._execution_context,
            "background_tasks",
            None,
        )
        if not isinstance(live_tasks, set):
            return
        for entry in promotion_journal:
            staged_tasks = getattr(
                entry.staged.execution_context,
                "background_tasks",
                None,
            )
            if not isinstance(staged_tasks, set):
                continue
            for task in list(staged_tasks):
                if task.done():
                    staged_tasks.discard(task)
                    continue
                live_tasks.add(task)
                task.add_done_callback(live_tasks.discard)
            entry.staged.execution_context.background_tasks = live_tasks

    def _promote_staged_context(self, staged: _StagedPlugin) -> None:
        """Point retained plugin capability facades at the live runtime."""
        live_execution_context = self._loader._execution_context
        staged_tasks = getattr(staged.execution_context, "background_tasks", None)
        live_tasks = getattr(live_execution_context, "background_tasks", None)
        if isinstance(staged_tasks, set) and isinstance(live_tasks, set):
            live_tasks.update(staged_tasks)
            # Keep staging ownership separate: a later rollback must cancel
            # only the staged generation's tasks, never the process-wide set.
            staged.execution_context.background_tasks = staged_tasks
        self._close_staged_registered_tasks(staged.execution_context)
        staged.execution_context.catalogs = self._catalog.runtime_catalogs
        staged.execution_context.dashboard_extension_registry = (
            self._extensions.registry
        )
        staged.execution_context.dashboard_extensions = DashboardExtensionAccess(
            self._extensions.registry,
        )
        staged.plugin_context.dashboard_extensions = DashboardExtensionAccess(
            self._extensions.registry,
        )
        staged.plugin_context._rebind_runtime_catalogs(
            self._catalog.runtime_catalogs,
        )

    async def install_plugin(
        self,
        repo_url: str,
        proxy: str = "",
        ignore_version_check: bool = False,
        download_url: str = "",
    ) -> dict[str, str | None] | None:
        """Install a repository plugin through the package installer."""
        async with self._lock:
            return await self._packages.install_from_repository(
                repo_url=repo_url,
                proxy=proxy,
                ignore_version_check=ignore_version_check,
                download_url=download_url,
                loader=self._loader,
                load_plugin=self._load_unlocked,
                reload_plugin=self._reload_unlocked,
                terminate_plugin=self.terminate_plugin,
                begin_rename=self._begin_rename,
            )

    async def install_plugin_from_file(
        self,
        zip_file_path: str,
        ignore_version_check: bool = False,
    ) -> dict[str, str | None] | None:
        """Install an uploaded plugin archive through the package installer."""
        async with self._lock:
            return await self._packages.install_from_file(
                zip_file_path=zip_file_path,
                ignore_version_check=ignore_version_check,
                loader=self._loader,
                load_plugin=self._load_unlocked,
                reload_plugin=self._reload_unlocked,
                terminate_plugin=self.terminate_plugin,
                begin_rename=self._begin_rename,
            )

    async def update_plugin(
        self,
        plugin_name: str,
        proxy: str = "",
        download_url: str = "",
        repo_url: str = "",
        *,
        failed_dir_name: str | None = None,
    ) -> None:
        """Update one non-bundled plugin under the lifecycle lock."""
        async with self._lock:
            await self._packages.update(
                plugin_name,
                proxy=proxy,
                download_url=download_url,
                repo_url=repo_url,
                loader=self._loader,
                load_plugin=self._load_unlocked,
                reload_plugin=self._reload_unlocked,
                terminate_plugin=self.terminate_plugin,
                begin_rename=self._begin_rename,
                failed_dir_name=failed_dir_name,
            )

    async def _begin_rename(
        self,
        metadata: StarMetadata,
        replacement: StarMetadata,
    ) -> RenameUndo:
        """Retire one case-renamed generation and migrate its persisted state."""
        await self._retire_replaced_plugin(metadata)
        undo = await self._migrate_renamed_plugin_state(metadata, replacement)

        async def _discard_replacement() -> None:
            current = None
            module_path = replacement.module_path
            if module_path:
                current = self._catalog.plugins.get_by_module(module_path)
            if current is None and replacement.root_dir_name:
                plugins = getattr(self._catalog, "plugins", None)
                if plugins is not None:
                    for candidate in plugins.all():
                        if (
                            candidate is not metadata
                            and candidate.root_dir_name == replacement.root_dir_name
                        ):
                            current = candidate
                            break
            if current is None:
                return
            try:
                await self._extensions.deactivate(
                    current,
                    reason="rename_rollback",
                    release=True,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "插件 %s 回滚时停用 Dashboard 扩展失败",
                    current.name,
                    exc_info=True,
                )
            try:
                await self.terminate_plugin(current)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "插件 %s 回滚时终止失败",
                    current.name,
                    exc_info=True,
                )
            if current.module_path:
                self._loader.unpublish_plugin(current.module_path)
            await self._refresh_command_surfaces()

        return RenameUndo(
            undo,
            commit=undo.commit,
            discard_replacement=_discard_replacement,
        )

    async def _retire_replaced_plugin(self, metadata: StarMetadata) -> None:
        """Drop a live generation before its directory is case-renamed."""
        try:
            await self._extensions.deactivate(metadata, reason="rename", release=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "插件 %s 替换时停用 Dashboard 扩展失败",
                metadata.name,
                exc_info=True,
            )
        if metadata.module_path:
            self._loader.unpublish_plugin(metadata.module_path)
        await self._refresh_command_surfaces()

    async def _migrate_renamed_plugin_state(
        self,
        old: StarMetadata,
        new: StarMetadata,
    ) -> RenameUndo:
        """Move state keyed by the old plugin directory to the renamed one.

        All preference, config-file, data-directory, and command rows that
        embed the plugin name are migrated before the replacement loads. That
        ordering keeps a disabled plugin's activation state, plugin config,
        and command settings attached to the renamed package. The returned
        undo restores the old keys when loading the replacement fails.
        """
        old_root = old.root_dir_name or ""
        new_root = new.root_dir_name or ""
        old_name = old.name or old_root
        new_name = new.name or new_root
        old_module_path = old.module_path or ""
        new_module_path = new.module_path or ""
        old_prefix = (
            PluginCatalog.module_prefix(old)
            if old_module_path and old.root_dir_name
            else ""
        )
        new_prefix = (
            PluginCatalog.module_prefix(new)
            if new_module_path and new.root_dir_name
            else ""
        )
        undo_actions: list[Callable[[], Awaitable[None]]] = []
        cleanup_actions: list[Callable[[], Awaitable[None]]] = []

        def _transaction() -> RenameUndo:
            undo = _undo_actions(undo_actions, old_name)
            cleanup = _cleanup_actions(cleanup_actions, old_name)

            async def _restore_and_cleanup() -> None:
                try:
                    await undo()
                finally:
                    await cleanup()

            return RenameUndo(_restore_and_cleanup, commit=cleanup)

        if old_root == new_root and old_name == new_name:
            return _transaction()
        # Name-keyed state belongs to one logical plugin identity. A failed
        # residue can record a stale name unrelated to the incoming package,
        # so only a case-equivalent name change may move that state.
        name_renamed = bool(
            old_name
            and new_name
            and old_name != new_name
            and _names_match_ignoring_case(old_name, new_name)
        )
        state_old_name = old_name if name_renamed else ""
        state_new_name = new_name if name_renamed else ""
        raw_old_plugin_id = getattr(old, "plugin_id", "")
        raw_new_plugin_id = getattr(new, "plugin_id", "")
        old_plugin_id = raw_old_plugin_id if isinstance(raw_old_plugin_id, str) else ""
        new_plugin_id = raw_new_plugin_id if isinstance(raw_new_plugin_id, str) else ""
        plugin_id_renamed = bool(
            name_renamed
            and old_plugin_id
            and new_plugin_id
            and old_plugin_id != new_plugin_id
            and _names_match_ignoring_case(old_plugin_id, new_plugin_id)
        )

        try:
            if (
                old_module_path
                and new_module_path
                and old_module_path != new_module_path
            ):
                await self._migrate_inactivated_plugin_preference(
                    old_module_path,
                    new_module_path,
                    undo_actions,
                )
            if old_prefix and new_prefix and old_prefix != new_prefix:
                await self._migrate_parallel_tool_preference(
                    old_prefix,
                    new_prefix,
                    undo_actions,
                )

            if name_renamed:
                await self._migrate_alter_cmd_preference(
                    old_name,
                    new_name,
                    undo_actions,
                    old_plugin_id=old_plugin_id if plugin_id_renamed else "",
                    new_plugin_id=new_plugin_id if plugin_id_renamed else "",
                )
                await self._migrate_plugin_set_preferences(
                    old_name,
                    new_name,
                    undo_actions,
                )
                action = self._migrate_plugin_log_level(old_name, new_name)
                if action is not None:
                    undo_actions.append(action)
                await self._migrate_session_plugin_preferences(
                    old_name,
                    new_name,
                    undo_actions,
                )
                if plugin_id_renamed:
                    await self._migrate_plugin_scoped_preferences(
                        old_plugin_id,
                        new_plugin_id,
                        undo_actions,
                    )
                    await self._migrate_plugin_authorization_actions(
                        old_plugin_id,
                        new_plugin_id,
                        undo_actions,
                    )

            if old_root and new_root:
                await self._migrate_plugin_route_preferences(
                    old_root,
                    new_root,
                    undo_actions,
                )
                await self._migrate_plugin_install_sources_preference(
                    old_root,
                    new_root,
                    state_old_name,
                    state_new_name,
                    undo_actions,
                )

            self._rename_plugin_file_state(
                old_root,
                new_root,
                state_old_name,
                state_new_name,
                undo_actions,
                cleanup_actions,
            )

            database = getattr(self._loader._execution_context, "database", None)
            if (
                database is not None
                and old_prefix
                and new_prefix
                and (old_prefix != new_prefix or name_renamed)
            ):
                await self._migrate_renamed_command_state(
                    database,
                    old_module_prefix=old_prefix,
                    new_module_prefix=new_prefix,
                    old_name=state_old_name,
                    new_name=new_name,
                    conflict_old_name=old_name,
                    undo_actions=undo_actions,
                )
        except BaseException:
            await _rollback_undo_actions(undo_actions, old_name)
            await _cleanup_actions(cleanup_actions, old_name)()
            raise
        return _transaction()

    async def _migrate_inactivated_plugin_preference(
        self,
        old_module_path: str,
        new_module_path: str,
        undo_actions: list[Callable[[], Awaitable[None]]],
    ) -> None:
        original = await self._preferences.global_get("inactivated_plugins", [])
        if not isinstance(original, list) or old_module_path not in original:
            return
        migrated = [
            new_module_path if item == old_module_path else item for item in original
        ]

        async def _restore() -> None:
            # Re-read the live list so concurrent edits to other plugins
            # survive; only this migration's rename is reversed.
            current = await self._preferences.global_get("inactivated_plugins", [])
            if not isinstance(current, list):
                return
            restored = [
                old_module_path if item == new_module_path else item for item in current
            ]
            await self._preferences.global_put("inactivated_plugins", restored)

        undo_actions.append(_restore)
        await self._preferences.global_put("inactivated_plugins", migrated)

    async def _migrate_alter_cmd_preference(
        self,
        old_name: str,
        new_name: str,
        undo_actions: list[Callable[[], Awaitable[None]]],
        *,
        old_plugin_id: str = "",
        new_plugin_id: str = "",
    ) -> None:
        original = await self._preferences.global_get("alter_cmd", {})
        if not isinstance(original, dict):
            return
        old_entries = original.get(old_name)
        if old_name not in original or not isinstance(old_entries, dict):
            return
        migrated = _rename_alter_cmd_plugin(
            original,
            old_name,
            new_name,
            old_plugin_id=old_plugin_id,
            new_plugin_id=new_plugin_id,
        )
        if migrated is None:
            return
        had_destination = new_name in original
        raw_destination = copy.deepcopy(original[new_name]) if had_destination else None
        destination_entries = (
            raw_destination if isinstance(raw_destination, dict) else None
        )
        migrated_command_ids = _rename_alter_cmd_entries(
            old_entries, old_name, new_name
        )
        old_snapshot = copy.deepcopy(old_entries)

        async def _restore() -> None:
            current = await self._preferences.global_get("alter_cmd", {})
            if not isinstance(current, dict):
                return
            restored = dict(current)
            restored_old = copy.deepcopy(old_snapshot)
            if isinstance(current.get(old_name), dict):
                restored_old.update(copy.deepcopy(current[old_name]))
            restored[old_name] = restored_old
            if had_destination and destination_entries is None:
                restored[new_name] = copy.deepcopy(raw_destination)
            elif isinstance(current.get(new_name), dict):
                destination = dict(current[new_name])
                for command_id in migrated_command_ids:
                    if (
                        destination_entries is not None
                        and command_id in destination_entries
                    ):
                        destination[command_id] = copy.deepcopy(
                            destination_entries[command_id]
                        )
                    else:
                        destination.pop(command_id, None)
                if destination or had_destination:
                    restored[new_name] = destination
                else:
                    restored.pop(new_name, None)
            elif not had_destination:
                restored.pop(new_name, None)
            await self._preferences.global_put("alter_cmd", restored)

        undo_actions.append(_restore)
        await self._preferences.global_put("alter_cmd", migrated)

    async def _migrate_plugin_set_preferences(
        self,
        old_name: str,
        new_name: str,
        undo_actions: list[Callable[[], Awaitable[None]]],
    ) -> None:
        """Rewrite profile plugin allowlists that reference the old plugin name."""
        config_manager = getattr(
            self._loader._execution_context,
            "astrbot_config_mgr",
            None,
        )
        confs = getattr(config_manager, "confs", None)
        if not isinstance(confs, Mapping):
            return
        committed: list[tuple[str, _SavableProfileConfig]] = []
        for conf_id, conf in list(confs.items()):
            if not isinstance(conf, Mapping) or not callable(
                getattr(conf, "save_config_async", None)
            ):
                continue
            profile = cast(_SavableProfileConfig, conf)
            raw_plugin_set = profile.get("plugin_set")
            if not isinstance(raw_plugin_set, list) or old_name not in raw_plugin_set:
                continue
            profile_key = str(conf_id)
            previous = list(raw_plugin_set)
            had_destination = new_name in previous
            updated = _rename_plugin_names(previous, old_name, new_name)
            if updated is None:
                continue

            def _build_restore_payload(
                profile: _SavableProfileConfig = profile,
                had_destination: bool = had_destination,
            ) -> dict[str, Any] | None:
                current = profile.get("plugin_set")
                if not isinstance(current, list):
                    return None
                restored: list[Any] = []
                replaced = False
                for index, item in enumerate(current):
                    if item == new_name and not replaced:
                        restored.append(old_name)
                        if had_destination and new_name not in current[index + 1 :]:
                            # The pre-existing destination entry and the
                            # migrated source entry collapsed into one value;
                            # restore both so neither is dropped.
                            restored.append(new_name)
                        replaced = True
                    else:
                        restored.append(item)
                if not replaced:
                    return None
                return {"plugin_set": restored}

            def _refresh(
                profile_key: str = profile_key,
            ) -> Callable[[dict[str, Any]], None]:
                def _on_restored(restored: dict[str, Any]) -> None:
                    plugin_set = restored.get("plugin_set")
                    if isinstance(plugin_set, list):
                        self._refresh_command_catalog_scope(profile_key, plugin_set)

                return _on_restored

            await _save_profile_migration(
                profile=profile,
                profile_key=profile_key,
                payload={"plugin_set": updated},
                build_restore_payload=_build_restore_payload,
                undo_actions=undo_actions,
                on_restored=_refresh(),
            )
            committed.append((profile_key, profile))
        for conf_id, profile in committed:
            current = profile.get("plugin_set")
            if isinstance(current, list):
                self._refresh_command_catalog_scope(conf_id, current)

    async def _migrate_plugin_route_preferences(
        self,
        old_root: str,
        new_root: str,
        undo_actions: list[Callable[[], Awaitable[None]]],
    ) -> None:
        """Rewrite profile BTW plugin routes keyed by the plugin directory name."""
        if not old_root or not new_root or old_root == new_root:
            return
        config_manager = getattr(
            self._loader._execution_context,
            "astrbot_config_mgr",
            None,
        )
        confs = getattr(config_manager, "confs", None)
        if not isinstance(confs, Mapping):
            return
        for conf_id, conf in list(confs.items()):
            if not isinstance(conf, Mapping) or not callable(
                getattr(conf, "save_config_async", None)
            ):
                continue
            profile = cast(_SavableProfileConfig, conf)
            raw_btw = profile.get("btw")
            if not isinstance(raw_btw, Mapping):
                continue
            raw_routes = raw_btw.get("plugin_routes")
            if not isinstance(raw_routes, list):
                continue
            destination_routes = [
                copy.deepcopy(route)
                for route in raw_routes
                if isinstance(route, Mapping) and route.get("plugin_id") == new_root
            ]
            updated_routes: list[Any] = []
            migrated_slots: list[tuple[int, dict[str, Any], Any]] = []
            changed = False
            for route in raw_routes:
                if isinstance(route, Mapping) and route.get("plugin_id") == old_root:
                    migrated_route = dict(route)
                    migrated_route["plugin_id"] = new_root
                    migrated_slots.append(
                        (len(updated_routes), migrated_route, copy.deepcopy(route))
                    )
                    updated_routes.append(migrated_route)
                    changed = True
                elif (
                    destination_routes
                    and isinstance(route, Mapping)
                    and route.get("plugin_id") == new_root
                ):
                    # The live source route replaces a stale destination route
                    # instead of leaving two routes for the same plugin id.
                    continue
                else:
                    updated_routes.append(route)
            if not changed:
                continue
            updated_btw = copy.deepcopy(dict(raw_btw))
            updated_btw["plugin_routes"] = updated_routes

            def _build_restore_payload(
                profile: _SavableProfileConfig = profile,
                destination_routes: list[Any] = destination_routes,
                migrated_slots: list[tuple[int, dict[str, Any], Any]] = migrated_slots,
            ) -> dict[str, Any] | None:
                current_btw = profile.get("btw")
                if not isinstance(current_btw, Mapping):
                    return None
                current_routes = current_btw.get("plugin_routes")
                if not isinstance(current_routes, list):
                    return None
                remaining = list(migrated_slots)
                restored_routes: list[Any] = []
                changed = False
                for index, route in enumerate(current_routes):
                    if (
                        isinstance(route, Mapping)
                        and route.get("plugin_id") == new_root
                    ):
                        matched = next(
                            (
                                slot
                                for slot in remaining
                                if slot[0] == index or dict(route) == slot[1]
                            ),
                            None,
                        )
                        if matched is not None:
                            remaining.remove(matched)
                            restored_route = dict(route)
                            restored_route["plugin_id"] = old_root
                            restored_routes.append(restored_route)
                            changed = True
                            continue
                    restored_routes.append(route)
                for _index, _migrated, original in remaining:
                    restored_routes.append(copy.deepcopy(original))
                    changed = True
                if destination_routes and not any(
                    isinstance(route, Mapping) and route.get("plugin_id") == new_root
                    for route in restored_routes
                ):
                    # Restore the stale destination routes the migration
                    # replaced, unless a destination route was added again.
                    restored_routes.extend(copy.deepcopy(destination_routes))
                    changed = True
                if not changed:
                    return None
                restored_btw = copy.deepcopy(dict(current_btw))
                restored_btw["plugin_routes"] = restored_routes
                return {"btw": restored_btw}

            await _save_profile_migration(
                profile=profile,
                profile_key=str(conf_id),
                payload={"btw": updated_btw},
                build_restore_payload=_build_restore_payload,
                undo_actions=undo_actions,
            )

    def _refresh_command_catalog_scope(
        self,
        config_id: str,
        plugin_set: list[Any],
    ) -> None:
        """Rebuild the profile command catalog after its plugin allowlist changed."""
        refresh = getattr(self._catalog, "refresh_command_catalog_scope", None)
        if not callable(refresh):
            return
        plugin_names = (
            None
            if plugin_set == ["*"]
            else [str(item) for item in plugin_set if str(item).strip()]
        )
        refresh(config_id, plugin_names)

    async def _migrate_session_plugin_preferences(
        self,
        old_name: str,
        new_name: str,
        undo_actions: list[Callable[[], Awaitable[None]]],
    ) -> None:
        """Rewrite per-session plugin enable/disable lists keyed by plugin name."""
        raw_range_get = getattr(self._preferences, "range_get_async", None)
        if not callable(raw_range_get):
            return
        range_get = cast(Callable[..., Awaitable[Any]], raw_range_get)
        try:
            rows = await range_get("umo", None, _SESSION_PLUGIN_CONFIG_KEY)
        except Exception:
            logger.warning("读取会话插件规则失败，跳过改名迁移", exc_info=True)
            return
        if not isinstance(rows, list):
            return
        for row in rows:
            scope_id = getattr(row, "scope_id", None)
            stored = getattr(row, "value", None)
            if not isinstance(scope_id, str) or not isinstance(stored, dict):
                continue
            raw_value = stored.get("val")
            if not isinstance(raw_value, dict):
                continue
            session_config = raw_value.get(scope_id)
            if not isinstance(session_config, dict):
                continue
            migrated = _rename_session_plugin_config(session_config, old_name, new_name)
            if migrated is None:
                continue
            new_value = dict(raw_value)
            new_value[scope_id] = migrated
            original_value = copy.deepcopy(raw_value)

            async def _restore(
                scope_id=scope_id,
                original_value=original_value,
            ) -> None:
                try:
                    await self._preferences.session_put(
                        scope_id,
                        _SESSION_PLUGIN_CONFIG_KEY,
                        original_value,
                    )
                except Exception:
                    logger.warning(
                        "还原会话插件规则失败: %s",
                        scope_id,
                        exc_info=True,
                    )

            undo_actions.append(_restore)
            await self._preferences.session_put(
                scope_id,
                _SESSION_PLUGIN_CONFIG_KEY,
                new_value,
            )

    async def _migrate_plugin_install_sources_preference(
        self,
        old_root: str,
        new_root: str,
        old_name: str,
        new_name: str,
        undo_actions: list[Callable[[], Awaitable[None]]],
    ) -> None:
        """Move the persisted install-source record to the renamed plugin root."""
        original = await self._preferences.global_get(PLUGIN_INSTALL_SOURCES_KEY, {})
        if not isinstance(original, dict) or old_root not in original:
            return
        entry = original.get(old_root)
        if not isinstance(entry, dict):
            return
        migrated_entry = dict(entry)
        if old_root != new_root:
            migrated_entry["root_dir_name"] = new_root
        if old_name != new_name:
            if migrated_entry.get("name") == old_name:
                migrated_entry["name"] = new_name
            if migrated_entry.get("marketplace_name") == old_name.replace("_", "-"):
                migrated_entry["marketplace_name"] = new_name.replace("_", "-")
        if old_root == new_root and migrated_entry == entry:
            return
        had_destination = new_root != old_root and new_root in original
        raw_destination = copy.deepcopy(original[new_root]) if had_destination else None
        migrated = dict(original)
        migrated.pop(old_root)
        migrated[new_root] = migrated_entry

        async def _restore() -> None:
            current = await self._preferences.global_get(PLUGIN_INSTALL_SOURCES_KEY, {})
            if not isinstance(current, dict):
                return
            current_entry = current.get(new_root)
            restored = dict(current)
            changed = False
            if isinstance(current_entry, dict):
                restored_entry = dict(current_entry)
                if old_root != new_root:
                    restored_entry["root_dir_name"] = old_root
                if old_name != new_name:
                    if restored_entry.get("name") == new_name:
                        restored_entry["name"] = old_name
                    if restored_entry.get("marketplace_name") == new_name.replace(
                        "_", "-"
                    ):
                        restored_entry["marketplace_name"] = old_name.replace("_", "-")
                restored.pop(new_root)
                restored[old_root] = restored_entry
                changed = True
            if had_destination:
                restored[new_root] = copy.deepcopy(raw_destination)
                changed = True
            if not changed:
                return
            await self._preferences.global_put(PLUGIN_INSTALL_SOURCES_KEY, restored)

        undo_actions.append(_restore)
        await self._preferences.global_put(PLUGIN_INSTALL_SOURCES_KEY, migrated)

    async def _migrate_parallel_tool_preference(
        self,
        old_prefix: str,
        new_prefix: str,
        undo_actions: list[Callable[[], Awaitable[None]]],
    ) -> None:
        """Rewrite persisted plugin tool ids after a module prefix change."""
        preference_key = "tool_parallel_execution"
        original = await self._preferences.global_get(preference_key, {})
        if not isinstance(original, dict):
            return
        allowed_raw = original.get("allowed_tool_ids")
        if not isinstance(allowed_raw, list):
            return
        old_tool_prefix = f"plugin:{old_prefix}"
        new_tool_prefix = f"plugin:{new_prefix}"
        migrated_allowed: list[Any] = []
        changed = False
        for tool_id in allowed_raw:
            rewritten = tool_id
            if isinstance(tool_id, str) and (
                tool_id.startswith(f"{old_tool_prefix}.")
                or tool_id.startswith(f"{old_tool_prefix}:")
            ):
                rewritten = f"{new_tool_prefix}{tool_id[len(old_tool_prefix) :]}"
                changed = True
            if rewritten not in migrated_allowed:
                migrated_allowed.append(rewritten)
        if not changed:
            return
        migrated = dict(original)
        migrated["allowed_tool_ids"] = migrated_allowed

        async def _restore() -> None:
            current = await self._preferences.global_get(preference_key, {})
            if not isinstance(current, dict):
                return
            current_allowed = current.get("allowed_tool_ids")
            if not isinstance(current_allowed, list):
                return
            restored_allowed: list[Any] = []
            for tool_id in current_allowed:
                restored_id = tool_id
                if isinstance(tool_id, str) and (
                    tool_id.startswith(f"{new_tool_prefix}.")
                    or tool_id.startswith(f"{new_tool_prefix}:")
                ):
                    restored_id = f"{old_tool_prefix}{tool_id[len(new_tool_prefix) :]}"
                if restored_id not in restored_allowed:
                    restored_allowed.append(restored_id)
            restored = dict(current)
            restored["allowed_tool_ids"] = restored_allowed
            await self._preferences.global_put(preference_key, restored)

        undo_actions.append(_restore)
        await self._preferences.global_put(preference_key, migrated)

    async def _migrate_plugin_scoped_preferences(
        self,
        old_plugin_id: str,
        new_plugin_id: str,
        undo_actions: list[Callable[[], Awaitable[None]]],
    ) -> None:
        """Move plugin-scoped key-value state to the renamed plugin identity."""
        if not old_plugin_id or not new_plugin_id or old_plugin_id == new_plugin_id:
            return
        raw_range_get = getattr(self._preferences, "range_get_async", None)
        raw_put_async = getattr(self._preferences, "put_async", None)
        raw_clear_async = getattr(self._preferences, "clear_async", None)
        if not (
            callable(raw_range_get)
            and callable(raw_put_async)
            and callable(raw_clear_async)
        ):
            return
        range_get = cast(Any, raw_range_get)
        put_async = cast(Any, raw_put_async)
        clear_async = cast(Any, raw_clear_async)
        old_rows = await range_get("plugin", old_plugin_id)
        if not isinstance(old_rows, list):
            return

        def _snapshot(rows: list[Any]) -> dict[str, Any]:
            values: dict[str, Any] = {}
            for row in rows:
                key = getattr(row, "key", None)
                stored = getattr(row, "value", None)
                if not isinstance(key, str) or not isinstance(stored, dict):
                    continue
                if "val" not in stored:
                    continue
                values[key] = copy.deepcopy(stored["val"])
            return values

        old_snapshot = _snapshot(old_rows)
        if not old_snapshot:
            return
        new_snapshot = _snapshot(await range_get("plugin", new_plugin_id))

        async def _restore() -> None:
            await clear_async("plugin", new_plugin_id)
            for key, value in new_snapshot.items():
                await put_async("plugin", new_plugin_id, key, value)
            await clear_async("plugin", old_plugin_id)
            for key, value in old_snapshot.items():
                await put_async("plugin", old_plugin_id, key, value)

        undo_actions.append(_restore)
        for key, value in old_snapshot.items():
            await put_async("plugin", new_plugin_id, key, value)
        await clear_async("plugin", old_plugin_id)

    async def _migrate_plugin_authorization_actions(
        self,
        old_plugin_id: str,
        new_plugin_id: str,
        undo_actions: list[Callable[[], Awaitable[None]]],
    ) -> None:
        """Rewrite persisted authorization action references for the new identity."""
        database = getattr(self._loader._execution_context, "database", None)
        raw_write_transaction = getattr(database, "write_transaction", None)
        if not callable(raw_write_transaction):
            return
        write_transaction = cast(Any, raw_write_transaction)
        from sqlmodel import col, select

        from astrbot.core.db.po import AuthCapability, AuthPolicyOverride

        old_prefix = f"plugin:{old_plugin_id}:"
        new_prefix = f"plugin:{new_plugin_id}:"
        overrides: list[tuple[int | None, str]] = []
        capabilities: list[tuple[int | None, str]] = []
        merged_capabilities: list[dict[str, Any]] = []

        def _capability_snapshot(row) -> dict[str, Any]:
            return {
                "capability_id": row.capability_id,
                "subject_id": row.subject_id,
                "action": row.action,
                "resource_type": row.resource_type,
                "resource_id": row.resource_id,
                "config_id": row.config_id,
                "expires_at": row.expires_at,
                "created_by": row.created_by,
                "revoked_at": row.revoked_at,
                "created_at": row.created_at,
            }

        async with write_transaction() as session:
            override_rows = (
                (
                    await session.execute(
                        select(AuthPolicyOverride).where(
                            col(AuthPolicyOverride.action).startswith(old_prefix)
                        )
                    )
                )
                .scalars()
                .all()
            )
            for row in override_rows:
                action = row.action
                if not action.startswith(old_prefix):
                    continue
                overrides.append((row.id, action))
                row.action = f"{new_prefix}{action[len(old_prefix) :]}"
            capability_rows = (
                (
                    await session.execute(
                        select(AuthCapability).where(
                            col(AuthCapability.action).startswith(old_prefix)
                        )
                    )
                )
                .scalars()
                .all()
            )
            for row in capability_rows:
                action = row.action
                if not action.startswith(old_prefix):
                    continue
                new_action = f"{new_prefix}{action[len(old_prefix) :]}"
                existing = (
                    (
                        await session.execute(
                            select(AuthCapability).where(
                                col(AuthCapability.subject_id) == row.subject_id,
                                col(AuthCapability.action) == new_action,
                                col(AuthCapability.resource_type) == row.resource_type,
                                col(AuthCapability.resource_id) == row.resource_id,
                                col(AuthCapability.config_id) == row.config_id,
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                if existing is None:
                    capabilities.append((row.id, action))
                    row.action = new_action
                    continue
                merged_capabilities.append(
                    {
                        "destination_id": existing.id,
                        "destination": _capability_snapshot(existing),
                        "source": _capability_snapshot(row),
                    }
                )
                if existing.revoked_at is not None and row.revoked_at is None:
                    existing.revoked_at = None
                if existing.expires_at is not None and (
                    row.expires_at is None or row.expires_at > existing.expires_at
                ):
                    existing.expires_at = row.expires_at
                if existing.created_by is None:
                    existing.created_by = row.created_by
                await session.delete(row)
        if not overrides and not capabilities and not merged_capabilities:
            return

        async def _restore() -> None:
            try:
                async with write_transaction() as session:
                    for row_id, action in overrides:
                        if row_id is None:
                            continue
                        row = await session.get(AuthPolicyOverride, row_id)
                        if row is not None:
                            row.action = action
                    for row_id, action in capabilities:
                        if row_id is None:
                            continue
                        row = await session.get(AuthCapability, row_id)
                        if row is not None:
                            row.action = action
                    for merged in merged_capabilities:
                        destination = await session.get(
                            AuthCapability, merged["destination_id"]
                        )
                        if destination is not None:
                            snapshot = merged["destination"]
                            destination.subject_id = snapshot["subject_id"]
                            destination.action = snapshot["action"]
                            destination.resource_type = snapshot["resource_type"]
                            destination.resource_id = snapshot["resource_id"]
                            destination.config_id = snapshot["config_id"]
                            destination.expires_at = snapshot["expires_at"]
                            destination.created_by = snapshot["created_by"]
                            destination.revoked_at = snapshot["revoked_at"]
                        source = merged["source"]
                        existing_source = (
                            (
                                await session.execute(
                                    select(AuthCapability).where(
                                        col(AuthCapability.capability_id)
                                        == source["capability_id"]
                                    )
                                )
                            )
                            .scalars()
                            .first()
                        )
                        if existing_source is None:
                            session.add(AuthCapability(**source))
            except Exception:
                logger.warning("还原插件授权动作失败", exc_info=True)

        undo_actions.append(_restore)

    def _migrate_plugin_log_level(
        self,
        old_name: str,
        new_name: str,
    ) -> Callable[[], Awaitable[None]] | None:
        """Move a persisted plugin log-level override to the renamed plugin."""
        from astrbot.core.log import LogManager

        previous_old = LogManager.get_plugin_log_level(old_name)
        if previous_old is None:
            return None
        previous_new = LogManager.get_plugin_log_level(new_name)
        try:
            LogManager.set_plugin_log_level(new_name, previous_old)
            LogManager.set_plugin_log_level(old_name, None)
        except Exception:
            logger.warning("迁移插件日志级别失败", exc_info=True)
            try:
                LogManager.set_plugin_log_level(new_name, previous_new)
            except Exception:
                logger.warning("还原插件日志级别失败", exc_info=True)
            return None

        async def _restore() -> None:
            try:
                LogManager.set_plugin_log_level(new_name, previous_new)
                LogManager.set_plugin_log_level(old_name, previous_old)
            except Exception:
                logger.warning("还原插件日志级别失败", exc_info=True)

        return _restore

    @staticmethod
    def _rename_state_entry(old_path: Path, new_path: Path) -> bool:
        """Rename a persisted state entry, including case-only renames.

        On case-insensitive filesystems ``new_path.exists()`` is already true
        when only the old-cased entry exists, so a two-step rename is needed
        to change the stored casing. A distinct existing destination is a
        collision that aborts the rename instead of leaving the active state
        attached to the old name. Returns whether a rename happened.
        """
        if new_path.exists():
            try:
                same_entry = os.path.samefile(old_path, new_path)
            except OSError as exc:
                raise FileExistsError(
                    f"插件状态目标已存在，无法迁移: {new_path}"
                ) from exc
            if not same_entry:
                raise FileExistsError(f"插件状态目标已存在，无法迁移: {new_path}")
            temp_path = old_path.with_name(f"{old_path.name}.case-rename")
            old_path.rename(temp_path)
            try:
                temp_path.rename(new_path)
            except OSError:
                # Leave neither half-renamed entry behind when the second step
                # fails; the caller aborts the replacement on this error.
                try:
                    temp_path.rename(old_path)
                except OSError:
                    logger.warning(
                        "还原插件状态临时目录失败: %s",
                        temp_path,
                        exc_info=True,
                    )
                raise
            return True
        old_path.rename(new_path)
        return True

    @staticmethod
    def _restore_state_entry(old_path: Path, new_path: Path) -> bool:
        """Rename a persisted state entry back after a failed rename."""
        if not new_path.exists():
            return False
        if old_path.exists():
            try:
                if not os.path.samefile(old_path, new_path):
                    return False
            except OSError:
                return False
            temp_path = new_path.with_name(f"{new_path.name}.case-rename")
            new_path.rename(temp_path)
            try:
                temp_path.rename(old_path)
            except OSError:
                try:
                    temp_path.rename(new_path)
                except OSError:
                    logger.warning(
                        "还原插件状态临时目录失败: %s",
                        temp_path,
                        exc_info=True,
                    )
                raise
            return True
        new_path.rename(old_path)
        return True

    @staticmethod
    def _state_path_component(name: str) -> str:
        """Reject state directory or config names with path components."""
        if (
            not name
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or ":" in name
            or Path(name).name != name
        ):
            raise ValueError(f"插件状态目录名称不合法: {name!r}")
        return name

    @staticmethod
    def _restore_state_snapshot(old_path: Path, new_path: Path, snapshot: Path) -> None:
        """Restore an original state entry after a failed rename.

        The replacement may have rewritten the migrated config or data under
        the new name before it failed, so the snapshot replaces whatever is
        there now instead of renaming the mutated entry back.
        """
        for path in (new_path, old_path):
            if path.exists() or path.is_symlink():
                remove_dir(str(path))
        if snapshot.is_dir():
            shutil.copytree(snapshot, old_path, symlinks=True)
        else:
            shutil.copy2(snapshot, old_path)

    def _rename_plugin_file_state(
        self,
        old_root: str,
        new_root: str,
        old_name: str,
        new_name: str,
        undo_actions: list[Callable[[], Awaitable[None]]],
        cleanup_actions: list[Callable[[], Awaitable[None]]],
    ) -> None:
        snapshot_root: Path | None = None
        snapshots: list[Path] = []

        def _snapshot(source: Path) -> Path:
            nonlocal snapshot_root
            if snapshot_root is None:
                base = Path(get_astrbot_system_tmp_path())
                base.mkdir(parents=True, exist_ok=True)
                snapshot_root = Path(
                    tempfile.mkdtemp(prefix=".plugin-rename-state-", dir=base)
                )

                async def _cleanup(root: Path = snapshot_root) -> None:
                    remove_dir(str(root))

                cleanup_actions.append(_cleanup)
            target = snapshot_root / f"{len(snapshots)}"
            if source.is_dir():
                shutil.copytree(source, target, symlinks=True)
            else:
                shutil.copy2(source, target)
            snapshots.append(target)
            return target

        def _register_restore(old_path: Path, new_path: Path, snapshot: Path) -> None:
            async def _restore(
                old_path: Path = old_path,
                new_path: Path = new_path,
                snapshot: Path = snapshot,
            ) -> None:
                self._restore_state_snapshot(old_path, new_path, snapshot)

            undo_actions.append(_restore)

        if old_root and new_root and old_root != new_root:
            old_root = self._state_path_component(old_root)
            new_root = self._state_path_component(new_root)
            config_root = Path(self._loader._plugin_config_path)
            old_config = config_root / f"{old_root}_config.json"
            new_config = config_root / f"{new_root}_config.json"
            if old_config.is_file():
                try:
                    snapshot = _snapshot(old_config)
                    if self._rename_state_entry(old_config, new_config):
                        _register_restore(old_config, new_config, snapshot)
                except OSError:
                    logger.warning(
                        "迁移插件配置文件失败: %s",
                        old_config,
                        exc_info=True,
                    )
                    raise
        if old_name and new_name and old_name != new_name:
            old_name = self._state_path_component(old_name)
            new_name = self._state_path_component(new_name)
            data_base = Path(self._plugin_store_path).parent
            for data_dir_name in ("plugin_data", "plugins_data"):
                old_data = data_base / data_dir_name / old_name
                new_data = data_base / data_dir_name / new_name
                if old_data.is_dir():
                    try:
                        snapshot = _snapshot(old_data)
                        if self._rename_state_entry(old_data, new_data):
                            _register_restore(old_data, new_data, snapshot)
                    except OSError:
                        logger.warning(
                            "迁移插件数据目录失败: %s",
                            old_data,
                            exc_info=True,
                        )
                        raise

    async def _migrate_renamed_command_state(
        self,
        database: Any,
        *,
        old_module_prefix: str,
        new_module_prefix: str,
        old_name: str,
        new_name: str,
        conflict_old_name: str = "",
        undo_actions: list[Callable[[], Awaitable[None]]],
    ) -> None:
        def _renamed_handler_full_name(handler_full_name: str) -> str | None:
            if not handler_full_name.startswith(old_module_prefix):
                return None
            suffix = handler_full_name[len(old_module_prefix) :]
            if not suffix.startswith((".", "_")):
                return None
            return f"{new_module_prefix}{suffix}"

        def _renamed_module_path(module_path: str) -> str | None:
            if not PluginCatalog.is_plugin_module_path(module_path, old_module_prefix):
                return None
            return f"{new_module_prefix}{module_path[len(old_module_prefix) :]}"

        get_configs = getattr(database, "get_command_configs", None)
        if callable(get_configs):
            try:
                configs = get_configs()
                if inspect.isawaitable(configs):
                    configs = await configs
            except Exception:
                logger.warning("读取插件命令配置失败，跳过改名迁移", exc_info=True)
                configs = []
            if isinstance(configs, list):
                snapshots_by_handler = {
                    getattr(config, "handler_full_name", ""): config
                    for config in configs
                }
                for config in configs:
                    handler_full_name = getattr(config, "handler_full_name", "")
                    module_path = getattr(config, "module_path", "")
                    renamed_module_path = _renamed_module_path(module_path)
                    new_handler_full_name = _renamed_handler_full_name(
                        handler_full_name
                    )
                    if renamed_module_path is None or new_handler_full_name is None:
                        continue
                    snapshot = _command_config_snapshot(config)
                    destination = (
                        snapshots_by_handler.get(new_handler_full_name)
                        if new_handler_full_name != handler_full_name
                        else None
                    )
                    destination_snapshot = (
                        _command_config_snapshot(destination)
                        if destination is not None
                        else None
                    )
                    deleted_destination = False
                    try:
                        if (
                            destination_snapshot is not None
                            and new_handler_full_name != handler_full_name
                        ):
                            # upsert_command_config preserves existing values
                            # when an argument is None, so remove the
                            # destination row before migrating the old one to
                            # keep its null overrides instead of stale fields.
                            await database.delete_command_config(new_handler_full_name)
                            deleted_destination = True
                        await database.upsert_command_config(
                            handler_full_name=new_handler_full_name,
                            previous_handler_full_name=handler_full_name,
                            plugin_name=new_name,
                            module_path=renamed_module_path,
                            original_command=config.original_command,
                            command_id=_renamed_command_id(
                                config.command_id,
                                old_name,
                                new_name,
                            ),
                            resolved_command=config.resolved_command,
                            enabled=config.enabled,
                            conflict_key=config.conflict_key,
                            resolution_strategy=config.resolution_strategy,
                            note=config.note,
                            extra_data=config.extra_data,
                            auto_managed=config.auto_managed,
                        )
                    except Exception:
                        if deleted_destination and destination_snapshot is not None:
                            try:
                                await database.upsert_command_config(
                                    **destination_snapshot
                                )
                            except Exception:
                                logger.warning(
                                    "还原被替换的命令配置 %s 失败",
                                    new_handler_full_name,
                                    exc_info=True,
                                )
                        logger.warning(
                            "迁移插件命令配置 %s 失败",
                            handler_full_name,
                            exc_info=True,
                        )
                        continue
                    undo_actions.append(
                        _command_config_undo(
                            database,
                            new_handler_full_name,
                            snapshot,
                            destination_snapshot,
                        )
                    )
                    if new_handler_full_name != handler_full_name:
                        try:
                            await database.delete_command_config(handler_full_name)
                        except Exception:
                            logger.warning(
                                "迁移插件命令配置 %s 删除旧记录失败",
                                handler_full_name,
                                exc_info=True,
                            )
                            continue

        await self._migrate_renamed_command_conflicts(
            database,
            old_module_prefix=old_module_prefix,
            new_module_prefix=new_module_prefix,
            old_name=old_name,
            new_name=new_name,
            conflict_old_name=conflict_old_name,
            undo_actions=undo_actions,
        )

    async def _migrate_renamed_command_conflicts(
        self,
        database: Any,
        *,
        old_module_prefix: str,
        new_module_prefix: str,
        old_name: str,
        new_name: str,
        conflict_old_name: str = "",
        undo_actions: list[Callable[[], Awaitable[None]]],
    ) -> None:
        def _renamed_handler_full_name(handler_full_name: str) -> str | None:
            if not handler_full_name.startswith(old_module_prefix):
                return None
            suffix = handler_full_name[len(old_module_prefix) :]
            if not suffix.startswith((".", "_")):
                return None
            return f"{new_module_prefix}{suffix}"

        list_conflicts = getattr(database, "list_command_conflicts", None)
        update_conflict = getattr(database, "update_command_conflict", None)
        delete_conflicts = getattr(database, "delete_command_conflicts", None)
        if callable(list_conflicts) and callable(update_conflict):
            try:
                conflicts = list_conflicts()
                if inspect.isawaitable(conflicts):
                    conflicts = await conflicts
            except Exception:
                logger.warning("读取插件指令冲突失败，跳过改名迁移", exc_info=True)
                conflicts = []
            if isinstance(conflicts, list):
                destination_snapshots_by_id = {}

                async def _restore_destination_conflicts() -> None:
                    for destination_snapshot in destination_snapshots_by_id.values():
                        try:
                            await _command_conflict_restore_undo(
                                database,
                                destination_snapshot,
                            )()
                        except Exception:
                            logger.warning(
                                "还原被替换的指令冲突 %s 失败",
                                destination_snapshot.get("command_id", ""),
                                exc_info=True,
                            )

                old_root = old_module_prefix.rsplit(".", 1)[-1]
                legacy_plugin_names = {
                    name.casefold()
                    for name in (conflict_old_name, old_name, old_root)
                    if name
                }
                conflict_snapshots = [
                    (conflict, _command_conflict_snapshot(conflict))
                    for conflict in conflicts
                ]
                for conflict, snapshot in conflict_snapshots:
                    handler_full_name = snapshot["handler_full_name"]
                    new_handler_full_name = _renamed_handler_full_name(
                        handler_full_name
                    )
                    conflict_id = snapshot["id"]
                    conflict_plugin = snapshot["plugin_name"]
                    if (
                        conflict_plugin
                        and conflict_plugin.casefold() not in legacy_plugin_names
                    ):
                        continue
                    if new_handler_full_name is None or conflict_id is None:
                        continue
                    new_command_id = _renamed_command_id(
                        snapshot["command_id"],
                        old_name,
                        new_name,
                    )
                    destination_snapshots = (
                        [
                            other_snapshot
                            for other, other_snapshot in conflict_snapshots
                            if other is not conflict
                            and other_snapshot["id"] is not None
                            and other_snapshot["config_id"] == snapshot["config_id"]
                            and other_snapshot["conflict_key"]
                            == snapshot["conflict_key"]
                            and other_snapshot["command_id"] == new_command_id
                        ]
                        if new_command_id != snapshot["command_id"]
                        else []
                    )
                    if destination_snapshots and not callable(delete_conflicts):
                        logger.warning(
                            "无法清理重名的指令冲突 %s，跳过改名迁移",
                            new_command_id,
                        )
                        continue
                    destination_snapshots_by_id = {
                        item["id"]: item for item in destination_snapshots
                    }
                    deleted_destination = False
                    if destination_snapshots and callable(delete_conflicts):
                        try:
                            deleted = delete_conflicts(
                                [
                                    item["id"]
                                    for item in destination_snapshots
                                    if item["id"] is not None
                                ]
                            )
                            if inspect.isawaitable(deleted):
                                await deleted
                            deleted_destination = True
                        except Exception:
                            logger.warning(
                                "清理重名的指令冲突 %s 失败",
                                new_command_id,
                                exc_info=True,
                            )
                            continue
                    try:
                        updated = update_conflict(
                            conflict_id,
                            handler_full_name=new_handler_full_name,
                            plugin_name=new_name,
                            command_id=new_command_id,
                        )
                        if inspect.isawaitable(updated):
                            updated = await updated
                        if updated is None:
                            if deleted_destination:
                                await _restore_destination_conflicts()
                            continue
                    except Exception:
                        if deleted_destination:
                            await _restore_destination_conflicts()
                        logger.warning(
                            "迁移插件指令冲突 %s 失败",
                            handler_full_name,
                            exc_info=True,
                        )
                        continue
                    for destination_snapshot in destination_snapshots:
                        undo_actions.append(
                            _command_conflict_restore_undo(
                                database,
                                destination_snapshot,
                            )
                        )
                    undo_actions.append(_command_conflict_undo(database, snapshot))

    async def uninstall_plugin(
        self,
        plugin_name: str,
        *,
        delete_config: bool = False,
        delete_data: bool = False,
    ) -> None:
        """Deactivate and remove one user plugin and optional artifacts."""
        async with self._lock:
            plugin = self._catalog.plugins.get_by_name(plugin_name)
            if plugin is None:
                raise Exception("插件不存在。")
            if plugin.reserved:
                raise Exception("该插件是 AstrBot 保留插件，无法卸载。")
            if plugin.module_path is None or plugin.root_dir_name is None:
                raise Exception(f"插件 {plugin_name} 数据不完整，无法卸载。")
            try:
                await self._extensions.deactivate(
                    plugin,
                    reason="uninstall",
                    release=True,
                )
                await self.terminate_plugin(plugin)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(traceback.format_exc())
                logger.warning(
                    "插件 %s 未被正常终止 %s, 可能会导致资源泄露等问题。",
                    plugin_name,
                    exc,
                )
            self._loader.unpublish_plugin(plugin.module_path)
            try:
                remove_dir(os.path.join(self._plugin_store_path, plugin.root_dir_name))
            except Exception as exc:
                raise Exception(
                    "移除插件成功，但是删除插件文件夹失败: "
                    f"{exc!s}。您可以手动删除该文件夹，位于 addons/plugins/ 下。",
                ) from exc
            await self._packages.cleanup_optional_artifacts(
                root_dir_name=plugin.root_dir_name,
                plugin_label=plugin_name,
                plugin_id=plugin.plugin_id,
                delete_config=delete_config,
                delete_data=delete_data,
            )
            await self._refresh_command_surfaces()

    async def uninstall_failed_plugin(
        self,
        dir_name: str,
        *,
        delete_config: bool = False,
        delete_data: bool = False,
    ) -> None:
        """Remove an unpublishable user plugin recorded by the loader."""
        async with self._lock:
            failed_info = self._loader.failed_plugin(dir_name)
            if failed_info is None:
                raise Exception(format_plugin_error("not_found_in_failed_list"))
            if failed_info.get("reserved"):
                raise Exception(format_plugin_error("reserved_plugin_cannot_uninstall"))
            # Only remove a direct child. Do not resolve a final symlink to its target.
            plugin_root = Path(self._plugin_store_path).absolute()
            plugin_path = os.path.abspath(plugin_root / dir_name)
            if (
                not plugin_path.startswith(f"{plugin_root}{os.sep}")
                or Path(plugin_path).name != dir_name
            ):
                raise ValueError("Invalid plugin directory name")
            self._loader.cleanup_failed_package(dir_name)
            try:
                Path(plugin_path).lstat()
                remove_dir(plugin_path)
            except FileNotFoundError:
                logger.debug(
                    "The plugin directory does not exist, indicating a partial "
                    "uninstall. Continuing to clean the failed-plugin record and "
                    "optional artifacts: %s",
                    plugin_path.replace("\r", "").replace("\n", ""),
                )
            except Exception as exc:
                raise Exception(
                    format_plugin_error(
                        "failed_plugin_dir_remove_error",
                        error=f"{exc!s}",
                    ),
                ) from exc
            plugin_label = (
                failed_info.get("display_name") or failed_info.get("name") or dir_name
            )
            await self._packages.cleanup_optional_artifacts(
                root_dir_name=dir_name,
                plugin_label=plugin_label,
                plugin_id=failed_info.get("plugin_id"),
                delete_config=delete_config,
                delete_data=delete_data,
            )
            self._loader.remove_failed_plugin(dir_name)

    async def turn_off_plugin(self, plugin_name: str) -> None:
        """Disable a live plugin and persist its activation/tool state."""
        async with self._lock:
            plugin = self._catalog.plugins.get_by_name(plugin_name)
            if plugin is None:
                raise Exception("插件不存在。")
            await self._extensions.deactivate(plugin, reason="disable")
            await self.terminate_plugin(plugin)
            inactivated_plugins: list = await self._preferences.global_get(
                "inactivated_plugins",
                [],
            )
            if plugin.module_path not in inactivated_plugins:
                inactivated_plugins.append(plugin.module_path)
            inactivated_llm_tools: list = list(
                set(await self._preferences.global_get("inactivated_llm_tools", [])),
            )
            module_prefix = self._catalog.module_prefix(plugin)
            for func_tool in self._catalog.runtime_catalogs.tools.func_list:
                for tool in self._catalog.iter_tool_tree(func_tool):
                    if not self._catalog.tool_is_owned_by_module_prefix(
                        tool,
                        module_prefix,
                    ):
                        continue
                    tool.active = False
                    if tool.name not in inactivated_llm_tools:
                        inactivated_llm_tools.append(tool.name)
            await self._preferences.global_put(
                "inactivated_plugins", inactivated_plugins
            )
            await self._preferences.global_put(
                "inactivated_llm_tools",
                inactivated_llm_tools,
            )
            plugin.activated = False
            await self._refresh_command_surfaces()

    async def turn_on_plugin(self, plugin_name: str) -> None:
        """Enable a disabled plugin and re-create its runtime generation."""
        async with self._lock:
            plugin = self._catalog.plugins.get_by_name(plugin_name)
            if plugin is None or not plugin.module_path:
                raise Exception(f"插件 {plugin_name} 不存在。")
            if plugin.activated:
                return
            original_inactivated_plugins = await self._preferences.global_get(
                "inactivated_plugins",
                [],
            )
            original_inactivated_llm_tools = await self._preferences.global_get(
                "inactivated_llm_tools",
                [],
            )
            inactivated_plugins = list(original_inactivated_plugins)
            inactivated_llm_tools = list(original_inactivated_llm_tools)
            if plugin.module_path in inactivated_plugins:
                inactivated_plugins.remove(plugin.module_path)
            await self._preferences.global_put(
                "inactivated_plugins", inactivated_plugins
            )
            module_prefix = self._catalog.module_prefix(plugin)
            changed_tools: list[tuple[Any, bool]] = []
            for func_tool in self._catalog.runtime_catalogs.tools.func_list:
                for tool in self._catalog.iter_tool_tree(func_tool):
                    if not self._catalog.tool_is_owned_by_module_prefix(
                        tool,
                        module_prefix,
                    ):
                        continue
                    if tool.name in inactivated_llm_tools:
                        inactivated_llm_tools.remove(tool.name)
                        changed_tools.append((tool, tool.active))
                        tool.active = True
            await self._preferences.global_put(
                "inactivated_llm_tools",
                inactivated_llm_tools,
            )
            success, error = await self._reload_unlocked(plugin_name)
            current_plugin = self._catalog.plugins.get_by_name(plugin_name)
            if not success or current_plugin is None or not current_plugin.activated:
                for tool, previous_active in changed_tools:
                    tool.active = previous_active
                await self._preferences.global_put(
                    "inactivated_plugins", list(original_inactivated_plugins)
                )
                await self._preferences.global_put(
                    "inactivated_llm_tools", list(original_inactivated_llm_tools)
                )
                raise Exception(error or f"插件 {plugin_name} 启用失败。")
            current_prefix = self._catalog.module_prefix(current_plugin)
            for func_tool in self._catalog.runtime_catalogs.tools.func_list:
                for tool in self._catalog.iter_tool_tree(func_tool):
                    if not self._catalog.tool_is_owned_by_module_prefix(
                        tool,
                        current_prefix,
                    ):
                        continue
                    if tool.name in inactivated_llm_tools:
                        inactivated_llm_tools.remove(tool.name)
                        tool.active = True
            await self._preferences.global_put(
                "inactivated_llm_tools",
                inactivated_llm_tools,
            )
            current_plugin.activated = True

    async def terminate_plugin(self, metadata: StarMetadata) -> None:
        """Terminate one plugin instance and invoke unload hooks."""
        logger.info("正在终止插件 %s ...", metadata.name)
        if not metadata.activated:
            logger.debug("插件 %s 未被激活，不需要终止，跳过。", metadata.name)
            return
        if metadata.star_cls is None or metadata.star_cls_type is None:
            return
        if "__del__" in metadata.star_cls_type.__dict__:
            loop = asyncio.get_running_loop()
            future = loop.run_in_executor(None, metadata.star_cls.__del__)

            def log_del_exception(fut: asyncio.Future[Any]) -> None:
                if fut.cancelled():
                    return
                if (exc := fut.exception()) is not None:
                    logger.error(
                        "插件 %s 在 __del__ 中抛出了异常：%r", metadata.name, exc
                    )

            future.add_done_callback(log_del_exception)
        elif "terminate" in metadata.star_cls_type.__dict__:
            with plugin_scope(metadata.plugin_id):
                await metadata.star_cls.terminate()

        for (
            handler
        ) in self._catalog.runtime_catalogs.handlers.get_handlers_by_event_type(
            EventType.OnPluginUnloadedEvent,
        ):
            try:
                source_plugin = self._catalog.plugins.get_by_module(
                    handler.handler_module_path,
                )
                logger.info(
                    "hook(on_plugin_unloaded) -> %s - %s",
                    source_plugin.name if source_plugin else "unknown",
                    handler.handler_name,
                )
                with plugin_scope(source_plugin.plugin_id if source_plugin else None):
                    await handler.handler(metadata)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error(traceback.format_exc())

        # Mark this generation as terminated so a repeated teardown (for
        # example an update's pre-promotion terminate followed by the reload
        # teardown) cannot run terminate/__del__ and unload hooks twice.
        metadata.star_cls = None
        metadata.activated = False

    async def _watch_plugin_changes(self) -> None:
        """Watch plugin packages and reload each activated changed package once."""
        assert awatch is not None and PythonFilter is not None
        try:
            async for changes in awatch(
                self._plugin_store_path,
                self._reserved_plugin_path,
                watch_filter=PythonFilter(),
                recursive=True,
            ):
                await self._handle_file_changes(changes)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("插件热重载监视任务异常")

    async def _handle_file_changes(self, changes: Any) -> None:
        logger.info("检测到文件变化: %s", changes)
        plugin_paths: list[tuple[str, str]] = []
        for plugin in self._catalog.plugins.all():
            if (
                not plugin.activated
                or plugin.root_dir_name is None
                or plugin.name is None
            ):
                continue
            root = (
                self._reserved_plugin_path
                if plugin.reserved
                else self._plugin_store_path
            )
            plugin_paths.append((os.path.join(root, plugin.root_dir_name), plugin.name))
        reloaded: set[str] = set()
        for _change, file_path in changes:
            for plugin_dir_path, plugin_name in plugin_paths:
                if (
                    os.path.commonpath([plugin_dir_path])
                    == os.path.commonpath([plugin_dir_path, file_path])
                    and plugin_name not in reloaded
                ):
                    logger.info("检测到插件 %s 文件变化，正在重载...", plugin_name)
                    await self.reload(plugin_name)
                    reloaded.add(plugin_name)
                    break
