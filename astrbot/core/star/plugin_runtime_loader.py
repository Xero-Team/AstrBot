"""Plugin discovery, import, declaration collection, and initialization."""

from __future__ import annotations

import functools
import importlib
import importlib.util
import json
import keyword
import logging
import os
import re
import stat
import sys
import traceback
from collections.abc import Callable
from copy import copy
from pathlib import Path
from types import ModuleType
from typing import Any, TypedDict

import yaml

from astrbot import logger
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.execution_context import CoreExecutionContext
from astrbot.core.message.interactive_ui import load_view_specs
from astrbot.core.utils.error_redaction import redact_sensitive_text, safe_error
from astrbot.core.utils.plugin_scope import plugin_scope
from astrbot.core.utils.requirements_utils import plan_missing_requirements_install
from astrbot.core.utils.shared_preferences import SharedPreferences

from .command_ids import take_alter_cmd_entry
from .command_management import (
    apply_path_winners,
    command_id_for_handler,
    persist_scoped_command_conflicts,
    sync_command_configs,
)
from .dashboard_extension import validate_dashboard_manifest
from .filter.permission import ActionPermissionFilter
from .plugin_catalog import PluginCatalog
from .plugin_context import PluginContext
from .plugin_extension_coordinator import PluginExtensionCoordinator
from .plugin_package_installer import PluginPackageInstaller
from .plugin_runtime_common import (
    ImportDependencyRecoveryMode,
    ImportDependencyRecoveryState,
    PluginVersionUnsupportedError,
    validate_astrbot_version_specifier,
)
from .register.star_handler import collect_plugin_module_declarations
from .star import (
    PluginContributor,
    PluginFunding,
    StarMetadata,
    collect_star_declaration,
)
from .star_handler import EventType

import_module = __import__


def clear_plugin_bytecode(plugin_root: Path) -> None:
    """Remove cached bytecode for python sources owned by one plugin root."""
    root = Path(os.path.abspath(plugin_root))
    try:
        if root.is_symlink() or root.is_junction():
            # A linked plugin entry would make its target the containment
            # boundary, letting cleanup walk bytecode outside the plugin store.
            logger.warning("跳过符号链接插件目录的字节码清理: %s", root)
            return
        if not root.is_dir():
            return
        resolved_root = root.resolve()
    except OSError:
        return
    prefix = sys.pycache_prefix
    try:
        resolved_prefix = Path(prefix).resolve() if prefix else None
    except OSError, RuntimeError:
        resolved_prefix = None
    # Follow directory symlinks that stay inside the plugin root so modules
    # imported through an internal alias also lose stale bytecode. The
    # ancestry inode set stops symlink loops without hiding a second lexical
    # path to the same directory, while the resolved-target check keeps a
    # link to the store parent or filesystem root from traversing outside.
    pending: list[tuple[Path, frozenset[tuple[int, int]]]] = [(root, frozenset())]
    while pending:
        directory, ancestors = pending.pop()
        try:
            stat = directory.stat()
        except OSError:
            continue
        identity = (stat.st_dev, stat.st_ino)
        if identity in ancestors:
            continue
        child_ancestors = ancestors | {identity}
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.suffix == ".py":
                if not entry.is_relative_to(root):
                    continue
                cached = Path(importlib.util.cache_from_source(str(entry)))
                # A plugin-controlled ``__pycache__`` symlink must not make
                # cleanup unlink bytecode in an unrelated directory.
                try:
                    cache_parent = cached.parent.resolve()
                except OSError, RuntimeError:
                    continue
                if not cache_parent.is_relative_to(resolved_root) and not (
                    resolved_prefix is not None
                    and cache_parent.is_relative_to(resolved_prefix)
                ):
                    continue
                try:
                    cached.unlink(missing_ok=True)
                except OSError:
                    logger.debug(
                        "删除插件字节码缓存失败: %s",
                        cached,
                        exc_info=True,
                    )
                continue
            try:
                if not entry.is_dir():
                    continue
                if not entry.resolve().is_relative_to(resolved_root):
                    continue
            except OSError, RuntimeError:
                continue
            pending.append((entry, child_ancestors))


class PluginModuleEntry(TypedDict, total=False):
    """One discoverable plugin entry module."""

    pname: str
    module: str
    module_path: str
    reserved: bool
    error: Exception
    error_msg: str
    known_only: bool
    scan_error: str


class _PluginDiscoveryFailure(dict):
    """Mark scan failures without adding fields to the dashboard response."""


class PluginRuntimeLoader:
    """Load plugin packages into one isolated runtime catalog.

    It owns import-time state and failure records.  A caller must go through
    :class:`PluginLifecycle` for operations that change the live runtime after
    loading, such as command refreshes and hot reloads.
    """

    def __init__(
        self,
        *,
        execution_context: CoreExecutionContext,
        catalog: PluginCatalog,
        extensions: PluginExtensionCoordinator,
        plugin_context: PluginContext,
        preferences: SharedPreferences,
        packages: PluginPackageInstaller,
        plugin_store_path: str,
        plugin_config_path: str,
        reserved_plugin_path: str,
        module_importer: Callable[..., ModuleType] | None = None,
        after_module_materialized: Callable[[], None] | None = None,
    ) -> None:
        self._execution_context = execution_context
        self._catalog = catalog
        self._extensions = extensions
        self._plugin_context = plugin_context
        self._preferences = preferences
        self._packages = packages
        self._plugin_store_path = plugin_store_path
        self._plugin_config_path = plugin_config_path
        self._reserved_plugin_path = reserved_plugin_path
        # Reload staging supplies these two hooks to confine its temporary
        # module-cache substitution to synchronous import/materialization.
        # Ordinary loads continue to use the process import function directly.
        self._module_importer = module_importer
        self._after_module_materialized = after_module_materialized
        self._failed_plugins: dict[str, dict[str, Any]] = {}
        self._failed_plugin_info = ""

    @property
    def failure_info(self) -> str:
        """Return a rendered, read-only summary of failed plugin loads."""
        return self._failed_plugin_info

    @property
    def bundled_store_path(self) -> str:
        """Return the immutable bundled-plugin root used for discovery."""
        return self._reserved_plugin_path

    @staticmethod
    def _copy_failed_record(info: dict[str, Any]) -> dict[str, Any]:
        """Copy a failure record while retaining its internal marker type."""
        if isinstance(info, _PluginDiscoveryFailure):
            return _PluginDiscoveryFailure(info)
        return dict(info)

    def failed_plugins(self) -> dict[str, dict[str, Any]]:
        """Return an isolated snapshot of failed plugin diagnostics."""
        return {
            name: self._copy_failed_record(info)
            for name, info in self._failed_plugins.items()
        }

    def failed_plugin(self, dir_name: str) -> dict[str, Any] | None:
        """Return a snapshot for one failed plugin directory."""
        info = self._failed_plugins.get(dir_name)
        return self._copy_failed_record(info) if info is not None else None

    @staticmethod
    def get_modules(path: str) -> list[PluginModuleEntry]:
        """Collect packages and defer access errors until target filtering."""
        modules: list[PluginModuleEntry] = []
        for directory in Path(path).iterdir():
            name = directory.name
            # Staged installs and rollback backups are not discoverable plugins.
            if name.startswith(
                (".plugin-install-", ".plugin-upload-", ".plugin-backup-")
            ):
                continue
            try:
                if not stat.S_ISDIR(directory.stat().st_mode):
                    continue
            except FileNotFoundError:
                # The directory disappeared between enumeration and stat.
                continue
            except OSError as exc:
                # An unidentified file must never become an uninstallable plugin.
                logger.warning(
                    "Cannot inspect plugin directory candidate %s: %r", directory, exc
                )
                msg = f"Plugin discovery failed while checking directory {directory}: {type(exc).__name__}: {exc}"
                modules.append(
                    {"pname": name, "error": exc, "error_msg": msg, "known_only": True}
                )
                continue
            entry_path = directory / "main.py"
            try:
                entry_stat = entry_path.stat()
            except FileNotFoundError:
                logger.info("插件 %s 未找到 main.py，跳过。", name)
                continue
            except OSError as exc:
                msg = f"Plugin discovery failed while checking entry {entry_path}: {type(exc).__name__}: {exc}"
                modules.append({"pname": name, "error": exc, "error_msg": msg})
                continue
            if not stat.S_ISREG(entry_stat.st_mode):
                logger.info("插件 %s 未找到 main.py，跳过。", name)
                continue
            modules.append(
                {
                    "pname": name,
                    "module": "main",
                    "module_path": str(directory / "main"),
                },
            )
        return modules

    def discover_modules(self) -> list[PluginModuleEntry]:
        """Discover bundled and user plugin entry modules."""
        modules: list[PluginModuleEntry] = []
        for root, reserved in (
            (self._plugin_store_path, False),
            (self._reserved_plugin_path, True),
        ):
            try:
                found = self.get_modules(root)
            except FileNotFoundError:
                continue
            except OSError as exc:
                message = f"Cannot scan plugin root {root}: {type(exc).__name__}: {exc}"
                logger.error(message)
                modules.append({"reserved": reserved, "scan_error": message})
                continue
            for module in found:
                module["reserved"] = reserved
            modules.extend(found)
        return modules

    @staticmethod
    def load_i18n(plugin_path: str) -> dict[str, dict]:
        """Read the bounded, supported plugin translation files."""
        i18n_dir = Path(plugin_path, ".astrbot-plugin", "i18n")
        if not i18n_dir.is_dir():
            return {}

        translations: dict[str, dict] = {}
        try:
            for file_path in i18n_dir.iterdir():
                if file_path.suffix.lower() != ".json":
                    continue
                locale = file_path.stem
                if not locale or len(locale) > 32 or locale not in {"zh-CN", "en-US"}:
                    logger.warning("不支持的插件 i18n locale，已跳过: %s", file_path)
                    continue
                if not file_path.is_file():
                    continue
                if file_path.stat().st_size > 1024 * 1024:
                    logger.warning("插件 i18n 文件超过 1MB，已跳过: %s", file_path)
                    continue
                try:
                    with file_path.open(encoding="utf-8-sig") as handle:
                        locale_data = json.load(handle)
                    if isinstance(locale_data, dict):
                        translations[locale] = locale_data
                    else:
                        logger.warning(
                            "插件 i18n 文件内容不是 JSON object，已跳过: %s",
                            file_path,
                        )
                except Exception as exc:
                    logger.warning("加载插件 i18n 文件失败 %s: %s", file_path, exc)
        except OSError as exc:
            logger.warning("读取插件 i18n 目录失败 %s: %s", i18n_dir, exc)
        return translations

    @classmethod
    def load_metadata(cls, plugin_path: str) -> StarMetadata:
        """Validate and load ``metadata.yaml`` for one package directory."""
        if not os.path.exists(plugin_path):
            raise Exception("插件不存在。")
        metadata_path = os.path.join(plugin_path, "metadata.yaml")
        if not os.path.exists(metadata_path):
            raise Exception("未找到 metadata.yaml。")
        with open(metadata_path, encoding="utf-8") as handle:
            metadata = yaml.safe_load(handle)
        if not isinstance(metadata, dict):
            raise Exception("metadata.yaml 格式错误。")
        if not {"name", "desc", "version", "author"}.issubset(metadata):
            raise Exception(
                "插件元数据信息不完整。name, desc, version, author 是必须的字段。",
            )
        plugin_root = Path(plugin_path).resolve(strict=True)
        dashboard = validate_dashboard_manifest(metadata, plugin_root)
        views = load_view_specs(metadata, plugin_root)
        authorization_actions = cls._load_authorization_actions(metadata)
        contributors = cls._load_contributors(metadata)
        links = cls._load_links(metadata)
        return StarMetadata(
            name=metadata["name"],
            author=metadata["author"],
            desc=metadata["desc"],
            short_desc=(
                metadata["short_desc"]
                if isinstance(metadata.get("short_desc"), str)
                else None
            ),
            version=metadata["version"],
            repo=metadata.get("repo"),
            display_name=metadata.get("display_name"),
            support_platforms=(
                [
                    item
                    for item in metadata["support_platforms"]
                    if isinstance(item, str)
                ]
                if isinstance(metadata.get("support_platforms"), list)
                else []
            ),
            astrbot_version=(
                metadata["astrbot_version"]
                if isinstance(metadata.get("astrbot_version"), str)
                else None
            ),
            dashboard=dashboard,
            dashboard_root=plugin_root,
            views=views,
            i18n=cls.load_i18n(plugin_path),
            authorization_actions=authorization_actions,
            contributors=contributors,
            links=links,
        )

    @staticmethod
    def _load_contributors(metadata: dict) -> list[PluginContributor]:
        contributors: list[PluginContributor] = []
        raw_contributors = metadata.get("contributors")
        if not isinstance(raw_contributors, list):
            return contributors
        for item in raw_contributors:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            contributor: PluginContributor = {"name": name.strip()}
            raw_contact = item.get("contact")
            if isinstance(raw_contact, dict):
                contact = {
                    key: value.strip()
                    for key, value in raw_contact.items()
                    if key in ("email", "homepage")
                    and isinstance(value, str)
                    and value.strip()
                }
                if contact:
                    contributor["contact"] = contact
            contributors.append(contributor)
        return contributors

    @staticmethod
    def _load_links(metadata: dict) -> dict[str, str | PluginFunding]:
        raw_links = metadata.get("links")
        if not isinstance(raw_links, dict):
            return {}
        links: dict[str, str | PluginFunding] = {
            key: url.strip()
            for key, url in raw_links.items()
            if isinstance(key, str)
            and key != "funding"
            and isinstance(url, str)
            and url.strip()
        }
        raw_funding = raw_links.get("funding")
        if not isinstance(raw_funding, dict):
            return links
        platforms = (
            "github",
            "afdian",
            "open_collective",
            "buy_me_a_coffee",
            "patreon",
            "ko_fi",
        )
        funding: PluginFunding = {
            key: url.strip()
            for key, url in raw_funding.items()
            if key in platforms and isinstance(url, str) and url.strip()
        }
        raw_custom = raw_funding.get("custom")
        if isinstance(raw_custom, list):
            custom = [
                url.strip()
                for url in raw_custom
                if isinstance(url, str) and url.strip()
            ]
            if custom:
                funding["custom"] = custom
        if funding:
            links["funding"] = funding
        return links

    @staticmethod
    def _load_authorization_actions(metadata: dict) -> frozenset[str]:
        """Validate a plugin's small, namespaced action declaration."""

        raw_authorization = metadata.get("authorization", {})
        if raw_authorization is None:
            return frozenset()
        if not isinstance(raw_authorization, dict):
            raise ValueError("metadata.yaml authorization must be an object")
        raw_actions = raw_authorization.get("actions", [])
        if not isinstance(raw_actions, list):
            raise ValueError("metadata.yaml authorization.actions must be a list")
        name = metadata.get("name")
        author = metadata.get("author")
        if not isinstance(name, str) or not isinstance(author, str):
            raise ValueError("Plugin identity is required for authorization actions")
        plugin_id = (
            f"{author.lower().replace('/', '_')}/{name.lower().replace('/', '_')}"
        )
        actions: set[str] = set()
        for item in raw_actions:
            action = item.get("id") if isinstance(item, dict) else item
            if not isinstance(action, str) or not re.fullmatch(
                r"[a-z][a-z0-9_.-]{0,63}", action
            ):
                raise ValueError("Plugin authorization action id is invalid")
            actions.add(f"plugin:{plugin_id}:{action}")
        return frozenset(actions)

    @staticmethod
    def normalize_plugin_dir_name(plugin_name: str) -> str:
        """Normalize the directory name declared by metadata."""
        return plugin_name.strip()

    @staticmethod
    def validate_importable_name(plugin_name: str) -> None:
        """Reject metadata values that cannot safely become a module name."""
        if "/" in plugin_name or "\\" in plugin_name:
            raise ValueError(
                "metadata.yaml 中 name 含有路径分隔符，不可用于 importlib 加载。"
            )
        if not plugin_name.isidentifier() or keyword.iskeyword(plugin_name):
            raise Exception(
                "metadata.yaml 中 name 不是合法的模块名称（应为合法 Python 标识符且非关键字）。",
            )

    @classmethod
    def plugin_dir_name_from_metadata(cls, plugin_path: str) -> str:
        """Return the validated package directory name from metadata."""
        metadata_path = os.path.join(plugin_path, "metadata.yaml")
        if not os.path.exists(metadata_path):
            raise Exception("未找到 metadata.yaml，无法获取插件目录名。")
        with open(metadata_path, encoding="utf-8") as handle:
            metadata = yaml.safe_load(handle)
        if not isinstance(metadata, dict):
            raise Exception("metadata.yaml 格式错误。")
        plugin_name = metadata.get("name")
        if not isinstance(plugin_name, str) or not plugin_name.strip():
            raise Exception("metadata.yaml 中缺少 name 字段。")
        dir_name = cls.normalize_plugin_dir_name(plugin_name)
        if not dir_name:
            raise Exception("metadata.yaml 中 name 字段内容非法。")
        cls.validate_importable_name(dir_name)
        return dir_name

    @staticmethod
    def validate_astrbot_version_specifier(
        version_spec: object,
    ) -> tuple[bool, str | None]:
        """Check an optional PEP 440 plugin version range."""
        return validate_astrbot_version_specifier(version_spec)

    @staticmethod
    def _recovery_state(
        requirements_path: str,
        *,
        reserved: bool,
    ) -> ImportDependencyRecoveryState:
        if reserved or not os.path.exists(requirements_path):
            return ImportDependencyRecoveryState(ImportDependencyRecoveryMode.DISABLED)
        install_plan = plan_missing_requirements_install(requirements_path)
        if install_plan is None:
            return ImportDependencyRecoveryState(
                ImportDependencyRecoveryMode.RECOVER_ON_FAILURE,
            )
        if install_plan.version_mismatch_names:
            return ImportDependencyRecoveryState(
                ImportDependencyRecoveryMode.REINSTALL_ON_FAILURE,
                install_plan=install_plan,
            )
        return ImportDependencyRecoveryState(
            ImportDependencyRecoveryMode.PRELOAD_AND_RECOVER,
            install_plan=install_plan,
        )

    def _try_import_from_installed_dependencies(
        self,
        *,
        path: str,
        module_str: str,
        root_dir_name: str,
        requirements_path: str,
        import_exc: Exception,
        module_importer: Callable[..., ModuleType],
    ) -> ModuleType | None:
        try:
            logger.info(
                "插件 %s 导入失败，尝试从已安装依赖恢复: %s",
                root_dir_name,
                import_exc,
            )
            self._packages.prefer_installed_dependencies(requirements_path)
            module = module_importer(path, fromlist=[module_str])
            logger.info(
                "插件 %s 已从 site-packages 恢复依赖，跳过重新安装。", root_dir_name
            )
            return module
        except (ImportError, ModuleNotFoundError) as recover_exc:
            logger.info(
                "插件 %s 已安装依赖恢复失败，将重新安装依赖: %s",
                root_dir_name,
                recover_exc,
            )
            return None

    async def import_with_dependency_recovery(
        self,
        *,
        path: str,
        module_str: str,
        root_dir_name: str,
        requirements_path: str,
        reserved: bool = False,
    ) -> ModuleType:
        """Import a plugin and recover missing non-bundled requirements."""
        module_importer = self._module_importer or import_module
        recovery_state = self._recovery_state(requirements_path, reserved=reserved)
        if recovery_state.mode is ImportDependencyRecoveryMode.PRELOAD_AND_RECOVER:
            try:
                async with self._packages.install_import_guard():
                    self._packages.prefer_installed_dependencies(requirements_path)
            except Exception as exc:
                logger.info("插件 %s 预加载已安装依赖失败: %s", root_dir_name, exc)
        try:
            async with self._packages.install_import_guard():
                module = module_importer(path, fromlist=[module_str])
            if (
                recovery_state.install_plan is not None
                and recovery_state.install_plan.missing_names
            ):
                logger.error(
                    "Plugin %s loaded, but some dependencies declared in %s are "
                    "missing or mismatched (%s) and were not automatically installed "
                    "because importing did not raise ModuleNotFoundError.",
                    root_dir_name,
                    requirements_path,
                    sorted(recovery_state.install_plan.missing_names),
                )
            return module
        except ModuleNotFoundError as import_exc:
            if recovery_state.mode in {
                ImportDependencyRecoveryMode.PRELOAD_AND_RECOVER,
                ImportDependencyRecoveryMode.RECOVER_ON_FAILURE,
            }:
                async with self._packages.install_import_guard():
                    recovered_module = self._try_import_from_installed_dependencies(
                        path=path,
                        module_str=module_str,
                        root_dir_name=root_dir_name,
                        requirements_path=requirements_path,
                        import_exc=import_exc,
                        module_importer=module_importer,
                    )
                if recovered_module is not None:
                    return recovered_module
            elif (
                recovery_state.mode is ImportDependencyRecoveryMode.REINSTALL_ON_FAILURE
            ):
                assert recovery_state.install_plan is not None
                logger.info(
                    "插件 %s 预检查检测到版本不匹配，跳过已安装依赖恢复: %s",
                    root_dir_name,
                    sorted(recovery_state.install_plan.version_mismatch_names),
                )
            plugin_dir_path = os.path.dirname(requirements_path)
            await self._packages.ensure_requirements(plugin_dir_path, root_dir_name)
            async with self._packages.install_import_guard():
                return module_importer(path, fromlist=[module_str])

    @staticmethod
    def related_modules(plugin_root_dir: str, *, reserved: bool) -> list[str]:
        """Return all imported Python modules owned by one plugin package."""
        namespace = "astrbot.builtin_stars" if reserved else "data.plugins"
        module_prefix = f"{namespace}.{plugin_root_dir}"
        return [
            key
            for key in list(sys.modules)
            if PluginCatalog.is_plugin_module_path(key, module_prefix)
        ]

    def purge_modules(
        self,
        *,
        module_patterns: list[str] | None = None,
        root_dir_name: str | None = None,
        reserved: bool = False,
    ) -> None:
        """Remove only modules owned by a plugin package from ``sys.modules``."""
        if module_patterns:
            for pattern in module_patterns:
                for key in list(sys.modules):
                    if key.startswith(pattern):
                        del sys.modules[key]
                        logger.debug("删除模块 %s", key)
        if root_dir_name:
            for module_name in self.related_modules(root_dir_name, reserved=reserved):
                sys.modules.pop(module_name, None)
            self.clear_plugin_bytecode(root_dir_name, reserved=reserved)
        importlib.invalidate_caches()

    def clear_plugin_bytecode(
        self,
        root_dir_name: str,
        *,
        reserved: bool = False,
    ) -> None:
        """Remove cached bytecode for python sources owned by one plugin root."""
        root = (
            Path(self._reserved_plugin_path if reserved else self._plugin_store_path)
            / root_dir_name
        )
        clear_plugin_bytecode(root)

    def cleanup_failed_package(self, dir_name: str, *, reserved: bool = False) -> None:
        """Roll back all published state left by a failed plugin import/load."""
        self.purge_modules(root_dir_name=dir_name, reserved=reserved)
        for metadata in self._catalog.cleanup_failed_package(
            dir_name, reserved=reserved
        ):
            self._extensions.rollback_metadata(metadata)

    def unpublish_plugin(self, plugin_module_path: str) -> StarMetadata | None:
        """Remove one live plugin's declarations and imported package modules."""
        metadata = self._catalog.unpublish(plugin_module_path)
        if metadata is not None:
            self.purge_modules(
                root_dir_name=metadata.root_dir_name,
                reserved=metadata.reserved,
            )
        return metadata

    def _build_failed_plugin_record(
        self,
        *,
        root_dir_name: str,
        plugin_dir_path: str,
        reserved: bool,
        error: BaseException | str,
        error_trace: str,
    ) -> dict[str, Any]:
        record: dict[str, Any] = {
            "name": root_dir_name,
            "error": safe_error("", error),
            "traceback": redact_sensitive_text(error_trace),
            "reserved": reserved,
        }
        try:
            metadata = self.load_metadata(plugin_path=plugin_dir_path)
            record.update(
                {
                    "name": metadata.name,
                    "author": metadata.author,
                    "desc": metadata.desc,
                    "short_desc": metadata.short_desc,
                    "version": metadata.version,
                    "repo": metadata.repo,
                    "display_name": metadata.display_name,
                    "support_platforms": metadata.support_platforms,
                    "astrbot_version": metadata.astrbot_version,
                },
            )
        except Exception as metadata_error:
            logger.debug(
                "读取失败插件 %s 元数据失败: %s", root_dir_name, metadata_error
            )
        return record

    def _rebuild_failed_plugin_info(self) -> None:
        if not self._failed_plugins:
            self._failed_plugin_info = ""
            return
        lines = []
        for dir_name, info in self._failed_plugins.items():
            error = info.get("error", "未知错误")
            display_name = info.get("display_name") or info.get("name") or dir_name
            version = info.get("version") or info.get("astrbot_version")
            if version:
                lines.append(
                    f"加载插件「{display_name}」(目录: {dir_name}, 版本: {version}) 时出现问题，原因：{error}。",
                )
            else:
                lines.append(
                    f"加载插件「{display_name}」(目录: {dir_name}) 时出现问题，原因：{error}。"
                )
        self._failed_plugin_info = "\n".join(lines) + "\n"

    def record_failed_install(
        self,
        *,
        dir_name: str,
        plugin_path: str,
        error: Exception,
    ) -> None:
        """Record a failed staged installation without publishing it as a plugin."""
        if (
            not dir_name
            or not plugin_path
            or not os.path.isdir(plugin_path)
            or dir_name in self._failed_plugins
            or self._catalog.plugins.get_by_name(dir_name) is not None
        ):
            return
        if any(
            plugin.root_dir_name == dir_name for plugin in self._catalog.plugins.all()
        ):
            return
        self._failed_plugins[dir_name] = self._build_failed_plugin_record(
            root_dir_name=dir_name,
            plugin_dir_path=plugin_path,
            reserved=False,
            error=error,
            error_trace=traceback.format_exc(),
        )
        self._rebuild_failed_plugin_info()

    async def _load_preferences(self) -> tuple[list, list, dict]:
        return (
            await self._preferences.global_get("inactivated_plugins", []),
            await self._preferences.global_get("inactivated_llm_tools", []),
            await self._preferences.global_get("alter_cmd", {}),
        )

    def _load_plugin_config(
        self,
        plugin_dir_path: str,
        root_dir_name: str,
    ) -> AstrBotConfig | None:
        schema_path = os.path.join(plugin_dir_path, "config.schema.json")
        if not os.path.isfile(schema_path):
            return None
        with open(schema_path, encoding="utf-8-sig") as handle:
            return AstrBotConfig(
                config_path=os.path.join(
                    self._plugin_config_path,
                    f"{root_dir_name}_config.json",
                ),
                schema=json.loads(handle.read()),
            )

    def _publish_deferred_metadata(
        self,
        metadata: StarMetadata,
        previous: StarMetadata | None,
    ) -> None:
        if previous is None:
            self._catalog.publish_plugin(metadata)
            return
        self._catalog.plugins.replace_module(metadata)
        self._catalog.refresh_plugin_log_modules(metadata)

    def _restore_deferred_snapshot(self, snapshot: StarMetadata | None) -> None:
        """Restore the deferred manifest after a failed activation attempt."""
        if snapshot is None or not snapshot.module_path:
            return
        existing = self._catalog.plugins.get_by_module(snapshot.module_path)
        if existing is None:
            self._catalog.publish_plugin(snapshot)
        elif existing is not snapshot:
            self._publish_deferred_metadata(snapshot, existing)

    def _apply_plugin_metadata(
        self,
        metadata: StarMetadata,
        plugin_dir_path: str,
        plugin_config: AstrBotConfig | None,
        *,
        ignore_version_check: bool,
        metadata_yaml: StarMetadata,
    ) -> tuple[str, str, str]:
        metadata.name = metadata_yaml.name
        metadata.author = metadata_yaml.author
        metadata.desc = metadata_yaml.desc
        metadata.short_desc = metadata_yaml.short_desc
        metadata.version = metadata_yaml.version
        metadata.repo = metadata_yaml.repo
        metadata.display_name = metadata_yaml.display_name
        metadata.support_platforms = metadata_yaml.support_platforms
        metadata.astrbot_version = metadata_yaml.astrbot_version
        metadata.dashboard = metadata_yaml.dashboard
        metadata.dashboard_root = metadata_yaml.dashboard_root
        metadata.views = metadata_yaml.views
        metadata.i18n = metadata_yaml.i18n
        metadata.authorization_actions = metadata_yaml.authorization_actions
        metadata.contributors = metadata_yaml.contributors
        metadata.links = metadata_yaml.links
        if not ignore_version_check:
            is_valid, error_message = self.validate_astrbot_version_specifier(
                metadata.astrbot_version,
            )
            if not is_valid:
                raise PluginVersionUnsupportedError(
                    error_message
                    or "The plugin does not support the current AstrBot version.",
                )
        metadata.config = plugin_config
        plugin_name = (metadata.name or "unknown").lower().replace("/", "_")
        plugin_author = (metadata.author or "unknown").lower().replace("/", "_")
        plugin_id = f"{plugin_author}/{plugin_name}"
        if metadata.star_cls_type:
            setattr(metadata.star_cls_type, "plugin_id", plugin_id)
        return plugin_name, plugin_author, plugin_id

    def _instantiate_plugin(
        self,
        metadata: StarMetadata,
        plugin_config: AstrBotConfig | None,
        plugin_name: str,
        plugin_author: str,
        plugin_id: str,
    ) -> None:
        del plugin_name, plugin_author
        if metadata.star_cls_type is None:
            return
        with plugin_scope(plugin_id):
            if plugin_config:
                metadata.star_cls = metadata.star_cls_type(
                    context=self._plugin_context.for_plugin(
                        metadata.plugin_id,
                        metadata.authorization_actions,
                        allow_core_actions=metadata.reserved,
                    ),
                    config=plugin_config,
                )
            else:
                metadata.star_cls = metadata.star_cls_type(
                    context=self._plugin_context.for_plugin(
                        metadata.plugin_id,
                        metadata.authorization_actions,
                        allow_core_actions=metadata.reserved,
                    )
                )
        if metadata.star_cls:
            setattr(metadata.star_cls, "plugin_id", plugin_id)

    def bind_handlers(
        self,
        metadata: StarMetadata,
        inactivated_llm_tools: list,
    ) -> None:
        """Bind declared handlers/tools to the newly constructed Star instance."""
        assert metadata.module_path is not None
        plugin_disabled = metadata.star_cls is None
        catalogs = self._catalog.runtime_catalogs
        for handler in catalogs.handlers.get_handlers_by_module_name(
            metadata.module_path
        ):
            raw_handler = (
                handler.handler.func
                if isinstance(handler.handler, functools.partial)
                else handler.handler
            )
            handler.handler = raw_handler
            if not plugin_disabled and metadata.star_cls is not None:
                handler.handler = functools.partial(raw_handler, metadata.star_cls)

        for func_tool in catalogs.tools.func_list:
            tools = list(self._catalog.iter_tool_tree(func_tool))
            for tool in tools:
                if tool.handler_module_path != metadata.module_path:
                    continue
                raw_handler = (
                    tool.handler.func
                    if isinstance(tool.handler, functools.partial)
                    else tool.handler
                )
                tool.handler = raw_handler
                tool.active = not plugin_disabled
                if (
                    raw_handler is not None
                    and not plugin_disabled
                    and metadata.star_cls
                ):
                    tool.handler = functools.partial(raw_handler, metadata.star_cls)
                if tool.name in inactivated_llm_tools:
                    tool.active = False

    def _apply_plugin_handler_permissions(
        self,
        metadata: StarMetadata,
        alter_cmd: dict,
    ) -> list[str]:
        assert metadata.module_path is not None
        plugin_logger = logging.LoggerAdapter(
            logger,
            {"plugin_name": metadata.name or metadata.root_dir_name},
        )
        full_names: list[str] = []
        plugin_cfg = alter_cmd.setdefault(metadata.name, {})
        for (
            handler
        ) in self._catalog.runtime_catalogs.handlers.get_handlers_by_module_name(
            metadata.module_path,
        ):
            full_names.append(handler.handler_full_name)
            command_id = command_id_for_handler(metadata.name or "", handler)
            command = take_alter_cmd_entry(plugin_cfg, command_id)
            configured_action = (
                command.get("permission_action") if isinstance(command, dict) else None
            )
            if isinstance(configured_action, str) and configured_action:
                action = self._resolve_plugin_action(metadata, configured_action)
                for filter_ in handler.event_filters:
                    if isinstance(filter_, ActionPermissionFilter):
                        filter_.action = action
                        break
                else:
                    handler.event_filters.append(ActionPermissionFilter(action))
                plugin_logger.debug(
                    "插入权限过滤器 %s 到 %s 的 %s 方法。",
                    action,
                    metadata.name,
                    handler.handler_name,
                )

            permission_filters = [
                filter_
                for filter_ in handler.event_filters
                if isinstance(filter_, ActionPermissionFilter)
            ]
            for filter_ in permission_filters:
                filter_.action = self._resolve_plugin_action(metadata, filter_.action)
            if (
                not metadata.reserved
                and handler.event_type is EventType.AdapterMessageEvent
                and not permission_filters
            ):
                # Plugin message handlers execute with user-originated events.
                # Without an explicit action they have no policy boundary, so
                # bind an intentionally invalid action and fail closed.
                handler.event_filters.append(
                    ActionPermissionFilter("plugin:__undeclared__")
                )
                plugin_logger.warning(
                    "Plugin handler %s has no declared authorization action; denying it.",
                    handler.handler_full_name,
                )
        return full_names

    @staticmethod
    def _resolve_plugin_action(metadata: StarMetadata, action: str) -> str:
        """Expand and validate plugin-local action declarations."""

        if not action.startswith("plugin:"):
            return action
        local_action = action.removeprefix("plugin:")
        prefix = f"plugin:{metadata.plugin_id}:"
        resolved_action = (
            f"{prefix}{local_action}" if ":" not in local_action else action
        )
        if (
            not resolved_action.startswith(prefix)
            or resolved_action not in metadata.authorization_actions
        ):
            raise ValueError(
                f"Plugin handler action is not declared: {resolved_action!r}"
            )
        return resolved_action

    async def _initialize_plugin_and_run_hooks(self, metadata: StarMetadata) -> None:
        await self._extensions.initialize(metadata)
        for (
            handler
        ) in self._catalog.runtime_catalogs.handlers.get_handlers_by_event_type(
            EventType.OnPluginLoadedEvent,
        ):
            source_plugin = self._catalog.plugins.get_by_module(
                handler.handler_module_path,
            )
            handler_plugin_name = (
                source_plugin.name if source_plugin else None
            ) or handler.handler_module_path
            try:
                logger.info(
                    "hook(on_plugin_loaded) -> %s - %s",
                    handler_plugin_name,
                    handler.handler_name,
                    extra={"plugin_name": handler_plugin_name},
                )
                with plugin_scope(source_plugin.plugin_id if source_plugin else None):
                    await handler.handler(metadata)
            except Exception:
                logger.error(
                    traceback.format_exc(),
                    extra={"plugin_name": handler_plugin_name},
                )

    async def load(
        self,
        *,
        specified_module_path: str | None = None,
        specified_dir_name: str | None = None,
        ignore_version_check: bool = False,
        sync_command_configs_after_load: bool = True,
        deferred_activation: bool = False,
        live_import_deferred: bool | None = None,
        specified_reserved: bool | None = None,
    ) -> tuple[bool, str | None]:
        """Discover candidate packages and load each selected module.

        Args:
            specified_module_path: Optional exact plugin entry module.
            specified_dir_name: Optional exact plugin package directory.
            ignore_version_check: Whether to bypass plugin version validation.
            sync_command_configs_after_load: Whether to synchronize the
                shared command store after publication. Staged reloads disable
                this until their isolated declarations are promoted.
            deferred_activation: Whether this load activates a previously
                deferred plugin manifest. Staged reloads use isolated catalogs,
                so they pass the pending activation explicitly.
            live_import_deferred: Deferred import state of the live generation
                replaced by a staged reload. ``None`` means there is no live
                generation. A non-deferred live generation stays imported even
                when the plugin is disabled, while a deferred one keeps its
                metadata-only representation.
            specified_reserved: Restrict a directory retry to its original
                plugin root. When omitted, a targeted load addresses the user
                store unless a bundled module path selects the bundled root.
        """
        plugin_modules: list[PluginModuleEntry] = []
        scan_errors: dict[bool, str] = {}
        discovery_errors: list[tuple[str, bool, str, Exception]] = []
        full_load = not specified_module_path and not specified_dir_name
        target_reserved = specified_reserved
        if not full_load and target_reserved is None:
            target_reserved = bool(
                specified_module_path
                and specified_module_path.startswith("astrbot.builtin_stars.")
            )
        for module in self.discover_modules():
            reserved = bool(module.get("reserved", False))
            if (
                specified_dir_name
                and target_reserved is not None
                and reserved != target_reserved
            ):
                continue
            if "scan_error" in module:
                scan_errors[reserved] = module["scan_error"]
                continue
            if "error" not in module:
                plugin_modules.append(module)
                continue
            name = str(module.get("pname", ""))
            if specified_dir_name and specified_dir_name != name:
                continue
            namespace = "astrbot.builtin_stars" if reserved else "data.plugins"
            if (
                specified_module_path
                and specified_module_path != f"{namespace}.{name}.main"
            ):
                continue
            if module.get("known_only"):
                # Only a known failure in this root establishes that the path was a plugin.
                record = self._failed_plugins.get(name)
                if (
                    not isinstance(record, dict)
                    or bool(record.get("reserved", False)) != reserved
                    or (
                        not isinstance(record, _PluginDiscoveryFailure)
                        and specified_dir_name != name
                    )
                ):
                    continue
            discovery_errors.append(
                (
                    name,
                    reserved,
                    str(module.get("error_msg", "")),
                    module["error"],
                )
            )

        if full_load:
            # Only a completed scan can invalidate a root's discovery failures.
            for name, record in list(self._failed_plugins.items()):
                if (
                    isinstance(record, _PluginDiscoveryFailure)
                    and record["reserved"] not in scan_errors
                ):
                    del self._failed_plugins[name]
        elif scan_errors:
            # A failure in the other root must not block a targeted reload.
            if target_reserved in scan_errors:
                return False, scan_errors[target_reserved]

        if not full_load:
            target_modules: list[PluginModuleEntry] = []
            for module in plugin_modules:
                module_name = str(module.get("pname", ""))
                if specified_dir_name and module_name != specified_dir_name:
                    continue
                if specified_module_path:
                    namespace = (
                        "astrbot.builtin_stars"
                        if bool(module.get("reserved", False))
                        else "data.plugins"
                    )
                    module_path = (
                        f"{namespace}.{module_name}.{module.get('module', '')}"
                    )
                    if module_path != specified_module_path:
                        continue
                target_modules.append(module)
            plugin_modules = target_modules
            if not plugin_modules and not discovery_errors:
                removed_failure = False
                if specified_dir_name is not None:
                    record = self._failed_plugins.get(specified_dir_name)
                    if isinstance(record, _PluginDiscoveryFailure):
                        record_reserved = bool(record.get("reserved", False))
                        if record_reserved not in scan_errors and (
                            target_reserved is None
                            or target_reserved == record_reserved
                        ):
                            del self._failed_plugins[specified_dir_name]
                            removed_failure = True
                if removed_failure:
                    self._rebuild_failed_plugin_info()
                target = specified_dir_name or specified_module_path
                return False, f"No entry module found for plugin {target}."

        has_load_error = bool(discovery_errors)
        for name, reserved, message, error in discovery_errors:
            logger.error(message)
            self._failed_plugins[name] = _PluginDiscoveryFailure(
                name=name,
                reserved=reserved,
                error=message,
                traceback="".join(traceback.format_exception(error)),
            )

        (
            inactivated_plugins,
            inactivated_llm_tools,
            alter_cmd,
        ) = await self._load_preferences()
        return await self._load_modules(
            plugin_modules,
            inactivated_plugins,
            inactivated_llm_tools,
            alter_cmd,
            specified_module_path=specified_module_path,
            specified_dir_name=specified_dir_name,
            ignore_version_check=ignore_version_check,
            sync_command_configs_after_load=sync_command_configs_after_load,
            deferred_activation=deferred_activation,
            live_import_deferred=live_import_deferred,
            has_load_error=has_load_error,
            scan_errors=scan_errors,
            full_load=full_load,
        )

    async def _load_modules(
        self,
        plugin_modules: list[PluginModuleEntry],
        inactivated_plugins: list,
        inactivated_llm_tools: list,
        alter_cmd: dict,
        *,
        specified_module_path: str | None,
        specified_dir_name: str | None,
        ignore_version_check: bool,
        sync_command_configs_after_load: bool,
        deferred_activation: bool = False,
        live_import_deferred: bool | None = None,
        has_load_error: bool = False,
        scan_errors: dict[bool, str] | None = None,
        full_load: bool = False,
    ) -> tuple[bool, str | None]:
        for plugin_module in plugin_modules:
            plugin_logger: logging.Logger | logging.LoggerAdapter = logger
            root_dir_name = str(plugin_module.get("pname", ""))
            reserved = bool(plugin_module.get("reserved", False))
            plugin_dir_path = (
                os.path.join(self._reserved_plugin_path, root_dir_name)
                if reserved
                else os.path.join(self._plugin_store_path, root_dir_name)
            )
            deferred_snapshot: StarMetadata | None = None
            try:
                module_str = str(plugin_module.get("module", ""))
                requirements_path = os.path.join(plugin_dir_path, "requirements.txt")
                module_path = (
                    ("astrbot.builtin_stars." if reserved else "data.plugins.")
                    + root_dir_name
                    + "."
                    + module_str
                )
                if specified_module_path and module_path != specified_module_path:
                    continue
                if specified_dir_name and root_dir_name != specified_dir_name:
                    continue

                # Use the directory name until plugin metadata is available.
                plugin_logger = logging.LoggerAdapter(
                    logger,
                    {"plugin_name": root_dir_name},
                )
                validated_metadata = self.load_metadata(plugin_path=plugin_dir_path)
                previous = self._catalog.plugins.get_by_module(module_path)
                if previous is not None:
                    deferred = previous.import_deferred
                elif live_import_deferred is not None:
                    deferred = live_import_deferred
                else:
                    deferred = False
                has_live_generation = (
                    previous is not None or live_import_deferred is not None
                )
                plugin_disabled = module_path in inactivated_plugins
                deferred_snapshot = (
                    copy(previous) if deferred and not plugin_disabled else None
                )
                activating_deferred = (
                    deferred_snapshot is not None or deferred_activation
                )

                module: ModuleType | None = None
                if not plugin_disabled or (has_live_generation and not deferred):
                    plugin_logger.info("Loading plugin %s ...", root_dir_name)
                    try:
                        module = await self.import_with_dependency_recovery(
                            path=module_path,
                            module_str=module_str,
                            root_dir_name=root_dir_name,
                            requirements_path=requirements_path,
                            reserved=reserved,
                        )
                    except Exception as exc:
                        error_trace = traceback.format_exc()
                        plugin_logger.error(error_trace)
                        plugin_logger.error(
                            "插件 %s 导入失败。原因：%s", root_dir_name, exc
                        )
                        has_load_error = True
                        self._failed_plugins[root_dir_name] = (
                            self._build_failed_plugin_record(
                                root_dir_name=root_dir_name,
                                plugin_dir_path=plugin_dir_path,
                                reserved=reserved,
                                error=exc,
                                error_trace=error_trace,
                            )
                        )
                        self.cleanup_failed_package(root_dir_name, reserved=reserved)
                        self._restore_deferred_snapshot(deferred_snapshot)
                        continue

                plugin_config = self._load_plugin_config(plugin_dir_path, root_dir_name)
                logo_path = os.path.join(plugin_dir_path, "logo.png")
                if previous is not None and not deferred:
                    logger.warning(
                        "Plugin %s is already loaded; keeping its existing runtime.",
                        root_dir_name,
                    )
                    continue
                if module is None:
                    metadata = StarMetadata(
                        module_path=module_path,
                        root_dir_name=root_dir_name,
                        reserved=reserved,
                        activated=False,
                    )
                    metadata.import_deferred = True
                    try:
                        self._apply_plugin_metadata(
                            metadata,
                            plugin_dir_path,
                            plugin_config,
                            ignore_version_check=ignore_version_check,
                            metadata_yaml=validated_metadata,
                        )
                    finally:
                        plugin_logger = logging.LoggerAdapter(
                            logger,
                            {"plugin_name": metadata.name or root_dir_name},
                        )
                    if os.path.exists(logo_path):
                        metadata.logo_path = logo_path
                    self._publish_deferred_metadata(metadata, previous)
                    failed_record = self._failed_plugins.get(root_dir_name)
                    if (
                        isinstance(failed_record, dict)
                        and failed_record.get("reserved", False) == reserved
                    ):
                        self._failed_plugins.pop(root_dir_name, None)
                    continue

                declaration = collect_star_declaration(module)
                if declaration is None:
                    raise Exception(
                        f"插件 {root_dir_name} 未声明 Star 类。"
                        "请确保 main.py 中存在继承自 Star 的插件主类。",
                    )
                if declaration.module_path != module_path:
                    raise ValueError(
                        "Plugin Star declaration must belong to its entry module: "
                        f"{declaration.module_path!r}",
                    )
                metadata = StarMetadata(
                    star_cls_type=declaration.star_cls_type,
                    module_path=declaration.module_path,
                    module=module,
                    root_dir_name=root_dir_name,
                    reserved=reserved,
                    activated=not plugin_disabled,
                )
                try:
                    plugin_name, plugin_author, plugin_id = self._apply_plugin_metadata(
                        metadata,
                        plugin_dir_path,
                        plugin_config,
                        ignore_version_check=ignore_version_check,
                        metadata_yaml=validated_metadata,
                    )
                finally:
                    # metadata.name is populated before version validation, so
                    # refresh attribution even when validation rejects the load.
                    plugin_logger = logging.LoggerAdapter(
                        logger,
                        {"plugin_name": metadata.name or root_dir_name},
                    )
                declarations = collect_plugin_module_declarations(module)
                self._catalog.materialize_declarations(
                    metadata, declaration, declarations
                )
                self._catalog.register_adapter_descriptors(
                    self._catalog.module_prefix(metadata)
                )
                if previous is not None:
                    self._publish_deferred_metadata(metadata, previous)
                else:
                    self._catalog.publish_plugin(metadata)
                if metadata.activated:
                    self._instantiate_plugin(
                        metadata,
                        plugin_config,
                        plugin_name,
                        plugin_author,
                        plugin_id,
                    )
                else:
                    metadata.star_cls = None
                    plugin_logger.info("Plugin %s is disabled.", metadata.name)
                self.bind_handlers(metadata, inactivated_llm_tools)
                if os.path.exists(logo_path):
                    metadata.logo_path = logo_path
                metadata.star_handler_full_names = (
                    self._apply_plugin_handler_permissions(
                        metadata,
                        alter_cmd,
                    )
                )
                if self._after_module_materialized is not None:
                    self._after_module_materialized()
                if activating_deferred:
                    # Do not dispatch a newly registered command with its default settings.
                    metadata.activated = False
                    await sync_command_configs(
                        self._execution_context.database,
                        self._catalog.runtime_catalogs.handlers,
                        module_path=module_path,
                    )
                    metadata.activated = True
                await self._initialize_plugin_and_run_hooks(metadata)
                failed_record = self._failed_plugins.get(root_dir_name)
                if (
                    isinstance(failed_record, dict)
                    and failed_record.get("reserved", False) == reserved
                ):
                    self._failed_plugins.pop(root_dir_name, None)
            except Exception as exc:
                plugin_logger.error("----- 插件 %s 载入失败 -----", root_dir_name)
                errors = traceback.format_exc()
                for line in errors.split("\n"):
                    plugin_logger.error("| %s", line)
                plugin_logger.error("----------------------------------")
                has_load_error = True
                self._failed_plugins[root_dir_name] = self._build_failed_plugin_record(
                    root_dir_name=root_dir_name,
                    plugin_dir_path=plugin_dir_path,
                    reserved=reserved,
                    error=exc,
                    error_trace=errors,
                )
                self.cleanup_failed_package(root_dir_name, reserved=reserved)
                self._restore_deferred_snapshot(deferred_snapshot)

        for handler in logging.root.handlers[:]:
            logging.root.removeHandler(handler)
        if sync_command_configs_after_load:
            await self.sync_command_configs()
        await self._preferences.global_put("alter_cmd", alter_cmd)
        self._rebuild_failed_plugin_info()
        if full_load and scan_errors:
            return False, "\n".join(
                [*scan_errors.values(), self._failed_plugin_info]
            ).strip()
        if has_load_error:
            return False, self._failed_plugin_info
        return True, None

    async def sync_command_configs(self) -> None:
        """Synchronize persisted command state for this loader's catalog."""
        try:
            await sync_command_configs(
                self._execution_context.database,
                self._catalog.runtime_catalogs.handlers,
            )
            config_manager = getattr(
                self._execution_context, "astrbot_config_mgr", None
            )
            for config_id, config in getattr(config_manager, "confs", {}).items():
                raw_plugin_set = config.get("plugin_set", ["*"])
                plugin_names = (
                    None
                    if raw_plugin_set in (None, ["*"])
                    else {str(name) for name in raw_plugin_set if str(name).strip()}
                )
                await persist_scoped_command_conflicts(
                    self._execution_context.database,
                    self._catalog.runtime_catalogs.handlers,
                    config_id,
                    plugin_names,
                )
            await apply_path_winners(self._execution_context.database, self._catalog)
        except Exception as exc:
            logger.error("同步指令配置失败: %s", exc)
            logger.error(traceback.format_exc())

    def pop_failed_plugin(self, dir_name: str) -> dict[str, Any] | None:
        """Remove and return one failure record, rebuilding its summary."""
        record = self._failed_plugins.pop(dir_name, None)
        self._rebuild_failed_plugin_info()
        return record

    def remove_failed_plugin(self, dir_name: str) -> None:
        """Forget a failure record after successful reload or uninstall."""
        self.pop_failed_plugin(dir_name)

    def restore_failed_plugin_record(
        self, dir_name: str, record: dict[str, Any] | None
    ) -> None:
        """Restore or clear a failure record after a failed repair attempt."""
        if record is None:
            self._failed_plugins.pop(dir_name, None)
        else:
            self._failed_plugins[dir_name] = self._copy_failed_record(record)
        self._rebuild_failed_plugin_info()
