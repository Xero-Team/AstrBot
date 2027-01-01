import asyncio
import copy
import functools
import hashlib
import importlib
import json
import logging
import os
import shutil
import sys
import tempfile
import traceback
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
import yaml
from pydantic import BaseModel, ConfigDict

from astrbot.core.agent.handoff import FunctionTool
from astrbot.core.command import CommandEngine, CommandResolutionKind
from astrbot.core.db.po import AuthCapability, AuthPolicyOverride, CommandConfig
from astrbot.core.log import LogManager, _RecordEnricherFilter
from astrbot.core.platform.catalog import PlatformAdapterDescriptor
from astrbot.core.provider.catalog import ProviderAdapterDescriptor
from astrbot.core.provider.entities import ProviderType
from astrbot.core.runtime_catalogs import RuntimeCatalogs
from astrbot.core.star import plugin_lifecycle as plugin_lifecycle_module
from astrbot.core.star import plugin_runtime_common as runtime_common_module
from astrbot.core.star import plugin_runtime_loader as loader_module
from astrbot.core.star import star_manager as star_manager_module
from astrbot.core.star.dashboard_extension import (
    DashboardExtensionAccess,
    DashboardExtensionRegistry,
    DashboardJsonAction,
)
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.plugin_catalog import PluginCatalog
from astrbot.core.star.plugin_extension_coordinator import PluginExtensionCoordinator
from astrbot.core.star.plugin_lifecycle import PluginLifecycle, _undo_actions
from astrbot.core.star.plugin_package_installer import PluginPackageInstaller
from astrbot.core.star.plugin_runtime_common import (
    PluginDependencyInstallError,
    PluginVersionUnsupportedError,
)
from astrbot.core.star.plugin_runtime_loader import PluginRuntimeLoader
from astrbot.core.star.star import StarDeclaration, StarMetadata
from astrbot.core.star.star_handler import (
    EventType,
    StarHandlerMetadata,
)
from astrbot.core.star.star_manager import PluginManager
from astrbot.core.utils.astrbot_path import get_astrbot_system_tmp_path
from astrbot.core.utils.pip_installer import PipInstaller, PipInstallError
from astrbot.core.utils.requirements_utils import MissingRequirementsPlan
from astrbot.core.utils.task_utils import cancel_tracked_tasks

# --- Test Data & Helpers ---

TEST_PLUGIN_NAME = "helloworld"
TEST_PLUGIN_REPO = "https://github.com/AstrBotDevs/astrbot_plugin_helloworld"
TEST_PLUGIN_DIR = "helloworld"


class MockStar:
    def __init__(self):
        self.root_dir_name = TEST_PLUGIN_DIR
        self.name = TEST_PLUGIN_NAME
        self.repo = TEST_PLUGIN_REPO
        self.reserved = False
        self.module_path = f"data.plugins.{TEST_PLUGIN_DIR}.main"
        self.activated = True
        self.import_deferred = False
        self.star_cls = None
        self.star_cls_type = None
        self.info = {"repo": TEST_PLUGIN_REPO, "readme": ""}


class _DashboardEmptyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _DashboardResult(BaseModel):
    ok: bool


@pytest.mark.asyncio
async def test_plugin_lifecycle_refreshes_only_its_injected_platform_port() -> None:
    command_catalog = MagicMock()
    refresh_platform_commands = AsyncMock()
    lifecycle = PluginLifecycle(
        refresh_platform_commands=refresh_platform_commands,
        catalog=command_catalog,
        loader=MagicMock(),
        packages=MagicMock(),
        extensions=MagicMock(),
        preferences=MagicMock(),
        plugin_store_path="plugins",
        reserved_plugin_path="builtin_stars",
        background_tasks=set(),
    )

    await lifecycle._refresh_command_surfaces()

    command_catalog.refresh_command_catalogs.assert_called_once_with()
    refresh_platform_commands.assert_awaited_once_with()


def _write_local_test_plugin(plugin_path: Path, repo_url: str, version: str = "1.0.0"):
    """Creates a minimal valid plugin structure."""
    plugin_path.mkdir(parents=True, exist_ok=True)
    metadata = {
        "name": TEST_PLUGIN_NAME,
        "repo": repo_url,
        "version": version,
        "author": "AstrBot Team",
        "desc": "Local test plugin",
        "short_desc": "Local test short description",
    }
    with open(plugin_path / "metadata.yaml", "w", encoding="utf-8") as f:
        yaml.dump(metadata, f)
    with open(plugin_path / "main.py", "w", encoding="utf-8") as f:
        f.write("from astrbot.api.star import PluginContext, Star\n")
        f.write("class HelloWorld(Star):\n")
        f.write("    def __init__(self, context: PluginContext): ...\n")


def _write_healthy_plugin(plugin_path: Path, name: str) -> None:
    """Create one discoverable plugin entry that a targeted load skips."""
    plugin_path.mkdir(parents=True, exist_ok=True)
    (plugin_path / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": name,
                "author": "AstrBot Team",
                "desc": "Healthy sibling plugin",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    (plugin_path / "main.py").write_text(
        "from astrbot.api.star import Star\nclass Main(Star): pass\n",
        encoding="utf-8",
    )


def _write_requirements(plugin_path: Path):
    """Creates a requirements.txt file."""
    with open(plugin_path / "requirements.txt", "w", encoding="utf-8") as f:
        f.write("networkx\n")


def _write_plugin_archive(
    zip_file_path: Path,
    *,
    version: str = "1.0.0",
    include_requirements: bool = False,
) -> None:
    """Creates a valid plugin ZIP archive for upload/install tests."""
    source_dir = zip_file_path.parent / f"{zip_file_path.stem}_source"
    _write_local_test_plugin(source_dir, TEST_PLUGIN_REPO, version=version)
    if include_requirements:
        _write_requirements(source_dir)
    with zipfile.ZipFile(zip_file_path, "w") as archive:
        for path in source_dir.iterdir():
            archive.write(path, path.name)


def _write_dashboard_extension_metadata(plugin_path: Path, plugin_name: str) -> None:
    module_path = "pages/settings/app.js"
    module_content = b"export const plugin = true;\n"
    module_file = plugin_path / module_path
    module_file.parent.mkdir(parents=True, exist_ok=True)
    module_file.write_bytes(module_content)
    assets_manifest = plugin_path / "pages/settings/assets.v1.json"
    assets_manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "files": [
                    {
                        "path": module_path,
                        "sha256": hashlib.sha256(module_content).hexdigest(),
                        "size": len(module_content),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (plugin_path / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": plugin_name,
                "author": "AstrBot Team",
                "desc": "Dashboard extension integration test",
                "version": "1.0.0",
                "requires": {"dashboard_extension": 1},
                "dashboard": {
                    "extension_id": f"io.github.example.{plugin_name.replace('_', '-')}",
                    "pages": [
                        {
                            "id": "settings",
                            "title": "Settings",
                            "module": module_path,
                            "assets_manifest": "pages/settings/assets.v1.json",
                            "actions": ["config.read"],
                        }
                    ],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def test_load_plugin_i18n_reads_supported_locale_files(tmp_path: Path):
    plugin_path = tmp_path / "plugin"
    i18n_path = plugin_path / ".astrbot-plugin" / "i18n"
    i18n_path.mkdir(parents=True)
    (i18n_path / "zh-CN.json").write_text(
        json.dumps({"metadata": {"desc": "中文描述"}}, ensure_ascii=False),
        encoding="utf-8-sig",
    )
    (i18n_path / "en-US.json").write_text(
        json.dumps({"metadata": {"desc": "English description"}}),
        encoding="utf-8",
    )
    (i18n_path / "ru-RU.json").write_text(
        json.dumps({"metadata": {"desc": "Russian description"}}),
        encoding="utf-8",
    )
    (i18n_path / "README.md").write_text("ignored", encoding="utf-8")

    assert PluginRuntimeLoader.load_i18n(str(plugin_path)) == {
        "zh-CN": {"metadata": {"desc": "中文描述"}},
        "en-US": {"metadata": {"desc": "English description"}},
    }


def test_plugin_config_loads_config_schema(
    plugin_manager_pm: PluginManager,
    tmp_path: Path,
):
    plugin_path = tmp_path / "plugin"
    plugin_path.mkdir()
    config_path = tmp_path / "config"
    config_path.mkdir()
    (plugin_path / "config.schema.json").write_text(
        json.dumps({"field": {"type": "string", "default": "hello"}}),
        encoding="utf-8",
    )
    (plugin_path / "_conf_schema.json").write_text(
        json.dumps({"legacy": {"type": "string", "default": "ignored"}}),
        encoding="utf-8",
    )

    plugin_manager_pm.loader._plugin_config_path = str(config_path)
    config = plugin_manager_pm.loader._load_plugin_config(str(plugin_path), "plugin")

    assert config is not None
    assert config == {"field": "hello"}


def test_plugin_config_ignores_legacy_schema(
    plugin_manager_pm: PluginManager,
    tmp_path: Path,
):
    plugin_path = tmp_path / "plugin"
    plugin_path.mkdir()
    config_path = tmp_path / "config"
    config_path.mkdir()
    (plugin_path / "_conf_schema.json").write_text(
        json.dumps({"legacy": {"type": "string", "default": "hello"}}),
        encoding="utf-8",
    )

    plugin_manager_pm.loader._plugin_config_path = str(config_path)
    config = plugin_manager_pm.loader._load_plugin_config(str(plugin_path), "plugin")

    assert config is None
    assert not (config_path / "plugin_config.json").exists()


@pytest.mark.asyncio
async def test_load_plugin_schema_accepts_utf8_bom(
    plugin_manager_pm: PluginManager, tmp_path: Path, monkeypatch
):
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "bom_schema_plugin"
    module_path = f"data.plugins.{plugin_name}.main"
    plugin_path = Path(plugin_manager_pm.packages.store_path) / plugin_name
    plugin_path.mkdir()
    (plugin_path / "config.schema.json").write_text(
        json.dumps({"enabled": {"type": "bool", "default": True}}),
        encoding="utf-8-sig",
    )

    class SchemaPlugin:
        def __init__(self, context, config=None):
            self.context = context
            self.config = config

    metadata = StarMetadata(
        name=plugin_name,
        author="AstrBot Team",
        desc="BOM schema test plugin",
        version="1.0.0",
        root_dir_name=plugin_name,
        module_path=module_path,
    )

    async def mock_global_get(_key, default=None):
        return default

    async def mock_import_plugin_with_dependency_recovery(**_kwargs):
        return ModuleType(module_path)

    async def mock_sync_command_configs(*_args):
        return None

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle._preferences, "global_get", mock_global_get
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "discover_modules",
        lambda: [{"pname": plugin_name, "module": "main"}],
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "import_with_dependency_recovery",
        mock_import_plugin_with_dependency_recovery,
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "load_metadata",
        lambda **_kwargs: metadata,
    )
    monkeypatch.setattr(
        loader_module, "sync_command_configs", mock_sync_command_configs
    )
    _mock_star_declaration(monkeypatch, module_path, SchemaPlugin)
    config_path = tmp_path / "config"
    config_path.mkdir()
    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "_plugin_config_path",
        str(config_path),
    )

    try:
        success, error = await plugin_manager_pm.lifecycle.load(
            specified_dir_name=plugin_name
        )
        registered = plugin_manager_pm.catalog.runtime_catalogs.plugins.get_by_module(
            module_path
        )
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)

    assert success is True
    assert error is None
    assert registered is not None
    assert registered.config is not None


def test_load_plugin_i18n_ignores_legacy_directories(tmp_path: Path):
    plugin_path = tmp_path / "plugin"
    hidden_legacy_i18n_path = plugin_path / ".i18n"
    legacy_i18n_path = plugin_path / "i18n"
    hidden_legacy_i18n_path.mkdir(parents=True)
    legacy_i18n_path.mkdir()
    (hidden_legacy_i18n_path / "zh-CN.json").write_text(
        json.dumps({"metadata": {"desc": "隐藏旧目录"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (legacy_i18n_path / "zh-CN.json").write_text(
        json.dumps({"metadata": {"desc": "中文描述"}}, ensure_ascii=False),
        encoding="utf-8",
    )

    assert PluginRuntimeLoader.load_i18n(str(plugin_path)) == {}


def test_load_plugin_metadata_includes_i18n(tmp_path: Path):
    plugin_path = tmp_path / "helloworld"
    _write_local_test_plugin(plugin_path, TEST_PLUGIN_REPO)
    i18n_path = plugin_path / ".astrbot-plugin" / "i18n"
    i18n_path.mkdir(parents=True)
    (i18n_path / "zh-CN.json").write_text(
        json.dumps({"metadata": {"display_name": "你好世界"}}, ensure_ascii=False),
        encoding="utf-8",
    )

    metadata = PluginRuntimeLoader.load_metadata(str(plugin_path))

    assert metadata is not None
    assert metadata.short_desc == "Local test short description"
    assert metadata.i18n == {"zh-CN": {"metadata": {"display_name": "你好世界"}}}


def test_load_plugin_metadata_parses_contributors_and_links(tmp_path: Path):
    plugin_path = tmp_path / "helloworld"
    _write_local_test_plugin(plugin_path, TEST_PLUGIN_REPO)
    metadata_path = plugin_path / "metadata.yaml"
    data = yaml.safe_load(metadata_path.read_text(encoding="utf-8"))
    data["contributors"] = [
        {
            "name": " Alice ",
            "contact": {
                "email": " alice@example.org ",
                "homepage": "https://alice.example.org",
            },
        },
        {"name": "Bob", "contact": {"email": "", "other": "ignored"}},
        {"name": " ", "contact": {"email": "empty@example.org"}},
        "invalid",
    ]
    data["links"] = {
        "homepage": " https://example.org/plugin ",
        "issues": "https://github.com/example/repo/issues",
        "ignored": "https://example.org/ignored",
        "funding": {
            "github": "https://github.com/sponsors/example",
            "afdian": "",
            "ignored": "https://example.org/ignored",
            "custom": ["https://example.org/support", " ", 1],
        },
    }
    metadata_path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    metadata = PluginRuntimeLoader.load_metadata(str(plugin_path))

    assert metadata.contributors == [
        {
            "name": "Alice",
            "contact": {
                "email": "alice@example.org",
                "homepage": "https://alice.example.org",
            },
        },
        {"name": "Bob"},
    ]
    assert metadata.links == {
        "homepage": "https://example.org/plugin",
        "issues": "https://github.com/example/repo/issues",
        "ignored": "https://example.org/ignored",
        "funding": {
            "github": "https://github.com/sponsors/example",
            "custom": ["https://example.org/support"],
        },
    }


def test_load_plugin_metadata_rejects_top_level_pages(tmp_path: Path):
    plugin_path = tmp_path / "helloworld"
    _write_local_test_plugin(plugin_path, TEST_PLUGIN_REPO)
    metadata_path = plugin_path / "metadata.yaml"
    metadata = yaml.safe_load(metadata_path.read_text(encoding="utf-8"))
    metadata["pages"] = [{"name": "dashboard", "title": "Dashboard"}]
    metadata_path.write_text(yaml.dump(metadata), encoding="utf-8")

    with pytest.raises(Exception, match="top-level pages is unsupported"):
        PluginRuntimeLoader.load_metadata(str(plugin_path))


def test_load_plugin_metadata_raises_without_metadata_yaml(tmp_path: Path):
    plugin_path = tmp_path / "legacy_plugin"
    plugin_path.mkdir(parents=True, exist_ok=True)
    (plugin_path / "main.py").write_text("VALUE = 1\n", encoding="utf-8")

    with pytest.raises(Exception, match="未找到 metadata.yaml"):
        PluginRuntimeLoader.load_metadata(str(plugin_path))


def test_load_plugin_metadata_rejects_description_alias(tmp_path: Path):
    plugin_path = tmp_path / "legacy_plugin"
    plugin_path.mkdir(parents=True, exist_ok=True)
    (plugin_path / "metadata.yaml").write_text(
        yaml.dump(
            {
                "name": TEST_PLUGIN_NAME,
                "repo": TEST_PLUGIN_REPO,
                "version": "1.0.0",
                "author": "AstrBot Team",
                "description": "Legacy alias description",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(Exception, match="插件元数据信息不完整"):
        PluginRuntimeLoader.load_metadata(str(plugin_path))


def _bare_runtime_loader(plugin_root: Path) -> PluginRuntimeLoader:
    loader = object.__new__(PluginRuntimeLoader)
    loader._plugin_store_path = str(plugin_root)
    loader._reserved_plugin_path = str(plugin_root / "reserved")
    loader._plugin_config_path = str(plugin_root / "config")
    loader._catalog = cast(
        Any,
        SimpleNamespace(plugins=SimpleNamespace(get_by_module=lambda _path: None)),
    )
    loader._failed_plugins = {}
    loader._failed_plugin_info = ""
    loader._preferences = cast(Any, SimpleNamespace(global_put=AsyncMock()))
    loader.cleanup_failed_package = cast(Any, MagicMock())
    loader._build_failed_plugin_record = cast(
        Any, MagicMock(return_value={"error": "unsupported"})
    )
    loader._rebuild_failed_plugin_info = cast(Any, MagicMock())
    loader._after_module_materialized = None
    return loader


@pytest.mark.asyncio
async def test_load_failure_logs_metadata_name_before_version_validation(
    tmp_path: Path,
):
    plugin_dir = tmp_path / "dir-name"
    plugin_dir.mkdir()
    (plugin_dir / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "real-plugin",
                "author": "tester",
                "desc": "demo plugin",
                "version": "1.0.0",
                "astrbot_version": ">=999.0.0",
            }
        ),
        encoding="utf-8",
    )
    module = ModuleType("data.plugins.dir-name.main")
    star_cls = type("DemoStar", (), {"__module__": module.__name__})
    star_cls.__astrbot_star_declaration__ = StarDeclaration(
        star_cls_type=star_cls,
        module_path=module.__name__,
    )
    module.DemoStar = star_cls

    loader = _bare_runtime_loader(tmp_path)

    async def fake_import(**_kwargs: Any) -> ModuleType:
        return module

    loader.import_with_dependency_recovery = cast(Any, fake_import)

    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    collector = _Collector()
    collector.addFilter(_RecordEnricherFilter())
    loader_module.logger.addHandler(collector)
    root_handlers = logging.root.handlers[:]
    try:
        await loader._load_modules(
            cast(Any, [{"pname": "dir-name", "module": "main"}]),
            [],
            [],
            {},
            specified_module_path=None,
            specified_dir_name=None,
            ignore_version_check=False,
            sync_command_configs_after_load=False,
        )
    finally:
        loader_module.logger.removeHandler(collector)
        logging.root.handlers[:] = root_handlers

    failure_records = [record for record in records if record.levelno == logging.ERROR]
    assert failure_records
    assert {record.plugin_name for record in failure_records} == {"real-plugin"}
    assert {record.source for record in failure_records} == {"plugin"}
    assert any("dir-name" in record.getMessage() for record in failure_records)


@pytest.mark.asyncio
async def test_plugin_initialize_commits_dashboard_registration_atomically(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "dashboard_plugin"
    module_path = f"data.plugins.{plugin_name}.main"
    plugin_path = Path(plugin_manager_pm.packages.store_path) / plugin_name
    plugin_path.mkdir()
    _write_dashboard_extension_metadata(plugin_path, plugin_name)

    class DashboardPlugin:
        def __init__(self, context):
            self.context = context

        async def initialize(self):
            registrar = self.context.dashboard_extensions.for_plugin(self)
            registrar.register_json(
                DashboardJsonAction(
                    name="config.read",
                    input_model=_DashboardEmptyRequest,
                    output_model=_DashboardResult,
                ),
                self.read_config,
            )

        async def read_config(self, _payload, _context):
            return _DashboardResult(ok=True)

    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "discover_modules",
        lambda: [{"pname": plugin_name, "module": "main"}],
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "import_with_dependency_recovery",
        AsyncMock(return_value=ModuleType(module_path)),
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle._preferences,
        "global_get",
        AsyncMock(side_effect=lambda _key, default=None: default),
    )
    monkeypatch.setattr(
        loader_module,
        "sync_command_configs",
        AsyncMock(),
    )
    _mock_star_declaration(monkeypatch, module_path, DashboardPlugin)

    try:
        success, error = await plugin_manager_pm.lifecycle.load(
            specified_dir_name=plugin_name
        )
        snapshots = plugin_manager_pm.extensions.registry.snapshots()
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)

    assert success is True
    assert error is None
    assert len(snapshots) == 1
    assert snapshots[0].plugin_name == plugin_name
    assert list(snapshots[0].actions) == ["config.read"]


@pytest.mark.asyncio
async def test_plugin_initialize_failure_rolls_back_dashboard_registration(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "dashboard_plugin_failure"
    module_path = f"data.plugins.{plugin_name}.main"
    plugin_path = Path(plugin_manager_pm.packages.store_path) / plugin_name
    plugin_path.mkdir()
    _write_dashboard_extension_metadata(plugin_path, plugin_name)

    class DashboardPlugin:
        def __init__(self, context):
            self.context = context

        async def initialize(self):
            registrar = self.context.dashboard_extensions.for_plugin(self)
            registrar.register_json(
                DashboardJsonAction(
                    name="config.read",
                    input_model=_DashboardEmptyRequest,
                    output_model=_DashboardResult,
                ),
                self.read_config,
            )
            raise RuntimeError("initialize failed")

        async def read_config(self, _payload, _context):
            return _DashboardResult(ok=True)

    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "discover_modules",
        lambda: [{"pname": plugin_name, "module": "main"}],
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "import_with_dependency_recovery",
        AsyncMock(return_value=ModuleType(module_path)),
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle._preferences,
        "global_get",
        AsyncMock(side_effect=lambda _key, default=None: default),
    )
    monkeypatch.setattr(loader_module, "sync_command_configs", AsyncMock())
    _mock_star_declaration(monkeypatch, module_path, DashboardPlugin)

    try:
        success, error = await plugin_manager_pm.lifecycle.load(
            specified_dir_name=plugin_name
        )
        snapshots = plugin_manager_pm.extensions.registry.snapshots()
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)

    assert success is False
    assert "initialize failed" in str(error)
    assert snapshots == ()


@pytest.mark.asyncio
async def test_plugin_constructor_cannot_register_dashboard_action(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "dashboard_constructor_plugin"
    module_path = f"data.plugins.{plugin_name}.main"
    plugin_path = Path(plugin_manager_pm.packages.store_path) / plugin_name
    plugin_path.mkdir()
    _write_dashboard_extension_metadata(plugin_path, plugin_name)

    class DashboardPlugin:
        def __init__(self, context):
            context.dashboard_extensions.for_plugin(self)

    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "discover_modules",
        lambda: [{"pname": plugin_name, "module": "main"}],
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "import_with_dependency_recovery",
        AsyncMock(return_value=ModuleType(module_path)),
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle._preferences,
        "global_get",
        AsyncMock(side_effect=lambda _key, default=None: default),
    )
    monkeypatch.setattr(loader_module, "sync_command_configs", AsyncMock())
    _mock_star_declaration(monkeypatch, module_path, DashboardPlugin)

    try:
        success, error = await plugin_manager_pm.lifecycle.load(
            specified_dir_name=plugin_name
        )
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)

    assert success is False
    assert "during initialize" in str(error)
    assert plugin_manager_pm.extensions.registry.snapshots() == ()


@pytest.mark.asyncio
async def test_install_validates_dashboard_manifest_before_dependencies(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
):
    plugin_name = "invalid_dashboard_install"
    plugin_path = Path(plugin_manager_pm.packages.store_path) / plugin_name
    ensure_requirements = AsyncMock()

    async def mock_install(_repo_url, _proxy, download_url="", *, target_dir=None):
        dest = Path(target_dir) if target_dir is not None else plugin_path
        dest.mkdir()
        _write_dashboard_extension_metadata(dest, plugin_name)
        metadata_path = dest / "metadata.yaml"
        metadata = yaml.safe_load(metadata_path.read_text(encoding="utf-8"))
        metadata["dashboard"]["pages"][0]["module"] = "../outside.js"
        metadata_path.write_text(
            yaml.safe_dump(metadata, sort_keys=False),
            encoding="utf-8",
        )
        return str(dest)

    monkeypatch.setattr(
        plugin_manager_pm.packages._updator,
        "parse_github_url",
        lambda _url: ("owner", plugin_name, ""),
    )
    monkeypatch.setattr(
        plugin_manager_pm.packages._updator,
        "format_name",
        lambda name: name,
    )
    monkeypatch.setattr(plugin_manager_pm.packages._updator, "install", mock_install)
    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "ensure_requirements",
        ensure_requirements,
    )

    with pytest.raises(
        Exception, match="Invalid asset path segment|escapes plugin root"
    ):
        await plugin_manager_pm.lifecycle.install_plugin(
            "https://example.invalid/plugin.git"
        )

    ensure_requirements.assert_not_awaited()


def test_confine_path_rejects_escape_and_keeps_store_children(tmp_path: Path):
    root = tmp_path / "plugins"
    root.mkdir()
    inner = root / "demo"
    inner.mkdir()

    assert PluginPackageInstaller._confine_path(inner, root) == os.path.normpath(
        str(inner)
    )
    assert PluginPackageInstaller._join_under_root(
        str(root), "demo"
    ) == os.path.normpath(str(inner))
    with pytest.raises(Exception, match="插件路径不合法"):
        PluginPackageInstaller._confine_path(root / ".." / "outside", root)
    with pytest.raises(Exception, match="插件路径不合法"):
        PluginPackageInstaller._confine_path(tmp_path / "outside", root)
    with pytest.raises(Exception, match="插件路径不合法"):
        PluginPackageInstaller._join_under_root(str(root), "..", "outside")
    with pytest.raises(Exception, match="插件路径不合法"):
        PluginPackageInstaller._join_under_root(str(root), "..", f"{root.name}-evil")


def test_log_token_strips_line_breaks():
    assert PluginPackageInstaller._log_token("a\r\nb") == "ab"


def test_get_modules_ignores_directory_name_entrypoint(tmp_path: Path):
    plugin_root = tmp_path / "plugins"
    plugin_dir = plugin_root / "legacy_plugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "legacy_plugin.py").write_text("VALUE = 1\n", encoding="utf-8")

    assert PluginRuntimeLoader.get_modules(str(plugin_root)) == []


def test_loaded_metadata_can_copy_i18n_into_existing_star_metadata(tmp_path: Path):
    plugin_path = tmp_path / "helloworld"
    _write_local_test_plugin(plugin_path, TEST_PLUGIN_REPO)
    i18n_path = plugin_path / ".astrbot-plugin" / "i18n"
    i18n_path.mkdir(parents=True)
    (i18n_path / "zh-CN.json").write_text(
        json.dumps({"metadata": {"desc": "中文描述"}}, ensure_ascii=False),
        encoding="utf-8",
    )

    existing_metadata = StarMetadata(name="old")
    loaded_metadata = PluginRuntimeLoader.load_metadata(str(plugin_path))

    assert loaded_metadata is not None
    existing_metadata.i18n = loaded_metadata.i18n
    assert existing_metadata.i18n == {"zh-CN": {"metadata": {"desc": "中文描述"}}}


def _clear_module_cache():
    """Clear test-specific modules from sys.modules to allow reloading."""
    import sys

    to_del = [
        m
        for m in sys.modules
        if m.startswith("data.plugins.helloworld")
        or m.startswith("data.plugins.broken_plugin")
    ]
    for m in to_del:
        del sys.modules[m]


def _clear_plugin_runtime_state(catalogs: RuntimeCatalogs) -> None:
    """Clear registrations owned by one test runtime."""
    catalogs.handlers.clear()
    catalogs.tools.func_list.clear()
    catalogs.plugins.clear()


def _mock_star_declaration(
    monkeypatch: pytest.MonkeyPatch,
    module_path: str,
    star_cls_type: type,
) -> None:
    """Make an imported test module expose one static Star declaration."""
    declaration = StarDeclaration(
        star_cls_type=cast(Any, star_cls_type),
        module_path=module_path,
    )
    monkeypatch.setattr(
        loader_module,
        "collect_star_declaration",
        lambda _module: declaration,
    )


def test_bind_plugin_handlers_is_idempotent(
    plugin_manager_pm: PluginManager,
) -> None:
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    module_path = "data.plugins.test_plugin.main"
    plugin_instance = object()
    metadata = StarMetadata(
        name="test_plugin",
        module_path=module_path,
        star_cls=cast(Any, plugin_instance),
    )

    async def raw_event_handler(plugin, event):
        return plugin, event

    async def raw_tool_handler(plugin, query):
        return plugin, query

    raw_event_handler.__module__ = module_path
    raw_tool_handler.__module__ = module_path
    event_handler = StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name=f"{module_path}.raw_event_handler",
        handler_name="raw_event_handler",
        handler_module_path=module_path,
        handler=raw_event_handler,
        event_filters=[],
    )
    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(metadata)
    plugin_manager_pm.catalog.runtime_catalogs.handlers.append(event_handler)

    tool = FunctionTool(
        name="test_plugin_tool",
        description="test tool",
        parameters={"type": "object", "properties": {}},
        handler=raw_tool_handler,
        handler_module_path=module_path,
    )
    plugin_manager_pm.catalog.runtime_catalogs.tools.func_list = [tool]

    try:
        plugin_manager_pm.loader.bind_handlers(metadata, [])
        plugin_manager_pm.loader.bind_handlers(metadata, [])

        assert isinstance(event_handler.handler, functools.partial)
        assert event_handler.handler.func is raw_event_handler
        assert event_handler.handler.args == (plugin_instance,)
        assert isinstance(tool.handler, functools.partial)
        assert tool.handler.func is raw_tool_handler
        assert tool.handler.args == (plugin_instance,)

        metadata.star_cls = None
        plugin_manager_pm.loader.bind_handlers(metadata, [])
        assert event_handler.handler is raw_event_handler
        assert tool.handler is raw_tool_handler
        assert tool.active is False
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


def _build_load_mock(events):
    async def mock_load(
        specified_dir_name=None, ignore_version_check=False, *, specified_reserved=None
    ):
        del ignore_version_check, specified_reserved
        events.append(("load", specified_dir_name or TEST_PLUGIN_DIR))
        return True, ""

    return mock_load


def _build_reload_mock(events):
    async def mock_reload(specified_dir_name=None):
        events.append(("reload", specified_dir_name or TEST_PLUGIN_DIR))
        return True, ""

    return mock_reload


def _build_dependency_install_mock(
    events,
    fail: bool,
    *,
    capture_content: bool = False,
):
    async def mock_install_requirements(
        *,
        requirements_path: str | None = None,
        package_name: str | None = None,
        **kwargs,
    ):
        del kwargs
        if requirements_path:
            path = Path(requirements_path)
            event = ("deps", str(path))
            if capture_content:
                event = (*event, path.read_text(encoding="utf-8"))
            events.append(event)
        if package_name:
            events.append(("deps_pkg", package_name))
        if fail:
            raise Exception("pip failed")

    return mock_install_requirements


def _mock_missing_requirements(monkeypatch, missing: set[str]):
    _mock_missing_requirements_plan(monkeypatch, missing, sorted(missing))


def _mock_missing_requirements_plan(
    monkeypatch,
    missing_names,
    install_lines,
    *,
    version_mismatch_names=(),
    fallback_reason: str | None = None,
):
    monkeypatch.setattr(
        runtime_common_module,
        "plan_missing_requirements_install",
        lambda requirements_path: MissingRequirementsPlan(
            missing_names=frozenset(missing_names),
            version_mismatch_names=frozenset(version_mismatch_names),
            install_lines=tuple(install_lines),
            fallback_reason=fallback_reason,
        ),
    )


def _mock_precheck_fails(monkeypatch):
    monkeypatch.setattr(
        runtime_common_module,
        "plan_missing_requirements_install",
        lambda requirements_path: None,
    )


def _assert_dependency_install_event_matches(
    event,
    *,
    expected_original_path: Path,
    expected_content: str | None = None,
    expect_filtered_tempfile: bool | None = None,
):
    assert event[0] == "deps"
    used_path = Path(event[1])
    should_be_filtered = expected_content is not None
    if expect_filtered_tempfile is not None:
        should_be_filtered = expect_filtered_tempfile

    if not should_be_filtered:
        assert used_path == expected_original_path
    else:
        assert used_path != expected_original_path
        assert used_path.name.endswith("_plugin_requirements.txt")
    if expected_content is not None:
        if len(event) >= 3:
            assert event[2] == expected_content


# --- Fixtures ---


@pytest_asyncio.fixture
async def plugin_manager_pm(tmp_path, monkeypatch):
    """Provides a fully isolated PluginManager instance for testing."""
    # Clear module cache before setup to ensure isolation
    _clear_module_cache()

    runtime_root = tmp_path / "astrbot_root"
    plugin_dir = runtime_root / "data" / "plugins"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    plugin_config_dir = runtime_root / "data" / "config"
    plugin_config_dir.mkdir(parents=True, exist_ok=True)
    (runtime_root / "astrbot" / "builtin_stars").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        star_manager_module,
        "get_astrbot_plugin_path",
        lambda: str(plugin_dir),
    )
    monkeypatch.setattr(
        star_manager_module,
        "get_astrbot_config_path",
        lambda: str(plugin_config_dir),
    )
    monkeypatch.setattr(
        star_manager_module,
        "get_astrbot_path",
        lambda: str(runtime_root),
    )

    class MockContext:
        def __init__(self, catalogs: RuntimeCatalogs):
            self.catalogs = catalogs
            self._db = MagicMock()
            self._db.get_command_configs = AsyncMock(return_value=[])
            self.database = self._db
            self._config = {}
            self.provider_manager = MagicMock()
            self.preferences = MagicMock()
            self.astrbot_config_mgr = MagicMock()
            self.conversation_manager = MagicMock()
            self.prompt_manager = MagicMock()
            self.cron_manager = MagicMock()
            self.kb_manager = MagicMock()
            self.html_renderer = MagicMock()
            self.file_token_service = MagicMock()
            self.metrics = SimpleNamespace(record_platform_event=AsyncMock())
            self.demo_mode = False
            self.dashboard_extension_registry = DashboardExtensionRegistry()
            self.dashboard_extensions = DashboardExtensionAccess(
                self.dashboard_extension_registry,
            )
            self._platform_manager = MagicMock()
            self.session_bridge_manager = MagicMock()
            self._platform_manager.refresh_registered_commands = AsyncMock()

        def get_all_stars(self):
            return list(self.catalogs.plugins)

        def get_registered_star(self, name):
            return self.catalogs.plugins.get_by_name(name)

        async def refresh_platform_commands(self):
            await self._platform_manager.refresh_registered_commands()

    catalogs = RuntimeCatalogs()
    mock_context = MockContext(catalogs)
    mock_config = {}
    pm = PluginManager(
        cast(Any, mock_context),
        cast(Any, mock_config),
        AsyncMock(),
        MagicMock(),
        catalogs,
    )
    try:
        yield pm
    finally:
        await cancel_tracked_tasks(pm.lifecycle._background_tasks)


def test_plugin_manager_atomically_replaces_owned_command_catalog(
    plugin_manager_pm: PluginManager,
):
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    module_path = "plugin.catalog_demo"
    plugin = StarMetadata(
        name="catalog_demo",
        module_path=module_path,
        activated=True,
    )
    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(plugin)

    async def handler(self, event, value: str) -> None: ...

    metadata = StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name="plugin.catalog_demo_handler",
        handler_name="handler",
        handler_module_path=module_path,
        handler=handler,
        event_filters=[],
    )
    command_filter = CommandFilter("demo")
    command_filter.init_handler_md(metadata)
    metadata.event_filters.append(command_filter)
    plugin_manager_pm.catalog.runtime_catalogs.handlers.append(metadata)

    try:
        store = plugin_manager_pm.catalog.get_command_catalog("default", None)
        first_snapshot = store.snapshot
        assert CommandEngine(first_snapshot).resolve("demo value").invocation.argv == (
            "value",
        )

        command_filter.command_name = "renamed"
        command_filter._cmpl_cmd_names = None
        plugin_manager_pm.catalog.refresh_command_catalogs()

        assert plugin_manager_pm.catalog.get_command_catalog("default", None) is store
        assert store.snapshot is not first_snapshot
        assert (
            CommandEngine(store.snapshot).resolve("demo value").resolution.kind
            is CommandResolutionKind.UNKNOWN_ROOT
        )
        assert CommandEngine(store.snapshot).resolve(
            "renamed value"
        ).invocation.argv == ("value",)

        plugin_manager_pm.catalog.refresh_command_catalog_scope(
            "deferred",
            ["catalog_demo"],
        )
        deferred_store = plugin_manager_pm.catalog.get_command_catalog(
            "deferred",
            ["catalog_demo"],
        )
        assert CommandEngine(deferred_store.snapshot).resolve(
            "renamed value"
        ).invocation.argv == ("value",)
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


def test_plugin_manager_runtime_catalogs_are_isolated(
    plugin_manager_pm: PluginManager,
) -> None:
    """Registrations from one PluginManager runtime never leak into another."""
    catalogs = plugin_manager_pm.catalog.runtime_catalogs
    other_catalogs = RuntimeCatalogs()
    _clear_plugin_runtime_state(catalogs)
    try:
        module_path = "data.plugins.isolated.main"
        plugin = StarMetadata(name="isolated", module_path=module_path)
        other_plugin = StarMetadata(name="isolated", module_path=module_path)
        catalogs.plugins.publish(plugin)
        other_catalogs.plugins.publish(other_plugin)

        async def handler(*_args):
            return None

        handler_metadata = StarHandlerMetadata(
            event_type=EventType.AdapterMessageEvent,
            handler_full_name=f"{module_path}.handler",
            handler_name="handler",
            handler_module_path=module_path,
            handler=handler,
            event_filters=[],
        )
        other_handler_metadata = StarHandlerMetadata(
            event_type=EventType.AdapterMessageEvent,
            handler_full_name=f"{module_path}.other_handler",
            handler_name="other_handler",
            handler_module_path=module_path,
            handler=handler,
            event_filters=[],
        )
        catalogs.handlers.append(handler_metadata)
        other_catalogs.handlers.append(other_handler_metadata)
        tool = FunctionTool(
            name="isolated_tool",
            description="test tool",
            parameters={"type": "object", "properties": {}},
            handler_module_path=f"{module_path}.tools.search",
        )
        other_tool = FunctionTool(
            name="other_isolated_tool",
            description="test tool",
            parameters={"type": "object", "properties": {}},
            handler_module_path=f"{module_path}.tools.search",
        )
        catalogs.tools.func_list.append(tool)
        other_catalogs.tools.func_list.append(other_tool)

        _clear_plugin_runtime_state(catalogs)

        assert other_catalogs.plugins.get_by_module(module_path) is other_plugin
        assert list(other_catalogs.handlers) == [other_handler_metadata]
        assert other_catalogs.tools.func_list == [other_tool]
    finally:
        _clear_plugin_runtime_state(catalogs)
        _clear_plugin_runtime_state(other_catalogs)


@pytest.fixture
def local_updator(plugin_manager_pm):
    """Helper to setup a local plugin directory simulating a download."""
    path = Path(plugin_manager_pm.packages.store_path) / TEST_PLUGIN_DIR
    _write_local_test_plugin(path, TEST_PLUGIN_REPO)
    return path


# --- Tests ---


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency_install_fails", [False, True])
async def test_install_plugin_dependency_install_flow(
    plugin_manager_pm: PluginManager, monkeypatch, dependency_install_fails: bool
):
    plugin_path = Path(plugin_manager_pm.packages.store_path) / TEST_PLUGIN_DIR
    events = []
    _mock_missing_requirements(monkeypatch, {"networkx"})

    async def mock_install(
        repo_url: str, proxy="", download_url="", *, target_dir=None
    ):
        assert repo_url == TEST_PLUGIN_REPO
        dest = Path(target_dir) if target_dir is not None else plugin_path
        _write_local_test_plugin(dest, repo_url)
        _write_requirements(dest)
        return str(dest)

    monkeypatch.setattr(plugin_manager_pm.packages._updator, "install", mock_install)
    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        _build_dependency_install_mock(events, dependency_install_fails),
    )

    def mock_load_and_register(*args, **kwargs):
        plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
            cast(StarMetadata, MockStar())
        )
        return _build_load_mock(events)(*args, **kwargs)

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "_load_unlocked", mock_load_and_register
    )

    if dependency_install_fails:
        with pytest.raises(PluginDependencyInstallError, match="pip failed"):
            await plugin_manager_pm.lifecycle.install_plugin(TEST_PLUGIN_REPO)
        assert len(events) == 1
        _assert_dependency_install_event_matches(
            events[0],
            expected_original_path=plugin_path / "requirements.txt",
            expected_content="networkx\n",
        )
    else:
        await plugin_manager_pm.lifecycle.install_plugin(TEST_PLUGIN_REPO)
        assert len(events) == 2
        _assert_dependency_install_event_matches(
            events[0],
            expected_original_path=plugin_path / "requirements.txt",
            expected_content="networkx\n",
        )
        assert events[1] == ("load", TEST_PLUGIN_DIR)


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency_install_fails", [False, True])
async def test_install_plugin_from_file_dependency_install_flow(
    plugin_manager_pm: PluginManager,
    monkeypatch,
    tmp_path,
    dependency_install_fails: bool,
):
    zip_file_path = tmp_path / f"{TEST_PLUGIN_DIR}.zip"
    _write_plugin_archive(zip_file_path, include_requirements=True)
    events = []
    _mock_missing_requirements(monkeypatch, {"networkx"})

    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        _build_dependency_install_mock(events, dependency_install_fails),
    )

    def mock_load_and_register(*args, **kwargs):
        plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
            cast(StarMetadata, MockStar())
        )
        return _build_load_mock(events)(*args, **kwargs)

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "_load_unlocked", mock_load_and_register
    )

    if dependency_install_fails:
        with pytest.raises(PluginDependencyInstallError, match="pip failed"):
            await plugin_manager_pm.lifecycle.install_plugin_from_file(
                str(zip_file_path)
            )
        assert any(e[0] == "deps" for e in events)
    else:
        await plugin_manager_pm.lifecycle.install_plugin_from_file(str(zip_file_path))
        assert any(e[0] == "deps" for e in events)
        assert ("load", TEST_PLUGIN_DIR) in events


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["upload", "archive_url"])
async def test_incompatible_first_install_leaves_no_plugin_or_dependencies(
    plugin_manager_pm: PluginManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
):
    source_dir = tmp_path / "incompatible_source"
    source_dir.mkdir()
    (source_dir / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": TEST_PLUGIN_NAME,
                "author": "Test",
                "desc": "Test plugin",
                "version": "1.0.0",
                "astrbot_version": ">=999.0",
            }
        ),
        encoding="utf-8",
    )
    zip_path = tmp_path / "incompatible.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        for path in source_dir.iterdir():
            archive.write(path, path.name)

    async def download_file(url, path, **_kwargs):
        Path(path).write_bytes(zip_path.read_bytes())

    requirements = AsyncMock()
    load = AsyncMock()
    monkeypatch.setattr(plugin_manager_pm.packages, "ensure_requirements", requirements)
    monkeypatch.setattr(plugin_manager_pm.lifecycle, "_load_unlocked", load)
    monkeypatch.setattr(
        plugin_manager_pm.packages._updator, "_download_file", download_file
    )

    with pytest.raises(PluginVersionUnsupportedError, match=">=999.0"):
        if source == "upload":
            await plugin_manager_pm.lifecycle.install_plugin_from_file(str(zip_path))
        else:
            await plugin_manager_pm.lifecycle.install_plugin(
                TEST_PLUGIN_REPO,
                download_url="https://cdn.example/plugin.zip",
            )

    requirements.assert_not_awaited()
    load.assert_not_awaited()
    assert not (Path(plugin_manager_pm.packages.store_path) / TEST_PLUGIN_DIR).exists()
    assert plugin_manager_pm.loader._failed_plugins == {}


@pytest.mark.asyncio
async def test_install_plugin_from_file_conflict_keeps_failed_plugins_clean(
    plugin_manager_pm: PluginManager,
    local_updator: Path,
    monkeypatch,
    tmp_path: Path,
):
    zip_file_path = tmp_path / "plugin_upload_helloworld_v2.zip"
    _write_plugin_archive(zip_file_path, version="2.0.0")
    plugin_store_path = Path(plugin_manager_pm.packages.store_path)
    existing_upload_dirs = set(plugin_store_path.glob("plugin_upload_*"))

    assert local_updator.is_dir()
    metadata_path = local_updator / "metadata.yaml"
    metadata = yaml.safe_load(metadata_path.read_text(encoding="utf-8"))
    metadata["name"] = "another_plugin"
    metadata_path.write_text(yaml.safe_dump(metadata), encoding="utf-8")

    with pytest.raises(Exception, match=f"安装失败：目录 {TEST_PLUGIN_DIR} 已存在。"):
        await plugin_manager_pm.lifecycle.install_plugin_from_file(str(zip_file_path))

    new_upload_dirs = [
        upload_dir
        for upload_dir in plugin_store_path.glob("plugin_upload_*")
        if upload_dir not in existing_upload_dirs
    ]
    assert plugin_manager_pm.loader._failed_plugins == {}
    assert new_upload_dirs == []
    assert yaml.safe_load(metadata_path.read_text(encoding="utf-8")) == metadata


@pytest.mark.asyncio
async def test_install_plugin_from_file_rejects_package_without_main_module(
    plugin_manager_pm: PluginManager,
    tmp_path: Path,
):
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "missing_main"
    source_dir = tmp_path / "missing_main_source"
    source_dir.mkdir()
    metadata_path = source_dir / "metadata.yaml"
    metadata_path.write_text(
        yaml.safe_dump(
            {
                "name": plugin_name,
                "author": "AstrBot Team",
                "desc": "Missing main module",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    zip_path = tmp_path / "missing_main.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.write(metadata_path, metadata_path.name)
    _write_healthy_plugin(
        Path(plugin_manager_pm.loader._plugin_store_path) / "healthy_sibling",
        "healthy_sibling",
    )
    _write_healthy_plugin(
        Path(plugin_manager_pm.loader._reserved_plugin_path) / "healthy_builtin",
        "healthy_builtin",
    )

    try:
        with pytest.raises(
            Exception,
            match=f"No entry module found for plugin {plugin_name}",
        ):
            await plugin_manager_pm.lifecycle.install_plugin_from_file(str(zip_path))
        assert (
            plugin_manager_pm.catalog.runtime_catalogs.plugins.get_by_name(plugin_name)
            is None
        )
        assert plugin_name in plugin_manager_pm.loader._failed_plugins
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_install_plugin_from_file_updates_existing_plugin(
    plugin_manager_pm: PluginManager,
    local_updator: Path,
    monkeypatch,
    tmp_path: Path,
):
    zip_file_path = tmp_path / "plugin_upload_helloworld_v2.zip"
    _write_plugin_archive(zip_file_path, version="2.0.0")
    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
        cast(StarMetadata, MockStar())
    )
    (local_updator / "obsolete.py").write_text("old code", encoding="utf-8")

    monkeypatch.setattr(plugin_manager_pm.lifecycle, "terminate_plugin", AsyncMock())
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_reload_unlocked",
        AsyncMock(return_value=(True, None)),
    )

    result = await plugin_manager_pm.lifecycle.install_plugin_from_file(
        str(zip_file_path)
    )

    assert result is not None
    assert result["name"] == TEST_PLUGIN_NAME
    assert not (local_updator / "obsolete.py").exists()
    metadata = yaml.safe_load((local_updator / "metadata.yaml").read_text())
    assert metadata["version"] == "2.0.0"
    assert not zip_file_path.exists()


@pytest.mark.asyncio
async def test_install_plugin_from_file_allows_case_only_rename(
    plugin_manager_pm: PluginManager,
    local_updator: Path,
    monkeypatch,
    tmp_path: Path,
):
    source_dir = tmp_path / "case_rename_source"
    source_dir.mkdir()
    (source_dir / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "HelloWorld",
                "repo": TEST_PLUGIN_REPO,
                "version": "2.0.0",
                "author": "AstrBot Team",
                "desc": "Renamed plugin",
            }
        ),
        encoding="utf-8",
    )
    (source_dir / "main.py").write_text(
        "from astrbot.api.star import Star\nclass Renamed(Star): pass\n",
        encoding="utf-8",
    )
    zip_file_path = tmp_path / "case_rename.zip"
    with zipfile.ZipFile(zip_file_path, "w") as archive:
        for path in source_dir.iterdir():
            archive.write(path, path.name)

    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
        cast(StarMetadata, MockStar())
    )
    terminate_plugin = AsyncMock()

    class RenamedStar(MockStar):
        def __init__(self):
            super().__init__()
            self.name = "HelloWorld"
            self.root_dir_name = "HelloWorld"
            self.module_path = "data.plugins.HelloWorld.main"

    async def load_plugin(**kwargs):
        plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
            cast(StarMetadata, RenamedStar())
        )
        return True, None

    load_plugin_mock = AsyncMock(side_effect=load_plugin)
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "terminate_plugin", terminate_plugin
    )
    monkeypatch.setattr(plugin_manager_pm.lifecycle, "_load_unlocked", load_plugin_mock)

    result = await plugin_manager_pm.lifecycle.install_plugin_from_file(
        str(zip_file_path)
    )

    store_path = Path(plugin_manager_pm.packages.store_path)
    renamed_dir = store_path / "HelloWorld"
    assert result is not None
    assert result["name"] == "HelloWorld"
    assert renamed_dir.is_dir()
    assert sorted(entry.name for entry in store_path.iterdir()) == ["HelloWorld"]
    assert yaml.safe_load((renamed_dir / "metadata.yaml").read_text())["version"] == (
        "2.0.0"
    )
    terminate_plugin.assert_awaited_once()
    load_plugin_mock.assert_awaited_once_with(
        specified_dir_name="HelloWorld",
        ignore_version_check=False,
        live_import_deferred=False,
    )


@pytest.mark.asyncio
async def test_case_only_rename_migrates_and_restores_plugin_state(
    tmp_path: Path,
) -> None:
    class MemoryPreferences:
        def __init__(self, values: dict[str, Any]):
            self.values = values

        async def global_get(self, key: str, default: Any = None) -> Any:
            return self.values.get(key, default)

        async def global_put(self, key: str, value: Any) -> None:
            self.values[key] = value

    class MemoryCommandStore:
        def __init__(self) -> None:
            self.configs: list[SimpleNamespace] = []
            self.conflicts: list[SimpleNamespace] = []
            self._next_id = 2

        async def get_command_configs(self) -> list[SimpleNamespace]:
            return list(self.configs)

        async def upsert_command_config(
            self,
            handler_full_name: str,
            plugin_name: str,
            module_path: str,
            original_command: str,
            **kwargs: Any,
        ) -> SimpleNamespace:
            record = next(
                (
                    item
                    for item in self.configs
                    if item.handler_full_name == handler_full_name
                ),
                None,
            )
            previous_handler = kwargs.get("previous_handler_full_name")
            if record is None and previous_handler:
                record = next(
                    (
                        item
                        for item in self.configs
                        if item.handler_full_name == previous_handler
                    ),
                    None,
                )
            if record is None:
                record = SimpleNamespace(handler_full_name=handler_full_name)
                self.configs.append(record)
            record.handler_full_name = handler_full_name
            record.plugin_name = plugin_name
            record.module_path = module_path
            record.original_command = original_command
            record.command_id = kwargs.get("command_id") or ""
            for name in (
                "resolved_command",
                "enabled",
                "conflict_key",
                "resolution_strategy",
                "note",
                "extra_data",
                "auto_managed",
            ):
                setattr(record, name, kwargs.get(name))
            return record

        async def delete_command_config(self, handler_full_name: str) -> None:
            self.configs = [
                item
                for item in self.configs
                if item.handler_full_name != handler_full_name
            ]

        async def list_command_conflicts(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(**vars(item)) for item in self.conflicts]

        async def upsert_command_conflict(
            self,
            conflict_key: str,
            handler_full_name: str,
            plugin_name: str,
            **kwargs: Any,
        ) -> SimpleNamespace:
            config_id = kwargs.get("config_id") or ""
            command_id = kwargs.get("command_id") or ""
            record = next(
                (
                    item
                    for item in self.conflicts
                    if item.config_id == config_id
                    and item.conflict_key == conflict_key
                    and item.command_id == command_id
                ),
                None,
            )
            if record is None:
                record = SimpleNamespace(id=self._next_id, conflict_key=conflict_key)
                self._next_id += 1
                self.conflicts.append(record)
            record.handler_full_name = handler_full_name
            record.plugin_name = plugin_name
            record.config_id = config_id
            record.command_id = command_id
            for name in (
                "status",
                "resolution",
                "resolved_command",
                "note",
                "extra_data",
                "auto_generated",
            ):
                setattr(record, name, kwargs.get(name))
            return record

        async def update_command_conflict(
            self,
            conflict_id: int,
            *,
            handler_full_name: str,
            plugin_name: str,
            command_id: str,
        ) -> SimpleNamespace | None:
            record = next(
                (item for item in self.conflicts if item.id == conflict_id),
                None,
            )
            if record is None:
                return None
            record.handler_full_name = handler_full_name
            record.plugin_name = plugin_name
            record.command_id = command_id
            return record

        async def delete_command_conflicts(self, ids: list[int]) -> None:
            self.conflicts = [item for item in self.conflicts if item.id not in ids]

    data_root = tmp_path / "data"
    store_path = data_root / "plugins"
    config_path = data_root / "config"
    store_path.mkdir(parents=True)
    config_path.mkdir(parents=True)
    (config_path / "OldName_config.json").write_text("{}", encoding="utf-8")
    (data_root / "plugin_data" / "OldName").mkdir(parents=True)

    preferences = MemoryPreferences(
        {
            "inactivated_plugins": ["data.plugins.OldName.main"],
            "alter_cmd": {
                "OldName": {
                    "OldName:ping": {"permission_action": "plugin.ping"},
                    "shared": {"enabled": False},
                },
            },
            "tool_parallel_execution": {
                "enabled": True,
                "allowed_tool_ids": [
                    "plugin:data.plugins.OldName.main:lookup",
                    "plugin:data.plugins.OldName:direct",
                    "plugin:data.plugins.Other.main:lookup",
                    "builtin:tests.tools.Lookup:lookup",
                ],
                "max_calls": 4,
            },
        }
    )
    database = MemoryCommandStore()
    database.configs.append(
        SimpleNamespace(
            handler_full_name="data.plugins.OldName.main_ping",
            command_id="OldName:ping",
            plugin_name="OldName",
            module_path="data.plugins.OldName.main",
            original_command="ping",
            resolved_command="ping",
            enabled=True,
            conflict_key="ping",
            resolution_strategy=None,
            note=None,
            extra_data=None,
            auto_managed=False,
        )
    )
    database.conflicts.append(
        SimpleNamespace(
            id=1,
            config_id="",
            conflict_key="ping",
            handler_full_name="data.plugins.OldName.main_ping",
            command_id="",
            plugin_name="OldName",
            status="pending",
            resolution=None,
            resolved_command=None,
            note=None,
            extra_data=None,
            auto_generated=False,
        )
    )
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(database=database),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, preferences),
        plugin_store_path=str(store_path),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    undo = await lifecycle._begin_rename(old, new)

    assert preferences.values["inactivated_plugins"] == ["data.plugins.oldname.main"]
    assert preferences.values["alter_cmd"] == {
        "oldname": {
            "oldname:ping": {"permission_action": "plugin.ping"},
            "shared": {"enabled": False},
        }
    }
    assert (config_path / "oldname_config.json").is_file()
    assert [entry.name for entry in config_path.iterdir()] == ["oldname_config.json"]
    assert (data_root / "plugin_data" / "oldname").is_dir()
    assert [entry.name for entry in (data_root / "plugin_data").iterdir()] == [
        "oldname"
    ]
    assert [item.handler_full_name for item in database.configs] == [
        "data.plugins.oldname.main_ping"
    ]
    assert database.configs[0].plugin_name == "oldname"
    assert database.configs[0].command_id == "oldname:ping"
    assert [item.handler_full_name for item in database.conflicts] == [
        "data.plugins.oldname.main_ping"
    ]
    assert database.conflicts[0].plugin_name == "oldname"
    assert preferences.values["tool_parallel_execution"] == {
        "enabled": True,
        "allowed_tool_ids": [
            "plugin:data.plugins.oldname.main:lookup",
            "plugin:data.plugins.oldname:direct",
            "plugin:data.plugins.Other.main:lookup",
            "builtin:tests.tools.Lookup:lookup",
        ],
        "max_calls": 4,
    }

    await undo()

    assert preferences.values["inactivated_plugins"] == ["data.plugins.OldName.main"]
    assert preferences.values["alter_cmd"] == {
        "OldName": {
            "OldName:ping": {"permission_action": "plugin.ping"},
            "shared": {"enabled": False},
        }
    }
    assert preferences.values["tool_parallel_execution"] == {
        "enabled": True,
        "allowed_tool_ids": [
            "plugin:data.plugins.OldName.main:lookup",
            "plugin:data.plugins.OldName:direct",
            "plugin:data.plugins.Other.main:lookup",
            "builtin:tests.tools.Lookup:lookup",
        ],
        "max_calls": 4,
    }
    assert (config_path / "OldName_config.json").is_file()
    assert [entry.name for entry in config_path.iterdir()] == ["OldName_config.json"]
    assert (data_root / "plugin_data" / "OldName").is_dir()
    assert [entry.name for entry in (data_root / "plugin_data").iterdir()] == [
        "OldName"
    ]
    assert [item.handler_full_name for item in database.configs] == [
        "data.plugins.OldName.main_ping"
    ]
    assert database.configs[0].plugin_name == "OldName"
    assert database.configs[0].command_id == "OldName:ping"
    assert [item.handler_full_name for item in database.conflicts] == [
        "data.plugins.OldName.main_ping"
    ]
    assert database.conflicts[0].plugin_name == "OldName"


@pytest.mark.asyncio
async def test_casefold_rename_migrates_plugin_identity_state(
    tmp_path: Path,
    temp_db,
) -> None:
    from sqlmodel import select

    class MemoryPreferences:
        def __init__(self) -> None:
            self.values: dict[str, Any] = {
                "tool_parallel_execution": {
                    "enabled": True,
                    "allowed_tool_ids": [
                        "plugin:data.plugins.Straße.main:lookup",
                        "plugin:data.plugins.Other.main:lookup",
                    ],
                },
                "alter_cmd": {
                    "Straße": {
                        "Straße:ping": {
                            "permission_action": "plugin:astrbot/straße:lookup",
                            "enabled": True,
                        }
                    }
                },
            }
            self.scoped: dict[tuple[str, str, str], Any] = {
                ("plugin", "astrbot/straße", "counter"): {"val": 2},
                ("plugin", "astrbot/straße", "nested"): {"val": {"ok": True}},
                ("plugin", "astrbot/strasse", "keep"): {"val": "destination"},
                ("global", "global", "ignored"): {"val": 1},
            }

        async def global_get(self, key: str, default: Any = None) -> Any:
            return copy.deepcopy(self.values.get(key, default))

        async def global_put(self, key: str, value: Any) -> None:
            self.values[key] = copy.deepcopy(value)

        async def range_get_async(
            self,
            scope: str,
            scope_id: str | None = None,
            key: str | None = None,
        ) -> list[Any]:
            return [
                SimpleNamespace(
                    scope=row_scope,
                    scope_id=row_scope_id,
                    key=row_key,
                    value=copy.deepcopy(value),
                )
                for (row_scope, row_scope_id, row_key), value in self.scoped.items()
                if row_scope == scope
                and (scope_id is None or row_scope_id == scope_id)
                and (key is None or row_key == key)
            ]

        async def put_async(
            self,
            scope: str,
            scope_id: str,
            key: str,
            value: Any,
        ) -> None:
            self.scoped[(scope, scope_id, key)] = {"val": copy.deepcopy(value)}

        async def clear_async(self, scope: str, scope_id: str) -> None:
            for scoped_key in [
                item for item in self.scoped if item[0] == scope and item[1] == scope_id
            ]:
                del self.scoped[scoped_key]

    async with temp_db.write_transaction() as session:
        session.add(
            AuthPolicyOverride(
                action="plugin:astrbot/straße:lookup",
                resource_type="session",
                allowed_roles=["member"],
            )
        )
        session.add(
            AuthPolicyOverride(
                action="plugin:astrbot/strasse:other",
                resource_type="session",
                allowed_roles=["member"],
            )
        )
        session.add(
            AuthCapability(
                subject_id="api-key:key-1",
                action="plugin:astrbot/straße:lookup",
                resource_type="session",
                resource_id="session:v1",
                config_id="default",
            )
        )
    preferences = MemoryPreferences()
    config_path = tmp_path / "config"
    config_path.mkdir()
    store_path = tmp_path / "plugins"
    store_path.mkdir()
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(database=temp_db),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, preferences),
        plugin_store_path=str(store_path),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="Straße",
        author="AstrBot",
        root_dir_name="Straße",
        module_path="data.plugins.Straße.main",
    )
    new = StarMetadata(
        name="STRASSE",
        author="AstrBot",
        root_dir_name="STRASSE",
        module_path="data.plugins.STRASSE.main",
    )

    async def _actions() -> tuple[list[str], list[str]]:
        async with temp_db.get_db() as session:
            override_actions = sorted(
                row.action
                for row in (await session.execute(select(AuthPolicyOverride)))
                .scalars()
                .all()
            )
            capability_actions = sorted(
                row.action
                for row in (await session.execute(select(AuthCapability)))
                .scalars()
                .all()
            )
        return override_actions, capability_actions

    undo = await lifecycle._begin_rename(old, new)

    assert ("plugin", "astrbot/straße", "counter") not in preferences.scoped
    assert preferences.scoped[("plugin", "astrbot/strasse", "counter")] == {"val": 2}
    assert preferences.scoped[("plugin", "astrbot/strasse", "nested")] == {
        "val": {"ok": True}
    }
    assert preferences.scoped[("plugin", "astrbot/strasse", "keep")] == {
        "val": "destination"
    }
    assert preferences.values["tool_parallel_execution"]["allowed_tool_ids"] == [
        "plugin:data.plugins.STRASSE.main:lookup",
        "plugin:data.plugins.Other.main:lookup",
    ]
    assert preferences.values["alter_cmd"] == {
        "STRASSE": {
            "STRASSE:ping": {
                "permission_action": "plugin:astrbot/strasse:lookup",
                "enabled": True,
            }
        }
    }
    assert await _actions() == (
        ["plugin:astrbot/strasse:lookup", "plugin:astrbot/strasse:other"],
        ["plugin:astrbot/strasse:lookup"],
    )

    await undo()

    assert preferences.scoped[("plugin", "astrbot/straße", "counter")] == {"val": 2}
    assert ("plugin", "astrbot/strasse", "counter") not in preferences.scoped
    assert preferences.scoped[("plugin", "astrbot/strasse", "keep")] == {
        "val": "destination"
    }
    assert preferences.values["tool_parallel_execution"]["allowed_tool_ids"] == [
        "plugin:data.plugins.Straße.main:lookup",
        "plugin:data.plugins.Other.main:lookup",
    ]
    assert preferences.values["alter_cmd"] == {
        "Straße": {
            "Straße:ping": {
                "permission_action": "plugin:astrbot/straße:lookup",
                "enabled": True,
            }
        }
    }
    assert await _actions() == (
        ["plugin:astrbot/strasse:other", "plugin:astrbot/straße:lookup"],
        ["plugin:astrbot/straße:lookup"],
    )


@pytest.mark.asyncio
async def test_casefold_rename_merges_colliding_capability_actions(
    tmp_path: Path,
    temp_db,
) -> None:
    from sqlmodel import select

    class MemoryPreferences:
        async def global_get(self, key: str, default: Any = None) -> Any:
            return copy.deepcopy(default)

        async def global_put(self, key: str, value: Any) -> None:
            return None

        async def range_get_async(
            self,
            scope: str,
            scope_id: str | None = None,
            key: str | None = None,
        ) -> list[Any]:
            return []

        async def put_async(
            self,
            scope: str,
            scope_id: str,
            key: str,
            value: Any,
        ) -> None:
            return None

        async def clear_async(self, scope: str, scope_id: str) -> None:
            return None

    async with temp_db.write_transaction() as session:
        session.add(
            AuthCapability(
                subject_id="api-key:key-1",
                action="plugin:astrbot/straße:lookup",
                resource_type="session",
                resource_id="session:v1",
                config_id="default",
            )
        )
        session.add(
            AuthCapability(
                subject_id="api-key:key-1",
                action="plugin:astrbot/strasse:lookup",
                resource_type="session",
                resource_id="session:v1",
                config_id="default",
                revoked_at=datetime.now(UTC),
            )
        )
    config_path = tmp_path / "config"
    config_path.mkdir()
    store_path = tmp_path / "plugins"
    store_path.mkdir()
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(database=temp_db),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(store_path),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="Straße",
        author="AstrBot",
        root_dir_name="Straße",
        module_path="data.plugins.Straße.main",
    )
    new = StarMetadata(
        name="STRASSE",
        author="AstrBot",
        root_dir_name="STRASSE",
        module_path="data.plugins.STRASSE.main",
    )

    async def _capabilities() -> list[tuple[str, bool]]:
        async with temp_db.get_db() as session:
            rows = (await session.execute(select(AuthCapability))).scalars().all()
        return sorted((row.action, row.revoked_at is None) for row in rows)

    undo = await lifecycle._begin_rename(old, new)

    assert await _capabilities() == [("plugin:astrbot/strasse:lookup", True)]

    await undo()

    assert await _capabilities() == [
        ("plugin:astrbot/strasse:lookup", False),
        ("plugin:astrbot/straße:lookup", True),
    ]


def test_rename_state_entry_handles_samefile_case_variant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_path = tmp_path / "OldName_config.json"
    old_path.write_text('{"old": true}', encoding="utf-8")
    new_path = tmp_path / "oldname_config.json"
    original_samefile = os.path.samefile
    original_exists = Path.exists

    def fake_samefile(first: object, second: object) -> bool:
        # Simulate a case-insensitive filesystem where both spellings resolve
        # to the same directory entry.
        if {Path(first).name, Path(second).name} == {
            "OldName_config.json",
            "oldname_config.json",
        }:
            return True
        return original_samefile(first, second)

    def fake_exists(path: Path) -> bool:
        if path == new_path and original_exists(old_path):
            return True
        return original_exists(path)

    monkeypatch.setattr(
        "astrbot.core.star.plugin_lifecycle.os.path.samefile",
        fake_samefile,
    )
    monkeypatch.setattr(Path, "exists", fake_exists)

    assert PluginLifecycle._rename_state_entry(old_path, new_path)
    assert new_path.read_text(encoding="utf-8") == '{"old": true}'
    assert [entry.name for entry in tmp_path.iterdir()] == ["oldname_config.json"]
    assert not (tmp_path / "OldName_config.json.case-rename").exists()

    assert PluginLifecycle._restore_state_entry(old_path, new_path)
    assert old_path.read_text(encoding="utf-8") == '{"old": true}'
    assert [entry.name for entry in tmp_path.iterdir()] == ["OldName_config.json"]
    assert not (tmp_path / "oldname_config.json.case-rename").exists()


def test_rename_state_entry_rejects_distinct_destination_collision(
    tmp_path: Path,
) -> None:
    old_path = tmp_path / "OldName_config.json"
    old_path.write_text('{"old": true}', encoding="utf-8")
    new_path = tmp_path / "Other_config.json"
    new_path.write_text('{"new": true}', encoding="utf-8")

    with pytest.raises(FileExistsError, match="目标已存在"):
        PluginLifecycle._rename_state_entry(old_path, new_path)

    assert old_path.read_text(encoding="utf-8") == '{"old": true}'
    assert new_path.read_text(encoding="utf-8") == '{"new": true}'


@pytest.mark.asyncio
async def test_rename_state_entry_restores_source_when_second_step_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_path = tmp_path / "OldName_config.json"
    old_path.write_text('{"old": true}', encoding="utf-8")
    new_path = tmp_path / "oldname_config.json"
    original_samefile = os.path.samefile
    original_exists = Path.exists

    def fake_samefile(first: object, second: object) -> bool:
        if {Path(first).name, Path(second).name} == {
            "OldName_config.json",
            "oldname_config.json",
        }:
            return True
        return original_samefile(first, second)

    def fake_exists(path: Path) -> bool:
        if path == new_path and original_exists(old_path):
            return True
        return original_exists(path)

    monkeypatch.setattr(
        "astrbot.core.star.plugin_lifecycle.os.path.samefile",
        fake_samefile,
    )
    monkeypatch.setattr(Path, "exists", fake_exists)
    original_rename = Path.rename
    armed = {"value": True}

    def failing_rename(self: Path, target: Path) -> Path:
        if armed["value"] and self.name.endswith(".case-rename"):
            armed["value"] = False
            raise OSError("second step failed")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", failing_rename)

    with pytest.raises(OSError, match="second step failed"):
        PluginLifecycle._rename_state_entry(old_path, new_path)

    assert old_path.read_text(encoding="utf-8") == '{"old": true}'
    assert [entry.name for entry in tmp_path.iterdir()] == ["OldName_config.json"]
    assert not (tmp_path / "OldName_config.json.case-rename").exists()


@pytest.mark.asyncio
async def test_plugin_rename_aborts_and_undoes_state_when_file_rename_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class MemoryPreferences:
        def __init__(self, values: dict[str, Any]) -> None:
            self.values = values

        async def global_get(self, key: str, default: Any = None) -> Any:
            return copy.deepcopy(self.values.get(key, default))

        async def global_put(self, key: str, value: Any) -> None:
            self.values[key] = copy.deepcopy(value)

    config_path = tmp_path / "config"
    config_path.mkdir()
    (config_path / "OldName_config.json").write_text("{}", encoding="utf-8")
    preferences = MemoryPreferences(
        {
            "inactivated_plugins": ["data.plugins.OldName.main"],
            "alter_cmd": {"OldName": {"OldName:ping": {"enabled": False}}},
        }
    )
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, preferences),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )
    monkeypatch.setattr(
        PluginLifecycle,
        "_rename_state_entry",
        staticmethod(MagicMock(side_effect=OSError("rename failed"))),
    )

    with pytest.raises(OSError, match="rename failed"):
        await lifecycle._migrate_renamed_plugin_state(old, new)

    assert preferences.values["inactivated_plugins"] == ["data.plugins.OldName.main"]
    assert preferences.values["alter_cmd"] == {
        "OldName": {"OldName:ping": {"enabled": False}}
    }
    assert (config_path / "OldName_config.json").is_file()


@pytest.mark.asyncio
async def test_plugin_rename_aborts_when_preference_write_fails(
    tmp_path: Path,
) -> None:
    class FailingPreferences:
        def __init__(self, values: dict[str, Any]) -> None:
            self.values = values
            self.fail_key: str | None = None

        async def global_get(self, key: str, default: Any = None) -> Any:
            return copy.deepcopy(self.values.get(key, default))

        async def global_put(self, key: str, value: Any) -> None:
            if key == self.fail_key:
                raise RuntimeError("storage unavailable")
            self.values[key] = copy.deepcopy(value)

    preferences = FailingPreferences(
        {
            "inactivated_plugins": ["data.plugins.OldName.main"],
            "alter_cmd": {"OldName": {"OldName:ping": {"enabled": False}}},
        }
    )
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(tmp_path / "config"),
                _execution_context=SimpleNamespace(),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, preferences),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )
    preferences.fail_key = "alter_cmd"

    with pytest.raises(RuntimeError, match="storage unavailable"):
        await lifecycle._migrate_renamed_plugin_state(old, new)

    assert preferences.values["inactivated_plugins"] == ["data.plugins.OldName.main"]
    assert preferences.values["alter_cmd"] == {
        "OldName": {"OldName:ping": {"enabled": False}}
    }


@pytest.mark.asyncio
async def test_plugin_rename_undo_restores_destination_preferences(
    tmp_path: Path,
) -> None:
    class MemoryPreferences:
        def __init__(self) -> None:
            self.values: dict[str, Any] = {
                "alter_cmd": {
                    "OldName": {"OldName:ping": {"enabled": False}},
                    "oldname": {"oldname:other": {"enabled": True}},
                },
                "plugin_install_sources": {
                    "OldName": {
                        "root_dir_name": "OldName",
                        "name": "OldName",
                        "repo": "https://github.com/example/oldname",
                    },
                    "oldname": {
                        "root_dir_name": "oldname",
                        "name": "oldname",
                        "repo": "https://github.com/example/destination",
                    },
                },
            }

        async def global_get(self, key: str, default: Any = None) -> Any:
            return copy.deepcopy(self.values.get(key, default))

        async def global_put(self, key: str, value: Any) -> None:
            self.values[key] = copy.deepcopy(value)

    preferences = MemoryPreferences()
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(tmp_path / "config"),
                _execution_context=SimpleNamespace(),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, preferences),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    undo = await lifecycle._migrate_renamed_plugin_state(old, new)

    assert preferences.values["alter_cmd"] == {
        "oldname": {
            "oldname:other": {"enabled": True},
            "oldname:ping": {"enabled": False},
        },
    }
    assert set(preferences.values["plugin_install_sources"]) == {"oldname"}

    await undo()

    assert preferences.values["alter_cmd"] == {
        "OldName": {"OldName:ping": {"enabled": False}},
        "oldname": {"oldname:other": {"enabled": True}},
    }
    assert preferences.values["plugin_install_sources"] == {
        "OldName": {
            "root_dir_name": "OldName",
            "name": "OldName",
            "repo": "https://github.com/example/oldname",
        },
        "oldname": {
            "root_dir_name": "oldname",
            "name": "oldname",
            "repo": "https://github.com/example/destination",
        },
    }


@pytest.mark.asyncio
async def test_plugin_rename_restores_partially_renamed_files_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    config_path = tmp_path / "config"
    config_path.mkdir()
    (config_path / "OldName_config.json").write_text("{}", encoding="utf-8")
    (tmp_path / "plugins" / "plugin_data" / "OldName").mkdir(parents=True)
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins" / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )
    original = PluginLifecycle._rename_state_entry
    calls: list[tuple[Path, Path]] = []

    def fake_rename(old_path: Path, new_path: Path) -> bool:
        calls.append((old_path, new_path))
        if len(calls) == 2:
            raise OSError("data dir locked")
        return original(old_path, new_path)

    monkeypatch.setattr(
        PluginLifecycle, "_rename_state_entry", staticmethod(fake_rename)
    )

    with pytest.raises(OSError, match="data dir locked"):
        await lifecycle._migrate_renamed_plugin_state(old, new)

    assert len(calls) == 2
    assert (config_path / "OldName_config.json").is_file()
    assert [entry.name for entry in config_path.iterdir()] == ["OldName_config.json"]
    assert (tmp_path / "plugins" / "plugin_data" / "OldName").is_dir()
    assert [
        entry.name for entry in (tmp_path / "plugins" / "plugin_data").iterdir()
    ] == ["OldName"]


@pytest.mark.asyncio
async def test_plugin_rename_rollback_restores_mutated_state_contents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    config_path = tmp_path / "config"
    config_path.mkdir()
    old_config = config_path / "OldName_config.json"
    old_config.write_text('{"self_id": "old", "value": 1}', encoding="utf-8")
    old_data = tmp_path / "plugins" / "plugin_data" / "OldName"
    old_data.mkdir(parents=True)
    (old_data / "state.txt").write_text("original", encoding="utf-8")
    system_tmp = tmp_path / "system-tmp"
    monkeypatch.setattr(
        plugin_lifecycle_module,
        "get_astrbot_system_tmp_path",
        lambda: str(system_tmp),
    )
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins" / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    undo = await lifecycle._migrate_renamed_plugin_state(old, new)

    (config_path / "oldname_config.json").write_text(
        '{"self_id": "new"}', encoding="utf-8"
    )
    (tmp_path / "plugins" / "plugin_data" / "oldname" / "state.txt").write_text(
        "mutated", encoding="utf-8"
    )
    (tmp_path / "plugins" / "plugin_data" / "oldname" / "extra.txt").write_text(
        "replacement", encoding="utf-8"
    )

    await undo()

    assert old_config.read_text(encoding="utf-8") == '{"self_id": "old", "value": 1}'
    assert [entry.name for entry in config_path.iterdir()] == ["OldName_config.json"]
    assert (old_data / "state.txt").read_text(encoding="utf-8") == "original"
    assert not (old_data / "extra.txt").exists()
    assert [
        entry.name for entry in (tmp_path / "plugins" / "plugin_data").iterdir()
    ] == ["OldName"]
    assert not list(system_tmp.iterdir())


@pytest.mark.asyncio
async def test_plugin_rename_commit_discards_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    config_path = tmp_path / "config"
    config_path.mkdir()
    (config_path / "OldName_config.json").write_text("{}", encoding="utf-8")
    system_tmp = tmp_path / "system-tmp"
    monkeypatch.setattr(
        plugin_lifecycle_module,
        "get_astrbot_system_tmp_path",
        lambda: str(system_tmp),
    )
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins" / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    undo = await lifecycle._migrate_renamed_plugin_state(old, new)

    assert list(system_tmp.iterdir())
    await undo.commit()
    assert not list(system_tmp.iterdir())
    assert (config_path / "oldname_config.json").is_file()


@pytest.mark.asyncio
async def test_plugin_rename_discard_replacement_deactivates_and_terminates(
    tmp_path: Path,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    replacement = StarMetadata(
        name="OldName",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )
    catalog = SimpleNamespace(
        refresh_command_catalogs=MagicMock(),
        plugins=SimpleNamespace(
            get_by_module=lambda path: (
                replacement if path == replacement.module_path else None
            ),
            all=lambda: [replacement],
        ),
    )
    extensions = SimpleNamespace(deactivate=AsyncMock())
    loader = SimpleNamespace(
        _plugin_config_path=str(tmp_path / "config"),
        _execution_context=SimpleNamespace(),
        unpublish_plugin=MagicMock(),
    )
    refresh_platform_commands = AsyncMock()
    lifecycle = PluginLifecycle(
        refresh_platform_commands=refresh_platform_commands,
        catalog=cast(Any, catalog),
        loader=cast(Any, loader),
        packages=MagicMock(),
        extensions=cast(Any, extensions),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    lifecycle.terminate_plugin = AsyncMock()
    undo = await lifecycle._begin_rename(old, replacement)
    assert extensions.deactivate.await_args_list[0].args[0] is old
    extensions.deactivate.reset_mock()
    loader.unpublish_plugin.reset_mock()
    refresh_platform_commands.reset_mock()

    await undo.discard_replacement()

    extensions.deactivate.assert_awaited_once_with(
        replacement,
        reason="rename_rollback",
        release=True,
    )
    lifecycle.terminate_plugin.assert_awaited_once_with(replacement)
    loader.unpublish_plugin.assert_called_once_with(replacement.module_path)
    refresh_platform_commands.assert_awaited_once()


def test_plugin_state_path_component_rejects_traversal() -> None:
    assert PluginLifecycle._state_path_component("OldName") == "OldName"
    for invalid in ("", "..", "../plugins", "a/b", "a\\b", "C:", "a:b"):
        with pytest.raises(ValueError):
            PluginLifecycle._state_path_component(invalid)


@pytest.mark.asyncio
async def test_directory_case_rename_preserves_command_config_and_conflict(
    tmp_path: Path,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class CommandStore:
        def __init__(self) -> None:
            self.configs = [
                SimpleNamespace(
                    handler_full_name="data.plugins.OldName.main_ping",
                    command_id="OldName:ping",
                    plugin_name="OldName",
                    module_path="data.plugins.OldName.main",
                    original_command="ping",
                    resolved_command="ping",
                    enabled=True,
                    conflict_key="ping",
                    resolution_strategy=None,
                    note=None,
                    extra_data=None,
                    auto_managed=False,
                ),
                SimpleNamespace(
                    handler_full_name="data.plugins.OldName.commands_subping",
                    command_id="OldName:subping",
                    plugin_name="OldName",
                    module_path="data.plugins.OldName.commands",
                    original_command="subping",
                    resolved_command="subping",
                    enabled=True,
                    conflict_key="subping",
                    resolution_strategy=None,
                    note="submodule config",
                    extra_data=None,
                    auto_managed=False,
                ),
            ]
            self.conflicts = [
                SimpleNamespace(
                    id=7,
                    config_id="",
                    conflict_key="ping",
                    handler_full_name="data.plugins.OldName.main_ping",
                    command_id="OldName:ping",
                    plugin_name="OldName",
                    status="resolved",
                    resolution="renamed",
                    resolved_command="ping",
                    note="keep me",
                    extra_data=None,
                    auto_generated=False,
                ),
                SimpleNamespace(
                    id=8,
                    config_id="",
                    conflict_key="subping",
                    handler_full_name="data.plugins.OldName.commands_subping",
                    command_id="OldName:subping",
                    plugin_name="OldName",
                    status="resolved",
                    resolution="renamed",
                    resolved_command="subping",
                    note="submodule conflict",
                    extra_data=None,
                    auto_generated=False,
                ),
            ]
            self._next_conflict_id = 9

        async def get_command_configs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(**vars(item)) for item in self.configs]

        async def upsert_command_config(
            self,
            handler_full_name: str,
            plugin_name: str,
            module_path: str,
            original_command: str,
            **kwargs: Any,
        ) -> SimpleNamespace:
            record = next(
                (
                    item
                    for item in self.configs
                    if item.handler_full_name == handler_full_name
                ),
                None,
            )
            previous_handler = kwargs.get("previous_handler_full_name")
            if record is None and previous_handler:
                record = next(
                    (
                        item
                        for item in self.configs
                        if item.handler_full_name == previous_handler
                    ),
                    None,
                )
            command_id = kwargs.get("command_id")
            if record is None:
                if any(item.command_id == command_id for item in self.configs):
                    raise RuntimeError(
                        "UNIQUE constraint failed: command_configs.command_id"
                    )
                record = SimpleNamespace(handler_full_name=handler_full_name)
                self.configs.append(record)
            record.handler_full_name = handler_full_name
            record.plugin_name = plugin_name
            record.module_path = module_path
            record.original_command = original_command
            record.command_id = command_id or ""
            for name in (
                "resolved_command",
                "enabled",
                "conflict_key",
                "resolution_strategy",
                "note",
                "extra_data",
                "auto_managed",
            ):
                setattr(record, name, kwargs.get(name))
            return SimpleNamespace(**vars(record))

        async def delete_command_config(self, handler_full_name: str) -> None:
            self.configs = [
                item
                for item in self.configs
                if item.handler_full_name != handler_full_name
            ]

        async def list_command_conflicts(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(**vars(item)) for item in self.conflicts]

        async def upsert_command_conflict(
            self,
            conflict_key: str,
            handler_full_name: str,
            plugin_name: str,
            **kwargs: Any,
        ) -> SimpleNamespace:
            config_id = kwargs.get("config_id") or ""
            command_id = kwargs.get("command_id") or ""
            record = next(
                (
                    item
                    for item in self.conflicts
                    if item.config_id == config_id
                    and item.conflict_key == conflict_key
                    and item.command_id == command_id
                ),
                None,
            )
            if record is None:
                record = SimpleNamespace(
                    id=self._next_conflict_id,
                    config_id=config_id,
                    conflict_key=conflict_key,
                    command_id=command_id,
                )
                self._next_conflict_id += 1
                self.conflicts.append(record)
            record.handler_full_name = handler_full_name
            record.plugin_name = plugin_name
            for name in (
                "status",
                "resolution",
                "resolved_command",
                "note",
                "extra_data",
                "auto_generated",
            ):
                setattr(record, name, kwargs.get(name))
            return SimpleNamespace(**vars(record))

        async def update_command_conflict(
            self,
            conflict_id: int,
            *,
            handler_full_name: str,
            plugin_name: str,
            command_id: str,
        ) -> SimpleNamespace | None:
            record = next(
                (item for item in self.conflicts if item.id == conflict_id),
                None,
            )
            if record is None:
                return None
            record.handler_full_name = handler_full_name
            record.plugin_name = plugin_name
            record.command_id = command_id
            return SimpleNamespace(**vars(record))

        async def delete_command_conflicts(self, ids: list[int]) -> None:
            self.conflicts = [item for item in self.conflicts if item.id not in ids]

    database = CommandStore()
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(tmp_path / "config"),
                _execution_context=SimpleNamespace(database=database),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="OldName",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    undo = await lifecycle._begin_rename(old, new)

    assert [item.handler_full_name for item in database.configs] == [
        "data.plugins.oldname.main_ping",
        "data.plugins.oldname.commands_subping",
    ]
    assert [item.module_path for item in database.configs] == [
        "data.plugins.oldname.main",
        "data.plugins.oldname.commands",
    ]
    configs_by_handler = {item.handler_full_name: item for item in database.configs}
    assert configs_by_handler["data.plugins.oldname.main_ping"].command_id == (
        "OldName:ping"
    )
    assert configs_by_handler["data.plugins.oldname.main_ping"].plugin_name == (
        "OldName"
    )
    assert configs_by_handler["data.plugins.oldname.commands_subping"].command_id == (
        "OldName:subping"
    )
    assert configs_by_handler["data.plugins.oldname.commands_subping"].plugin_name == (
        "OldName"
    )
    conflicts_by_id = {item.id: item for item in database.conflicts}
    assert sorted(conflicts_by_id) == [7, 8]
    assert conflicts_by_id[7].handler_full_name == ("data.plugins.oldname.main_ping")
    assert conflicts_by_id[8].handler_full_name == (
        "data.plugins.oldname.commands_subping"
    )
    assert conflicts_by_id[7].command_id == "OldName:ping"
    assert conflicts_by_id[7].resolution == "renamed"
    assert conflicts_by_id[7].note == "keep me"

    await undo()

    assert sorted(item.handler_full_name for item in database.configs) == [
        "data.plugins.OldName.commands_subping",
        "data.plugins.OldName.main_ping",
    ]
    assert sorted(item.module_path for item in database.configs) == [
        "data.plugins.OldName.commands",
        "data.plugins.OldName.main",
    ]
    restored_configs = {item.handler_full_name: item for item in database.configs}
    assert restored_configs["data.plugins.OldName.commands_subping"].command_id == (
        "OldName:subping"
    )
    assert sorted(item.handler_full_name for item in database.conflicts) == [
        "data.plugins.OldName.commands_subping",
        "data.plugins.OldName.main_ping",
    ]
    restored_conflicts = {item.id: item for item in database.conflicts}
    assert restored_conflicts[7].resolution == "renamed"
    assert restored_conflicts[7].note == "keep me"


@pytest.mark.asyncio
async def test_rename_conflict_migration_updates_profile_rows_in_place() -> None:
    class MemoryConflictStore:
        def __init__(self) -> None:
            self.conflicts = [
                SimpleNamespace(
                    id=1,
                    config_id="profile-a",
                    conflict_key="ping",
                    handler_full_name="data.plugins.OldName.main_ping",
                    command_id="OldName:ping",
                    plugin_name="OldName",
                    status="resolved",
                    resolution="renamed",
                    resolved_command="ping",
                    note="profile a",
                    extra_data=None,
                    auto_generated=False,
                ),
                SimpleNamespace(
                    id=2,
                    config_id="profile-b",
                    conflict_key="ping",
                    handler_full_name="data.plugins.OldName.main_ping",
                    command_id="OldName:ping",
                    plugin_name="OldName",
                    status="resolved",
                    resolution="renamed",
                    resolved_command="ping",
                    note="profile b",
                    extra_data=None,
                    auto_generated=False,
                ),
                SimpleNamespace(
                    id=3,
                    config_id="",
                    conflict_key="ping",
                    handler_full_name="data.plugins.OldName_extra.main_ping",
                    command_id="OldName_extra:ping",
                    plugin_name="OldName_extra",
                    status="resolved",
                    resolution="renamed",
                    resolved_command="ping",
                    note="sibling plugin",
                    extra_data=None,
                    auto_generated=False,
                ),
            ]
            self.update_calls: list[int] = []
            self.deleted: list[int] = []

        async def get_command_configs(self) -> list[SimpleNamespace]:
            return []

        async def list_command_conflicts(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(**vars(item)) for item in self.conflicts]

        async def update_command_conflict(
            self,
            conflict_id: int,
            *,
            handler_full_name: str,
            plugin_name: str,
            command_id: str,
        ) -> SimpleNamespace | None:
            self.update_calls.append(conflict_id)
            record = next(
                (item for item in self.conflicts if item.id == conflict_id),
                None,
            )
            if record is None:
                return None
            record.handler_full_name = handler_full_name
            record.plugin_name = plugin_name
            record.command_id = command_id
            return SimpleNamespace(**vars(record))

        async def delete_command_conflicts(self, ids: list[int]) -> None:
            self.deleted.extend(ids)

    store = MemoryConflictStore()
    lifecycle = PluginLifecycle.__new__(PluginLifecycle)
    undo_actions: list[Any] = []

    await lifecycle._migrate_renamed_command_state(
        store,
        old_module_prefix="data.plugins.OldName",
        new_module_prefix="data.plugins.oldname",
        old_name="OldName",
        new_name="oldname",
        undo_actions=undo_actions,
    )

    assert store.deleted == []
    assert store.update_calls == [1, 2]
    assert [item.id for item in store.conflicts] == [1, 2, 3]
    assert [item.config_id for item in store.conflicts] == [
        "profile-a",
        "profile-b",
        "",
    ]
    assert [item.handler_full_name for item in store.conflicts] == [
        "data.plugins.oldname.main_ping",
        "data.plugins.oldname.main_ping",
        "data.plugins.OldName_extra.main_ping",
    ]
    assert [item.plugin_name for item in store.conflicts] == [
        "oldname",
        "oldname",
        "OldName_extra",
    ]
    assert [item.command_id for item in store.conflicts] == [
        "oldname:ping",
        "oldname:ping",
        "OldName_extra:ping",
    ]

    for undo in reversed(undo_actions):
        await undo()

    assert store.deleted == []
    assert [item.id for item in store.conflicts] == [1, 2, 3]
    assert [item.config_id for item in store.conflicts] == [
        "profile-a",
        "profile-b",
        "",
    ]
    assert [item.handler_full_name for item in store.conflicts] == [
        "data.plugins.OldName.main_ping",
        "data.plugins.OldName.main_ping",
        "data.plugins.OldName_extra.main_ping",
    ]
    assert [item.plugin_name for item in store.conflicts] == [
        "OldName",
        "OldName",
        "OldName_extra",
    ]
    assert [item.command_id for item in store.conflicts] == [
        "OldName:ping",
        "OldName:ping",
        "OldName_extra:ping",
    ]
    assert [item.note for item in store.conflicts] == [
        "profile a",
        "profile b",
        "sibling plugin",
    ]
    assert store.update_calls == [1, 2, 2, 1]


def _memory_command_config(
    handler_full_name: str,
    command_id: str,
    plugin_name: str,
    module_path: str,
    *,
    note: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        handler_full_name=handler_full_name,
        command_id=command_id,
        plugin_name=plugin_name,
        module_path=module_path,
        original_command="ping",
        resolved_command="ping",
        enabled=True,
        conflict_key="ping",
        resolution_strategy=None,
        note=note,
        extra_data=None,
        auto_managed=False,
    )


@pytest.mark.asyncio
async def test_rename_command_migration_skips_undo_when_upsert_fails() -> None:
    class FailingStore:
        def __init__(self) -> None:
            self.configs = [
                _memory_command_config(
                    "data.plugins.OldName.main_ping",
                    "OldName:ping",
                    "OldName",
                    "data.plugins.OldName.main",
                    note="old row",
                ),
                _memory_command_config(
                    "data.plugins.oldname.main_ping",
                    "other:ping",
                    "other",
                    "data.plugins.other.main",
                    note="destination row",
                ),
            ]

        async def get_command_configs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(**vars(item)) for item in self.configs]

        async def upsert_command_config(self, *_args: Any, **_kwargs: Any):
            raise RuntimeError("UNIQUE constraint failed: command_configs.command_id")

        async def delete_command_config(self, _handler_full_name: str) -> None:
            raise AssertionError("failed migration must not delete the old row")

        async def list_command_conflicts(self) -> list[SimpleNamespace]:
            return []

    store = FailingStore()
    lifecycle = PluginLifecycle.__new__(PluginLifecycle)
    undo_actions: list[Any] = []

    await lifecycle._migrate_renamed_command_state(
        store,
        old_module_prefix="data.plugins.OldName",
        new_module_prefix="data.plugins.oldname",
        old_name="OldName",
        new_name="oldname",
        undo_actions=undo_actions,
    )

    assert undo_actions == []
    assert [item.handler_full_name for item in store.configs] == [
        "data.plugins.OldName.main_ping",
        "data.plugins.oldname.main_ping",
    ]
    assert [item.plugin_name for item in store.configs] == ["OldName", "other"]
    assert [item.note for item in store.configs] == ["old row", "destination row"]


@pytest.mark.asyncio
async def test_rename_command_migration_clears_destination_nullable_fields() -> None:
    class CommandStore:
        def __init__(self) -> None:
            self.configs = [
                SimpleNamespace(
                    handler_full_name="data.plugins.OldName.main_ping",
                    command_id="OldName:ping",
                    plugin_name="OldName",
                    module_path="data.plugins.OldName.main",
                    original_command="ping",
                    resolved_command=None,
                    enabled=True,
                    conflict_key=None,
                    resolution_strategy=None,
                    note=None,
                    extra_data=None,
                    auto_managed=False,
                ),
                SimpleNamespace(
                    handler_full_name="data.plugins.oldname.main_ping",
                    command_id="other:ping",
                    plugin_name="other",
                    module_path="data.plugins.other.main",
                    original_command="ping",
                    resolved_command="stale",
                    enabled=True,
                    conflict_key="stale",
                    resolution_strategy="manual_rename",
                    note="stale note",
                    extra_data={"stale": True},
                    auto_managed=True,
                ),
            ]

        async def get_command_configs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(**vars(item)) for item in self.configs]

        async def upsert_command_config(
            self,
            handler_full_name: str,
            plugin_name: str,
            module_path: str,
            original_command: str,
            **kwargs: Any,
        ) -> SimpleNamespace:
            record = next(
                (
                    item
                    for item in self.configs
                    if item.handler_full_name == handler_full_name
                ),
                None,
            )
            previous_handler = kwargs.get("previous_handler_full_name")
            if record is None and previous_handler:
                record = next(
                    (
                        item
                        for item in self.configs
                        if item.handler_full_name == previous_handler
                    ),
                    None,
                )
                if record is not None:
                    record.handler_full_name = handler_full_name
            new_record = record is None
            if record is None:
                record = SimpleNamespace(handler_full_name=handler_full_name)
                self.configs.append(record)
            record.plugin_name = plugin_name
            record.module_path = module_path
            record.original_command = original_command
            record.command_id = kwargs.get("command_id") or ""
            for name in (
                "resolved_command",
                "enabled",
                "conflict_key",
                "resolution_strategy",
                "note",
                "extra_data",
                "auto_managed",
            ):
                value = kwargs.get(name)
                if new_record or value is not None:
                    setattr(record, name, value)
            return SimpleNamespace(**vars(record))

        async def delete_command_config(self, handler_full_name: str) -> None:
            self.configs = [
                item
                for item in self.configs
                if item.handler_full_name != handler_full_name
            ]

        async def list_command_conflicts(self) -> list[SimpleNamespace]:
            return []

    store = CommandStore()
    lifecycle = PluginLifecycle.__new__(PluginLifecycle)
    undo_actions: list[Any] = []

    await lifecycle._migrate_renamed_command_state(
        store,
        old_module_prefix="data.plugins.OldName",
        new_module_prefix="data.plugins.oldname",
        old_name="OldName",
        new_name="oldname",
        undo_actions=undo_actions,
    )

    assert len(store.configs) == 1
    migrated = store.configs[0]
    assert migrated.handler_full_name == "data.plugins.oldname.main_ping"
    assert migrated.plugin_name == "oldname"
    assert migrated.command_id == "oldname:ping"
    assert migrated.resolved_command is None
    assert migrated.conflict_key is None
    assert migrated.resolution_strategy is None
    assert migrated.note is None
    assert migrated.extra_data is None

    for undo in reversed(undo_actions):
        await undo()

    restored = {item.handler_full_name: item for item in store.configs}
    assert sorted(restored) == [
        "data.plugins.OldName.main_ping",
        "data.plugins.oldname.main_ping",
    ]
    assert restored["data.plugins.OldName.main_ping"].note is None
    assert restored["data.plugins.oldname.main_ping"].note == "stale note"
    assert restored["data.plugins.oldname.main_ping"].resolution_strategy == (
        "manual_rename"
    )
    assert restored["data.plugins.oldname.main_ping"].extra_data == {"stale": True}


@pytest.mark.asyncio
async def test_rename_command_migration_restores_overwritten_destination_on_undo() -> (
    None
):
    class CommandStore:
        def __init__(self) -> None:
            self.configs = [
                _memory_command_config(
                    "data.plugins.OldName.main_ping",
                    "OldName:ping",
                    "OldName",
                    "data.plugins.OldName.main",
                    note="old row",
                ),
                _memory_command_config(
                    "data.plugins.oldname.main_ping",
                    "other:ping",
                    "other",
                    "data.plugins.other.main",
                    note="destination row",
                ),
            ]

        async def get_command_configs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(**vars(item)) for item in self.configs]

        async def upsert_command_config(
            self,
            handler_full_name: str,
            plugin_name: str,
            module_path: str,
            original_command: str,
            **kwargs: Any,
        ) -> SimpleNamespace:
            record = next(
                (
                    item
                    for item in self.configs
                    if item.handler_full_name == handler_full_name
                ),
                None,
            )
            if record is None:
                record = SimpleNamespace(handler_full_name=handler_full_name)
                self.configs.append(record)
            record.plugin_name = plugin_name
            record.module_path = module_path
            record.original_command = original_command
            record.command_id = kwargs.get("command_id") or ""
            for name in (
                "resolved_command",
                "enabled",
                "conflict_key",
                "resolution_strategy",
                "note",
                "extra_data",
                "auto_managed",
            ):
                setattr(record, name, kwargs.get(name))
            return SimpleNamespace(**vars(record))

        async def delete_command_config(self, handler_full_name: str) -> None:
            self.configs = [
                item
                for item in self.configs
                if item.handler_full_name != handler_full_name
            ]

        async def list_command_conflicts(self) -> list[SimpleNamespace]:
            return []

    store = CommandStore()
    lifecycle = PluginLifecycle.__new__(PluginLifecycle)
    undo_actions: list[Any] = []

    await lifecycle._migrate_renamed_command_state(
        store,
        old_module_prefix="data.plugins.OldName",
        new_module_prefix="data.plugins.oldname",
        old_name="OldName",
        new_name="oldname",
        undo_actions=undo_actions,
    )

    assert [item.handler_full_name for item in store.configs] == [
        "data.plugins.oldname.main_ping"
    ]
    assert store.configs[0].plugin_name == "oldname"
    assert store.configs[0].command_id == "oldname:ping"
    assert store.configs[0].note == "old row"

    for undo in reversed(undo_actions):
        await undo()

    restored = {item.handler_full_name: item for item in store.configs}
    assert sorted(restored) == [
        "data.plugins.OldName.main_ping",
        "data.plugins.oldname.main_ping",
    ]
    assert restored["data.plugins.OldName.main_ping"].plugin_name == "OldName"
    assert restored["data.plugins.OldName.main_ping"].command_id == "OldName:ping"
    assert restored["data.plugins.OldName.main_ping"].module_path == (
        "data.plugins.OldName.main"
    )
    assert restored["data.plugins.OldName.main_ping"].note == "old row"
    assert restored["data.plugins.oldname.main_ping"].plugin_name == "other"
    assert restored["data.plugins.oldname.main_ping"].command_id == "other:ping"
    assert restored["data.plugins.oldname.main_ping"].module_path == (
        "data.plugins.other.main"
    )
    assert restored["data.plugins.oldname.main_ping"].note == "destination row"


def test_prepare_renamed_metadata_anchors_plugin_root_named_plugins() -> None:
    metadata = PluginPackageInstaller._prepare_renamed_metadata(
        None,
        SimpleNamespace(
            module_path="data.plugins.plugins.main",
            root_dir_name="plugins",
            reserved=False,
        ),
        "Plugins",
    )

    assert metadata.module_path == "data.plugins.Plugins.main"


@pytest.mark.asyncio
async def test_undo_actions_continues_after_one_restore_fails() -> None:
    calls: list[str] = []

    async def failing_restore() -> None:
        calls.append("failing")
        raise RuntimeError("locked")

    async def remaining_restore() -> None:
        calls.append("remaining")

    undo = _undo_actions([remaining_restore, failing_restore], "demo")
    await undo()
    assert calls == ["failing", "remaining"]


@pytest.mark.asyncio
async def test_plugin_rename_migrates_profile_plugin_sets_and_log_levels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class MemoryConfig(dict):
        def __init__(self, path: Path, plugin_set: list[Any]) -> None:
            super().__init__(plugin_set=plugin_set)
            self.config_path = str(path)
            self.saves = 0

        async def save_config_async(self, replace_config: dict | None = None) -> bool:
            self.saves += 1
            if replace_config:
                self.update(replace_config)
            return True

    config_path = tmp_path / "config"
    config_path.mkdir()
    default_conf = MemoryConfig(config_path / "default.json", ["*"])
    profile_conf = MemoryConfig(config_path / "profile.json", ["OldName", "other"])
    config_manager = SimpleNamespace(
        confs={"default": default_conf, "profile": profile_conf}
    )
    log_levels_path = tmp_path / "plugin_log_levels.json"
    monkeypatch.setattr(
        LogManager,
        "_plugin_log_levels_path",
        MagicMock(return_value=log_levels_path),
    )
    monkeypatch.setattr(LogManager, "_plugin_level_overrides", {"OldName": "DEBUG"})
    monkeypatch.setattr(LogManager, "_plugin_logger_names", set())

    refreshed_scopes: list[tuple[str, list[str] | None]] = []

    def refresh_command_catalog_scope(
        config_id: str,
        plugin_names: list[str] | None,
    ) -> None:
        refreshed_scopes.append((config_id, plugin_names))

    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(
            Any,
            SimpleNamespace(
                refresh_command_catalogs=lambda: None,
                refresh_command_catalog_scope=refresh_command_catalog_scope,
            ),
        ),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(astrbot_config_mgr=config_manager),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    undo = await lifecycle._migrate_renamed_plugin_state(old, new)

    assert profile_conf["plugin_set"] == ["oldname", "other"]
    assert profile_conf.saves == 1
    assert default_conf["plugin_set"] == ["*"]
    assert default_conf.saves == 0
    assert refreshed_scopes == [("profile", ["oldname", "other"])]
    assert LogManager.get_plugin_log_level("oldname") == "DEBUG"
    assert LogManager.get_plugin_log_level("OldName") is None
    assert json.loads(log_levels_path.read_text(encoding="utf-8")) == {
        "oldname": "DEBUG"
    }

    await undo()

    assert profile_conf["plugin_set"] == ["OldName", "other"]
    assert profile_conf.saves == 2
    assert LogManager.get_plugin_log_level("OldName") == "DEBUG"
    assert LogManager.get_plugin_log_level("oldname") is None
    assert json.loads(log_levels_path.read_text(encoding="utf-8")) == {
        "OldName": "DEBUG"
    }
    assert refreshed_scopes == [
        ("profile", ["oldname", "other"]),
        ("profile", ["OldName", "other"]),
    ]


@pytest.mark.asyncio
async def test_plugin_rename_profile_undo_preserves_concurrent_edits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class MemoryConfig(dict):
        def __init__(
            self,
            path: Path,
            *,
            plugin_set: list[Any],
            btw: dict[str, Any],
        ) -> None:
            super().__init__(plugin_set=plugin_set, btw=btw)
            self.config_path = str(path)
            self.saves = 0

        async def save_config_async(self, replace_config: dict | None = None) -> bool:
            self.saves += 1
            if replace_config:
                self.update(replace_config)
            return True

    config_path = tmp_path / "config"
    config_path.mkdir()
    default_conf = MemoryConfig(
        config_path / "default.json",
        plugin_set=["*"],
        btw={"plugin_routes": []},
    )
    profile_conf = MemoryConfig(
        config_path / "profile.json",
        plugin_set=["OldName", "other"],
        btw={
            "plugin_routes": [{"plugin_id": "OldName", "loop": "work"}],
            "mcp_routes": [{"server_name": "OldName", "loop": "work"}],
        },
    )
    config_manager = SimpleNamespace(
        confs={"default": default_conf, "profile": profile_conf}
    )
    monkeypatch.setattr(
        LogManager,
        "_plugin_log_levels_path",
        MagicMock(return_value=tmp_path / "plugin_log_levels.json"),
    )
    monkeypatch.setattr(LogManager, "_plugin_level_overrides", {})
    monkeypatch.setattr(LogManager, "_plugin_logger_names", set())
    refreshed_scopes: list[tuple[str, list[str] | None]] = []
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(
            Any,
            SimpleNamespace(
                refresh_command_catalogs=lambda: None,
                refresh_command_catalog_scope=lambda config_id, plugin_names: (
                    refreshed_scopes.append((config_id, plugin_names))
                ),
            ),
        ),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(astrbot_config_mgr=config_manager),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    undo = await lifecycle._migrate_renamed_plugin_state(old, new)

    assert profile_conf["plugin_set"] == ["oldname", "other"]
    assert profile_conf["btw"]["plugin_routes"] == [
        {"plugin_id": "oldname", "loop": "work"}
    ]

    profile_conf["plugin_set"].append("later")
    profile_conf["btw"]["plugin_routes"][0]["loop"] = "chat"
    profile_conf["btw"]["plugin_routes"].append({"plugin_id": "later", "loop": "both"})
    profile_conf["btw"]["mcp_routes"] = [{"server_name": "later", "loop": "work"}]

    await undo()

    assert profile_conf["plugin_set"] == ["OldName", "other", "later"]
    assert profile_conf["btw"]["plugin_routes"] == [
        {"plugin_id": "OldName", "loop": "chat"},
        {"plugin_id": "later", "loop": "both"},
    ]
    assert profile_conf["btw"]["mcp_routes"] == [
        {"server_name": "later", "loop": "work"}
    ]
    # One save each for the plugin_set and route migrations, then one restore
    # save for each undo.
    assert profile_conf.saves == 4
    assert default_conf.saves == 0
    assert refreshed_scopes[-1] == ("profile", ["OldName", "other", "later"])


@pytest.mark.asyncio
async def test_plugin_rename_route_undo_preserves_new_destination_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class MemoryConfig(dict):
        def __init__(self, path: Path, *, btw: dict[str, Any]) -> None:
            super().__init__(btw=btw)
            self.config_path = str(path)

        async def save_config_async(self, replace_config: dict | None = None) -> bool:
            if replace_config:
                self.update(replace_config)
            return True

    config_path = tmp_path / "config"
    config_path.mkdir()
    profile_conf = MemoryConfig(
        config_path / "profile.json",
        btw={
            "plugin_routes": [
                {"plugin_id": "OldName", "loop": "work"},
                {"plugin_id": "oldname", "loop": "chat"},
                {"plugin_id": "other", "loop": "both"},
            ],
        },
    )
    config_manager = SimpleNamespace(confs={"profile": profile_conf})
    monkeypatch.setattr(
        LogManager,
        "_plugin_log_levels_path",
        MagicMock(return_value=tmp_path / "plugin_log_levels.json"),
    )
    monkeypatch.setattr(LogManager, "_plugin_level_overrides", {})
    monkeypatch.setattr(LogManager, "_plugin_logger_names", set())
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(
            Any,
            SimpleNamespace(
                refresh_command_catalogs=lambda: None,
                refresh_command_catalog_scope=lambda _config_id, _names: None,
            ),
        ),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(astrbot_config_mgr=config_manager),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    undo = await lifecycle._migrate_renamed_plugin_state(old, new)

    assert profile_conf["btw"]["plugin_routes"] == [
        {"plugin_id": "oldname", "loop": "work"},
        {"plugin_id": "other", "loop": "both"},
    ]
    profile_conf["btw"]["plugin_routes"].append(
        {"plugin_id": "oldname", "loop": "fresh"}
    )

    await undo()

    assert profile_conf["btw"]["plugin_routes"] == [
        {"plugin_id": "OldName", "loop": "work"},
        {"plugin_id": "other", "loop": "both"},
        {"plugin_id": "oldname", "loop": "fresh"},
    ]


@pytest.mark.asyncio
async def test_plugin_rename_migrates_profile_plugin_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class MemoryConfig(dict):
        def __init__(self, path: Path, btw: dict[str, Any]) -> None:
            super().__init__(plugin_set=["*"], btw=btw)
            self.config_path = str(path)
            self.saves = 0

        async def save_config_async(self, replace_config: dict | None = None) -> bool:
            self.saves += 1
            if replace_config:
                self.update(replace_config)
            return True

    config_path = tmp_path / "config"
    config_path.mkdir()
    default_conf = MemoryConfig(config_path / "default.json", {"plugin_routes": []})
    profile_conf = MemoryConfig(
        config_path / "profile.json",
        {
            "plugin_routes": [
                {"plugin_id": "OldName", "loop": "work"},
                {"plugin_id": "other", "loop": "both"},
            ],
            "mcp_routes": [{"server_name": "OldName", "loop": "work"}],
        },
    )
    config_manager = SimpleNamespace(
        confs={"default": default_conf, "profile": profile_conf}
    )
    monkeypatch.setattr(
        LogManager,
        "_plugin_log_levels_path",
        MagicMock(return_value=tmp_path / "plugin_log_levels.json"),
    )
    monkeypatch.setattr(LogManager, "_plugin_level_overrides", {})
    monkeypatch.setattr(LogManager, "_plugin_logger_names", set())
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(
            Any,
            SimpleNamespace(
                refresh_command_catalogs=lambda: None,
                refresh_command_catalog_scope=lambda config_id, plugin_names: None,
            ),
        ),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(astrbot_config_mgr=config_manager),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="OldName",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    undo = await lifecycle._migrate_renamed_plugin_state(old, new)

    assert profile_conf["btw"]["plugin_routes"] == [
        {"plugin_id": "oldname", "loop": "work"},
        {"plugin_id": "other", "loop": "both"},
    ]
    assert profile_conf["btw"]["mcp_routes"] == [
        {"server_name": "OldName", "loop": "work"}
    ]
    assert profile_conf.saves == 1
    assert default_conf["btw"]["plugin_routes"] == []

    await undo()

    assert profile_conf["btw"]["plugin_routes"] == [
        {"plugin_id": "OldName", "loop": "work"},
        {"plugin_id": "other", "loop": "both"},
    ]
    assert profile_conf.saves == 2


@pytest.mark.asyncio
async def test_plugin_rename_refreshes_catalog_with_live_profile_allowlist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class ConcurrentEditConfig(dict):
        def __init__(self, path: Path, plugin_set: list[Any]) -> None:
            super().__init__(plugin_set=plugin_set)
            self.config_path = str(path)
            self.saves = 0

        async def save_config_async(self, replace_config: dict | None = None) -> bool:
            self.saves += 1
            if replace_config:
                self.update(replace_config)
            if self.saves == 1:
                # Simulate another writer committing a newer profile snapshot
                # after this migration save but before the catalog refresh.
                self["plugin_set"] = [*self["plugin_set"], "concurrent"]
            return True

    config_path = tmp_path / "config"
    config_path.mkdir()
    profile_conf = ConcurrentEditConfig(
        config_path / "profile.json",
        ["OldName", "other"],
    )
    config_manager = SimpleNamespace(confs={"profile": profile_conf})
    monkeypatch.setattr(
        LogManager,
        "_plugin_log_levels_path",
        MagicMock(return_value=tmp_path / "plugin_log_levels.json"),
    )
    monkeypatch.setattr(LogManager, "_plugin_level_overrides", {})
    monkeypatch.setattr(LogManager, "_plugin_logger_names", set())
    refreshed_scopes: list[tuple[str, list[str] | None]] = []

    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(
            Any,
            SimpleNamespace(
                refresh_command_catalogs=lambda: None,
                refresh_command_catalog_scope=lambda config_id, plugin_names: (
                    refreshed_scopes.append((config_id, plugin_names))
                ),
            ),
        ),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(astrbot_config_mgr=config_manager),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    await lifecycle._migrate_renamed_plugin_state(old, new)

    assert profile_conf["plugin_set"] == ["oldname", "other", "concurrent"]
    assert refreshed_scopes == [("profile", ["oldname", "other", "concurrent"])]


@pytest.mark.asyncio
async def test_plugin_rename_aborts_when_profile_save_is_superseded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class SupersededConfig(dict):
        def __init__(self, path: Path, plugin_set: list[Any]) -> None:
            super().__init__(plugin_set=plugin_set)
            self.config_path = str(path)
            self.saves = 0

        async def save_config_async(self, replace_config: dict | None = None) -> bool:
            self.saves += 1
            return False

    config_path = tmp_path / "config"
    config_path.mkdir()
    default_conf = SupersededConfig(config_path / "default.json", ["*"])
    profile_conf = SupersededConfig(config_path / "profile.json", ["OldName", "other"])
    config_manager = SimpleNamespace(
        confs={"default": default_conf, "profile": profile_conf}
    )
    monkeypatch.setattr(
        LogManager,
        "_plugin_log_levels_path",
        MagicMock(return_value=tmp_path / "plugin_log_levels.json"),
    )
    monkeypatch.setattr(LogManager, "_plugin_level_overrides", {})
    monkeypatch.setattr(LogManager, "_plugin_logger_names", set())
    refreshed_scopes: list[tuple[str, list[str] | None]] = []
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(
            Any,
            SimpleNamespace(
                refresh_command_catalogs=lambda: None,
                refresh_command_catalog_scope=lambda config_id, plugin_names: (
                    refreshed_scopes.append((config_id, plugin_names))
                ),
            ),
        ),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(astrbot_config_mgr=config_manager),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    with pytest.raises(RuntimeError, match="profile"):
        await lifecycle._migrate_renamed_plugin_state(old, new)

    assert profile_conf["plugin_set"] == ["OldName", "other"]
    assert default_conf["plugin_set"] == ["*"]
    # A superseded save never committed the rename, so undo must neither write
    # the stale snapshot again nor refresh the catalog for a fabricated state.
    assert profile_conf.saves == 1
    assert default_conf.saves == 0
    assert refreshed_scopes == []


@pytest.mark.asyncio
async def test_plugin_rename_rolls_back_profiles_when_save_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class MemoryConfig(dict):
        def __init__(
            self,
            path: Path,
            plugin_set: list[Any],
            *,
            failing: bool = False,
        ) -> None:
            super().__init__(plugin_set=plugin_set)
            self.config_path = str(path)
            self.failing = failing
            self.saves = 0

        async def save_config_async(self, replace_config: dict | None = None) -> bool:
            self.saves += 1
            if self.failing:
                raise OSError("disk full")
            if replace_config:
                self.update(replace_config)
            return True

    config_path = tmp_path / "config"
    config_path.mkdir()
    first_conf = MemoryConfig(config_path / "profile-a.json", ["OldName", "a"])
    second_conf = MemoryConfig(
        config_path / "profile-b.json",
        ["OldName", "b"],
        failing=True,
    )
    config_manager = SimpleNamespace(
        confs={"profile-a": first_conf, "profile-b": second_conf}
    )
    monkeypatch.setattr(
        LogManager,
        "_plugin_log_levels_path",
        MagicMock(return_value=tmp_path / "plugin_log_levels.json"),
    )
    monkeypatch.setattr(LogManager, "_plugin_level_overrides", {})
    monkeypatch.setattr(LogManager, "_plugin_logger_names", set())
    refreshed_scopes: list[tuple[str, list[str] | None]] = []
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(
            Any,
            SimpleNamespace(
                refresh_command_catalogs=lambda: None,
                refresh_command_catalog_scope=lambda config_id, plugin_names: (
                    refreshed_scopes.append((config_id, plugin_names))
                ),
            ),
        ),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(astrbot_config_mgr=config_manager),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    with pytest.raises(RuntimeError, match="profile-b"):
        await lifecycle._migrate_renamed_plugin_state(old, new)

    assert first_conf["plugin_set"] == ["OldName", "a"]
    assert first_conf.saves == 2
    assert second_conf["plugin_set"] == ["OldName", "b"]
    # The failed save never committed, so only the already-committed profile is
    # rolled back and refreshed.
    assert second_conf.saves == 1
    assert refreshed_scopes == [("profile-a", ["OldName", "a"])]


@pytest.mark.asyncio
async def test_plugin_rename_profile_save_cancellation_keeps_old_allowlist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class CancellingConfig(dict):
        def __init__(self, path: Path, plugin_set: list[Any]) -> None:
            super().__init__(plugin_set=plugin_set)
            self.config_path = str(path)
            self.saves = 0

        async def save_config_async(self, replace_config: dict | None = None) -> bool:
            self.saves += 1
            raise asyncio.CancelledError

    config_path = tmp_path / "config"
    config_path.mkdir()
    default_conf = CancellingConfig(config_path / "default.json", ["*"])
    profile_conf = CancellingConfig(config_path / "profile.json", ["OldName", "other"])
    config_manager = SimpleNamespace(
        confs={"default": default_conf, "profile": profile_conf}
    )
    monkeypatch.setattr(
        LogManager,
        "_plugin_log_levels_path",
        MagicMock(return_value=tmp_path / "plugin_log_levels.json"),
    )
    monkeypatch.setattr(LogManager, "_plugin_level_overrides", {})
    monkeypatch.setattr(LogManager, "_plugin_logger_names", set())
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(
            Any,
            SimpleNamespace(
                refresh_command_catalogs=lambda: None,
                refresh_command_catalog_scope=lambda config_id, plugin_names: None,
            ),
        ),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(astrbot_config_mgr=config_manager),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    with pytest.raises(asyncio.CancelledError):
        await lifecycle._migrate_renamed_plugin_state(old, new)

    assert profile_conf["plugin_set"] == ["OldName", "other"]
    assert default_conf["plugin_set"] == ["*"]
    assert profile_conf.saves == 1
    assert default_conf.saves == 0


@pytest.mark.asyncio
async def test_plugin_rename_restores_profile_after_cancelled_committed_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class DelayedConfig(dict):
        def __init__(self, path: Path, plugin_set: list[Any]) -> None:
            super().__init__(plugin_set=plugin_set)
            self.config_path = str(path)
            self.saves = 0
            self.started = asyncio.Event()
            self.release_save: asyncio.Event | None = None

        async def save_config_async(self, replace_config: dict | None = None) -> bool:
            self.saves += 1
            if self.release_save is not None:
                self.started.set()
                await self.release_save.wait()
                self.release_save = None
            if replace_config:
                self.update(replace_config)
            return True

    config_path = tmp_path / "config"
    config_path.mkdir()
    default_conf = DelayedConfig(config_path / "default.json", ["*"])
    profile_conf = DelayedConfig(config_path / "profile.json", ["OldName", "other"])
    release_save = asyncio.Event()
    profile_conf.release_save = release_save
    config_manager = SimpleNamespace(
        confs={"default": default_conf, "profile": profile_conf}
    )
    monkeypatch.setattr(
        LogManager,
        "_plugin_log_levels_path",
        MagicMock(return_value=tmp_path / "plugin_log_levels.json"),
    )
    monkeypatch.setattr(LogManager, "_plugin_level_overrides", {})
    monkeypatch.setattr(LogManager, "_plugin_logger_names", set())
    refreshed_scopes: list[tuple[str, list[str] | None]] = []
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(
            Any,
            SimpleNamespace(
                refresh_command_catalogs=lambda: None,
                refresh_command_catalog_scope=lambda config_id, plugin_names: (
                    refreshed_scopes.append((config_id, plugin_names))
                ),
            ),
        ),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(astrbot_config_mgr=config_manager),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    task = asyncio.create_task(lifecycle._migrate_renamed_plugin_state(old, new))
    await profile_conf.started.wait()
    task.cancel()
    await asyncio.sleep(0)
    release_save.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert profile_conf["plugin_set"] == ["OldName", "other"]
    assert default_conf["plugin_set"] == ["*"]
    assert profile_conf.saves == 2
    assert default_conf.saves == 0
    assert refreshed_scopes == [("profile", ["OldName", "other"])]


@pytest.mark.asyncio
async def test_plugin_rename_migrates_session_rules_and_install_sources(
    tmp_path: Path,
) -> None:
    class MemoryPreferences:
        def __init__(self) -> None:
            self.global_values: dict[str, Any] = {
                "plugin_install_sources": {
                    "OldName": {
                        "root_dir_name": "OldName",
                        "name": "OldName",
                        "marketplace_name": "OldName",
                        "repo": "https://github.com/example/oldname",
                    },
                },
            }
            self.session_values: dict[tuple[str, str], Any] = {}

        async def global_get(self, key: str, default: Any = None) -> Any:
            return copy.deepcopy(self.global_values.get(key, default))

        async def global_put(self, key: str, value: Any) -> None:
            self.global_values[key] = copy.deepcopy(value)

        async def range_get_async(
            self,
            scope: str,
            scope_id: str | None = None,
            key: str | None = None,
        ) -> list[Any]:
            return [
                SimpleNamespace(
                    scope=row_scope,
                    scope_id=row_scope_id,
                    key=row_key,
                    value=copy.deepcopy(value),
                )
                for (row_scope, row_scope_id, row_key), value in (
                    self.session_values.items()
                )
                if (scope_id is None or row_scope_id == scope_id)
                and (key is None or row_key == key)
                and row_scope == scope
            ]

        async def session_put(self, umo: str, key: str, value: Any) -> None:
            self.session_values[("umo", umo, key)] = {"val": copy.deepcopy(value)}

    umo = "aiocqhttp:FriendMessage:1"
    preferences = MemoryPreferences()
    preferences.session_values[("umo", umo, "session_plugin_config")] = {
        "val": {
            umo: {
                "enabled_plugins": ["OldName", "other"],
                "disabled_plugins": ["OldName"],
            }
        }
    }
    loader = cast(
        Any,
        SimpleNamespace(
            _plugin_config_path=str(tmp_path / "config"),
            _execution_context=SimpleNamespace(),
            unpublish_plugin=MagicMock(),
        ),
    )
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=loader,
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, preferences),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    undo = await lifecycle._migrate_renamed_plugin_state(old, new)

    assert preferences.global_values["plugin_install_sources"] == {
        "oldname": {
            "root_dir_name": "oldname",
            "name": "oldname",
            "marketplace_name": "oldname",
            "repo": "https://github.com/example/oldname",
        },
    }
    migrated = preferences.session_values[("umo", umo, "session_plugin_config")]
    assert migrated["val"][umo] == {
        "enabled_plugins": ["oldname", "other"],
        "disabled_plugins": ["oldname"],
    }

    await undo()

    assert preferences.global_values["plugin_install_sources"] == {
        "OldName": {
            "root_dir_name": "OldName",
            "name": "OldName",
            "marketplace_name": "OldName",
            "repo": "https://github.com/example/oldname",
        },
    }
    restored = preferences.session_values[("umo", umo, "session_plugin_config")]
    assert restored["val"][umo] == {
        "enabled_plugins": ["OldName", "other"],
        "disabled_plugins": ["OldName"],
    }


@pytest.mark.asyncio
async def test_directory_case_rename_migrates_conflict_whose_metadata_case_differs(
    tmp_path: Path,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class ConflictStore:
        def __init__(self) -> None:
            self.conflicts = [
                SimpleNamespace(
                    id=5,
                    config_id="",
                    conflict_key="ping",
                    handler_full_name="data.plugins.myplugin.main_ping",
                    command_id="MyPlugin:ping",
                    plugin_name="MyPlugin",
                    status="resolved",
                    resolution="renamed",
                    resolved_command="ping",
                    note="keep",
                    extra_data=None,
                    auto_generated=False,
                )
            ]

        async def list_command_conflicts(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(**vars(item)) for item in self.conflicts]

        async def update_command_conflict(
            self,
            conflict_id: int,
            *,
            handler_full_name: str,
            plugin_name: str,
            command_id: str,
        ) -> SimpleNamespace | None:
            record = next(
                (item for item in self.conflicts if item.id == conflict_id), None
            )
            if record is None:
                return None
            record.handler_full_name = handler_full_name
            record.plugin_name = plugin_name
            record.command_id = command_id
            return SimpleNamespace(**vars(record))

    database = ConflictStore()
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(tmp_path / "config"),
                _execution_context=SimpleNamespace(database=database),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="MyPlugin",
        root_dir_name="myplugin",
        module_path="data.plugins.myplugin.main",
    )
    new = StarMetadata(
        name="MyPlugin",
        root_dir_name="MyPlugin",
        module_path="data.plugins.MyPlugin.main",
    )

    undo = await lifecycle._migrate_renamed_plugin_state(old, new)

    assert [item.handler_full_name for item in database.conflicts] == [
        "data.plugins.MyPlugin.main_ping"
    ]
    assert [item.plugin_name for item in database.conflicts] == ["MyPlugin"]
    assert [item.command_id for item in database.conflicts] == ["MyPlugin:ping"]

    await undo()

    assert [item.handler_full_name for item in database.conflicts] == [
        "data.plugins.myplugin.main_ping"
    ]
    assert [item.command_id for item in database.conflicts] == ["MyPlugin:ping"]


@pytest.mark.asyncio
async def test_plugin_rename_rollback_preserves_existing_destination_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MemoryPreferences:
        async def global_get(self, _key: str, default: Any = None) -> Any:
            return default

        async def global_put(self, _key: str, _value: Any) -> None:
            return None

    class MemoryConfig(dict):
        def __init__(self, path: Path, payload: dict[str, Any]) -> None:
            super().__init__(payload)
            self.config_path = str(path)
            self.saves = 0

        async def save_config_async(self, replace_config: dict | None = None) -> bool:
            self.saves += 1
            if replace_config:
                self.update(replace_config)
            return True

    config_path = tmp_path / "config"
    config_path.mkdir()
    profile_conf = MemoryConfig(
        config_path / "profile.json",
        {
            "plugin_set": ["OldName", "oldname", "other"],
            "btw": {
                "plugin_routes": [
                    {"plugin_id": "OldName", "loop": "work"},
                    {"plugin_id": "oldname", "loop": "chat"},
                    {"plugin_id": "other", "loop": "both"},
                ],
            },
        },
    )
    config_manager = SimpleNamespace(confs={"profile": profile_conf})
    monkeypatch.setattr(
        LogManager,
        "_plugin_log_levels_path",
        MagicMock(return_value=tmp_path / "plugin_log_levels.json"),
    )
    monkeypatch.setattr(LogManager, "_plugin_level_overrides", {})
    monkeypatch.setattr(LogManager, "_plugin_logger_names", set())
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(
            Any,
            SimpleNamespace(
                refresh_command_catalogs=lambda: None,
                refresh_command_catalog_scope=lambda config_id, plugin_names: None,
            ),
        ),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(config_path),
                _execution_context=SimpleNamespace(astrbot_config_mgr=config_manager),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, MemoryPreferences()),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    undo = await lifecycle._migrate_renamed_plugin_state(old, new)

    assert profile_conf["plugin_set"] == ["oldname", "other"]
    assert profile_conf["btw"]["plugin_routes"] == [
        {"plugin_id": "oldname", "loop": "work"},
        {"plugin_id": "other", "loop": "both"},
    ]

    await undo()

    assert profile_conf["plugin_set"] == ["OldName", "oldname", "other"]
    assert profile_conf["btw"]["plugin_routes"] == [
        {"plugin_id": "OldName", "loop": "work"},
        {"plugin_id": "other", "loop": "both"},
        {"plugin_id": "oldname", "loop": "chat"},
    ]


@pytest.mark.asyncio
async def test_install_plugin_from_file_replaces_failed_residue_with_stale_metadata(
    plugin_manager_pm: PluginManager,
    local_updator: Path,
    monkeypatch,
    tmp_path: Path,
):
    zip_file_path = tmp_path / "helloworld_residue.zip"
    _write_plugin_archive(zip_file_path, version="2.0.0")
    metadata_path = local_updator / "metadata.yaml"
    metadata = yaml.safe_load(metadata_path.read_text(encoding="utf-8"))
    metadata["name"] = "stale_plugin_name"
    metadata_path.write_text(yaml.safe_dump(metadata), encoding="utf-8")
    plugin_manager_pm.loader._failed_plugins[TEST_PLUGIN_DIR] = {
        "name": "stale_plugin_name",
        "root_dir_name": TEST_PLUGIN_DIR,
        "error": "previous install failed",
    }
    monkeypatch.setattr(plugin_manager_pm.lifecycle, "terminate_plugin", AsyncMock())
    begin_rename = AsyncMock()
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_begin_rename",
        begin_rename,
    )

    async def load_plugin(**kwargs):
        plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
            cast(StarMetadata, MockStar())
        )
        return True, None

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_load_unlocked",
        AsyncMock(side_effect=load_plugin),
    )

    result = await plugin_manager_pm.lifecycle.install_plugin_from_file(
        str(zip_file_path)
    )

    assert result is not None
    assert result["name"] == TEST_PLUGIN_NAME
    assert yaml.safe_load(metadata_path.read_text())["version"] == "2.0.0"
    begin_rename.assert_not_awaited()


@pytest.mark.asyncio
async def test_install_plugin_from_file_restores_previous_files_on_reload_failure(
    plugin_manager_pm: PluginManager,
    local_updator: Path,
    monkeypatch,
    tmp_path: Path,
):
    zip_file_path = tmp_path / "plugin_upload_helloworld_v2.zip"
    _write_plugin_archive(zip_file_path, version="2.0.0")
    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
        cast(StarMetadata, MockStar())
    )
    marker = local_updator / "obsolete.py"
    marker.write_text("old code", encoding="utf-8")
    staging = tmp_path / "plugin-staging"
    staging.mkdir()
    monkeypatch.setattr(
        "astrbot.core.star.plugin_package_installer.get_astrbot_system_tmp_path",
        lambda: str(staging),
    )

    reload_plugin = AsyncMock(side_effect=[(False, "load failed"), (True, None)])
    monkeypatch.setattr(plugin_manager_pm.lifecycle, "terminate_plugin", AsyncMock())
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_reload_unlocked",
        reload_plugin,
    )

    with pytest.raises(Exception, match="load failed"):
        await plugin_manager_pm.lifecycle.install_plugin_from_file(str(zip_file_path))

    assert marker.exists()
    assert marker.read_text(encoding="utf-8") == "old code"
    metadata = yaml.safe_load((local_updator / "metadata.yaml").read_text())
    assert metadata["version"] == "1.0.0"
    assert reload_plugin.await_count == 2


@pytest.fixture
def discovery_plugins(plugin_manager_pm, monkeypatch, tmp_path):
    """Isolate both plugin roots and let tests change access between scans."""
    pm = plugin_manager_pm
    reserved_path = str(tmp_path / "reserved")
    pm.loader._reserved_plugin_path = reserved_path
    pm.lifecycle._reserved_plugin_path = reserved_path
    _use_memory_preferences(pm, monkeypatch)
    store = Path(pm.loader._plugin_store_path)
    monkeypatch.syspath_prepend(str(store.parents[1]))
    errors: dict[Path, type[OSError]] = {}

    def check_access(method):
        def checked(path, *args, **kwargs):
            if path in errors:
                # Discovery must identify the failing path even if the OS omits it.
                raise errors[path]("Access denied")
            return method(path, *args, **kwargs)

        return checked

    monkeypatch.setattr(Path, "stat", check_access(Path.stat))
    monkeypatch.setattr(Path, "lstat", check_access(Path.lstat))
    monkeypatch.setattr(Path, "iterdir", check_access(Path.iterdir))
    _clear_plugin_runtime_state(pm.catalog.runtime_catalogs)
    yield pm, store, errors
    _clear_module_cache()
    _clear_plugin_runtime_state(pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_rescan_expires_only_stale_plugin_discovery_failures(discovery_plugins):
    pm, store, errors = discovery_plugins
    builtin = Path(pm.loader._reserved_plugin_path) / "builtin"
    for directory in (store / "first", store / "second", builtin):
        directory.mkdir(parents=True)
        errors[directory / "main.py"] = PermissionError
    pm.loader._failed_plugins["unrelated"] = {"error": "Import failed"}
    assert not (await pm.lifecycle.load())[0]
    assert set(pm.loader._failed_plugins) == {"first", "second", "builtin", "unrelated"}
    assert (
        str(store / "second" / "main.py")
        in pm.loader._failed_plugins["second"]["error"]
    )

    errors.clear()
    success, error = await pm.lifecycle.reload_failed_plugin("first")
    assert not success and "first" in error and "PermissionError" not in error
    assert set(pm.loader._failed_plugins) == {"second", "builtin", "unrelated"}

    # Losing access to the root or a single directory must preserve only known failures.
    errors[store / "first"] = PermissionError
    for path in (store, store / "second"):
        errors[path] = PermissionError
        success, error = await pm.lifecycle.load()
        assert not success and str(path) in error
        assert set(pm.loader._failed_plugins) == {"second", "unrelated"}
        success, error = await pm.lifecycle.reload_failed_plugin("second")
        assert not success and "PermissionError" in error
        assert "second" in pm.loader._failed_plugins
        if path == store / "second":
            with pytest.raises(Exception, match="Access denied"):
                await pm.lifecycle.uninstall_failed_plugin("second")
            assert "second" in pm.loader._failed_plugins
        del errors[path]

    errors.clear()
    assert await pm.lifecycle.load() == (True, None)
    assert pm.loader._failed_plugins == {"unrelated": {"error": "Import failed"}}
    assert "PermissionError" not in pm.loader.failure_info


@pytest.mark.asyncio
async def test_discovery_failure_marker_survives_rollback_snapshot(discovery_plugins):
    pm, store, errors = discovery_plugins
    missing = store / "missing_main"
    missing.mkdir()
    (missing / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "missing_main",
                "author": "Test",
                "desc": "Missing main module",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    errors[missing / "main.py"] = PermissionError
    assert not (await pm.lifecycle.load())[0]
    assert isinstance(
        pm.loader._failed_plugins["missing_main"],
        loader_module._PluginDiscoveryFailure,
    )

    errors.clear()
    snapshot = pm.loader.failed_plugin("missing_main")
    assert isinstance(snapshot, loader_module._PluginDiscoveryFailure)
    all_snapshots = pm.loader.failed_plugins()
    assert isinstance(
        all_snapshots["missing_main"],
        loader_module._PluginDiscoveryFailure,
    )
    pm.loader.restore_failed_plugin_record("missing_main", snapshot)
    assert isinstance(
        pm.loader._failed_plugins["missing_main"],
        loader_module._PluginDiscoveryFailure,
    )

    success, error = await pm.lifecycle.reload_failed_plugin("missing_main")
    assert not success
    assert error == "No entry module found for plugin missing_main."
    assert "missing_main" not in pm.loader._failed_plugins


@pytest.mark.asyncio
async def test_failed_plugin_retry_without_entry_keeps_failure_with_healthy_siblings(
    discovery_plugins,
):
    pm, store, errors = discovery_plugins
    del errors
    _write_healthy_plugin(store / "healthy_sibling", "healthy_sibling")
    _write_healthy_plugin(
        Path(pm.loader._reserved_plugin_path) / "healthy_builtin",
        "healthy_builtin",
    )
    missing = store / "missing_main"
    missing.mkdir()
    (missing / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "missing_main",
                "author": "Test",
                "desc": "Missing main module",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    pm.loader.record_failed_install(
        dir_name="missing_main",
        plugin_path=str(missing),
        error=RuntimeError("missing entry"),
    )
    assert set(pm.loader._failed_plugins) == {"missing_main"}

    success, error = await pm.lifecycle.reload_failed_plugin("missing_main")
    assert success is False
    assert error == "No entry module found for plugin missing_main."
    assert "missing_main" in pm.loader._failed_plugins

    success, error = await pm.lifecycle.load(specified_dir_name="missing_main")
    assert success is False
    assert error == "No entry module found for plugin missing_main."

    success, error = await pm.lifecycle.load(
        specified_module_path="data.plugins.missing_main.main",
    )
    assert success is False
    assert error == "No entry module found for plugin data.plugins.missing_main.main."
    assert "missing_main" in pm.loader._failed_plugins
    assert pm.catalog.runtime_catalogs.plugins.get_by_name("missing_main") is None


@pytest.mark.asyncio
async def test_targeted_user_load_ignores_same_name_healthy_builtin(
    discovery_plugins,
):
    pm, store, _ = discovery_plugins
    plugin_name = "shared_name"
    metadata_only = store / plugin_name
    metadata_only.mkdir()
    (metadata_only / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": plugin_name,
                "author": "Test",
                "desc": "Metadata-only user plugin",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    _write_healthy_plugin(
        Path(pm.loader._reserved_plugin_path) / plugin_name,
        plugin_name,
    )

    success, error = await pm.lifecycle.load(specified_dir_name=plugin_name)

    assert success is False
    assert error == f"No entry module found for plugin {plugin_name}."
    assert pm.catalog.runtime_catalogs.plugins.get_by_name(plugin_name) is None
    assert (
        pm.catalog.runtime_catalogs.plugins.get_by_module(
            f"astrbot.builtin_stars.{plugin_name}.main"
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved", [False, True])
async def test_plugin_discovery_failure_is_isolated_and_retryable(
    discovery_plugins, reserved
):
    pm, store, errors = discovery_plugins
    (store / "empty").mkdir()
    (store / "notes.txt").touch()
    errors[store / "notes.txt"] = OSError
    healthy = store / TEST_PLUGIN_DIR
    blocked = store / "broken_plugin"
    target = "data.plugins.broken_plugin.main"
    if reserved:
        # Retrying a built-in must leave the same-named user plugin untouched.
        blocked = Path(pm.loader._reserved_plugin_path) / healthy.name
        target = f"astrbot.builtin_stars.{blocked.name}.main"
        await pm.loader._preferences.global_put("inactivated_plugins", [target])
    for directory, name in (
        (healthy, healthy.name),
        (blocked, "broken_plugin"),
    ):
        directory.mkdir(parents=True)
        (directory / "metadata.yaml").write_text(
            f'name: {name}\nauthor: Test\nversion: "1.0.0"\ndesc: Retry test\n',
            encoding="utf-8",
        )
        (directory / "main.py").write_text(
            "from astrbot.api.star import Star\nclass Main(Star): pass\n",
            encoding="utf-8",
        )
    errors[blocked / "main.py"] = PermissionError
    success, error = await pm.lifecycle.load()
    assert not success and "PermissionError" in error
    assert set(pm.loader._failed_plugins) == {blocked.name}
    user_path = f"data.plugins.{healthy.name}.main"
    user = pm.catalog.runtime_catalogs.plugins.get_by_module(user_path)
    assert user is not None
    assert not (await pm.lifecycle.reload_failed_plugin(blocked.name))[0]
    message = pm.loader._failed_plugins[blocked.name]["error"]
    assert "PermissionError" in message and str(blocked / "main.py") in message

    errors.clear()
    assert await pm.lifecycle.reload_failed_plugin(blocked.name) == (True, None)
    assert pm.catalog.runtime_catalogs.plugins.get_by_module(user_path) is user
    target_metadata = pm.catalog.runtime_catalogs.plugins.get_by_module(target)
    assert target_metadata is not None
    assert target_metadata.reserved is reserved
    assert not pm.loader._failed_plugins


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency_install_fails", [False, True])
async def test_reload_failed_plugin_dependency_install_flow(
    plugin_manager_pm: PluginManager,
    local_updator: Path,
    monkeypatch,
    dependency_install_fails: bool,
):
    _write_requirements(local_updator)
    plugin_manager_pm.loader._failed_plugins[TEST_PLUGIN_DIR] = {"error": "init fail"}
    events = []
    _mock_missing_requirements(monkeypatch, {"networkx"})

    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        _build_dependency_install_mock(events, dependency_install_fails),
    )

    def mock_load_and_register(*args, **kwargs):
        plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
            cast(StarMetadata, MockStar())
        )
        return _build_load_mock(events)(*args, **kwargs)

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "_load_unlocked", mock_load_and_register
    )

    if dependency_install_fails:
        with pytest.raises(PluginDependencyInstallError, match="pip failed"):
            await plugin_manager_pm.lifecycle.reload_failed_plugin(TEST_PLUGIN_DIR)
        assert len(events) == 1
        _assert_dependency_install_event_matches(
            events[0],
            expected_original_path=local_updator / "requirements.txt",
            expected_content="networkx\n",
        )
    else:
        await plugin_manager_pm.lifecycle.reload_failed_plugin(TEST_PLUGIN_DIR)
        assert len(events) == 2
        _assert_dependency_install_event_matches(
            events[0],
            expected_original_path=local_updator / "requirements.txt",
            expected_content="networkx\n",
        )
        assert events[1] == ("load", TEST_PLUGIN_DIR)


@pytest.mark.asyncio
async def test_failed_reload_keeps_live_plugin_catalog_and_extension_generation(
    plugin_manager_pm: PluginManager, monkeypatch
):
    """A failed staged reload must leave the published generation executable."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "staged_plugin"
    module_path = f"data.plugins.{plugin_name}.main"
    metadata = StarMetadata(
        name=plugin_name,
        root_dir_name=plugin_name,
        module_path=module_path,
    )
    catalogs = plugin_manager_pm.catalog.runtime_catalogs
    catalogs.plugins.publish(metadata)

    async def handler(*_args: object) -> None:
        return None

    handler_metadata = StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name=f"{module_path}.handler",
        handler_name="handler",
        handler_module_path=module_path,
        handler=handler,
        event_filters=[],
    )
    catalogs.handlers.append(handler_metadata)
    tool = FunctionTool(
        name="staged_plugin_tool",
        description="test tool",
        parameters={"type": "object", "properties": {}},
        handler_module_path=f"{module_path}.tools.test",
    )
    catalogs.tools.func_list.append(tool)

    class ExistingProvider:
        pass

    ExistingProvider.__module__ = f"{module_path}.provider"
    catalogs.providers.register(
        ProviderAdapterDescriptor.create(
            type="staged-plugin-provider",
            desc="existing provider",
            provider_type=ProviderType.CHAT_COMPLETION,
            default_config_tmpl=None,
            provider_display_name=None,
        ),
        ExistingProvider,
        module_path=ExistingProvider.__module__,
    )

    class ExistingPlatform:
        pass

    ExistingPlatform.__module__ = f"{module_path}.platform"
    catalogs.platforms.register(
        PlatformAdapterDescriptor.create(
            name="staged-plugin-platform",
            description="existing platform",
            default_config_tmpl=None,
            adapter_display_name=None,
            logo_path=None,
            support_streaming_message=True,
            i18n_resources=None,
            config_metadata=None,
        ),
        ExistingPlatform,
        module_path=ExistingPlatform.__module__,
    )

    staged_sync_flags: list[bool] = []

    async def failed_staged_load(self, **kwargs):
        staged_sync_flags.append(kwargs["sync_command_configs_after_load"])
        replacement = StarMetadata(
            name=plugin_name,
            root_dir_name=plugin_name,
            module_path=module_path,
        )
        self._catalog.plugins.publish(replacement)
        self._catalog.runtime_catalogs.handlers.append(
            StarHandlerMetadata(
                event_type=EventType.AdapterMessageEvent,
                handler_full_name=f"{module_path}.replacement",
                handler_name="replacement",
                handler_module_path=module_path,
                handler=handler,
                event_filters=[],
            )
        )
        self._catalog.runtime_catalogs.tools.func_list.append(
            FunctionTool(
                name="replacement_tool",
                description="replacement tool",
                parameters={"type": "object", "properties": {}},
                handler_module_path=module_path,
            )
        )
        return False, "replacement initialize failed"

    terminate_plugin = AsyncMock()
    promote_extension = AsyncMock()
    monkeypatch.setattr(PluginRuntimeLoader, "load", failed_staged_load)
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "terminate_plugin", terminate_plugin
    )
    monkeypatch.setattr(
        type(plugin_manager_pm.extensions),
        "promote_staged_generation",
        promote_extension,
    )

    try:
        success, error = await plugin_manager_pm.lifecycle.reload(plugin_name)

        assert success is False
        assert error == "replacement initialize failed"
        assert catalogs.plugins.get_by_module(module_path) is metadata
        assert list(catalogs.handlers) == [handler_metadata]
        assert catalogs.tools.func_list == [tool]
        assert catalogs.providers.get("staged-plugin-provider") is not None
        assert catalogs.platforms.get("staged-plugin-platform") is not None
        assert staged_sync_flags == [False]
        terminate_plugin.assert_not_awaited()
        promote_extension.assert_not_awaited()
    finally:
        catalogs.providers.unregister_module(ExistingProvider.__module__)
        catalogs.platforms.unregister_module(ExistingPlatform.__module__)
        _clear_plugin_runtime_state(catalogs)


@pytest.mark.asyncio
async def test_turn_plugin_toggles_llm_tools_from_plugin_child_module(
    plugin_manager_pm: PluginManager,
    monkeypatch,
):
    plugin = StarMetadata(
        name="demo_plugin",
        root_dir_name="demo_plugin",
        module_path="data.plugins.demo_plugin.main",
    )
    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(plugin)
    plugin_tool = FunctionTool(
        name="plugin_search",
        description="plugin search",
        parameters={"type": "object", "properties": {}},
        handler_module_path="data.plugins.demo_plugin.main.tools.search",
    )
    other_tool = FunctionTool(
        name="other_search",
        description="other search",
        parameters={"type": "object", "properties": {}},
        handler_module_path="data.plugins.other_plugin.main.tools.search",
    )
    tool_manager = plugin_manager_pm.catalog.runtime_catalogs.tools
    original_func_list = tool_manager.func_list
    tool_manager.func_list = [plugin_tool, other_tool]
    preferences = {
        "inactivated_plugins": [],
        "inactivated_llm_tools": [],
    }

    async def mock_global_get(key, default=None):
        return preferences.get(key, default)

    async def mock_global_put(key, value):
        preferences[key] = value

    async def mock_terminate(star_metadata):
        assert star_metadata is plugin

    transition_order = []

    async def mock_deactivate(_coordinator, star_metadata, *, reason, release=False):
        assert star_metadata is plugin
        assert reason == "disable"
        assert release is False
        transition_order.append("drain")

    async def ordered_terminate(star_metadata):
        await mock_terminate(star_metadata)
        transition_order.append("terminate")

    async def mock_reload(plugin_name):
        assert plugin_name == plugin.root_dir_name
        plugin.activated = True
        return True, None

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle._preferences, "global_get", mock_global_get
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle._preferences, "global_put", mock_global_put
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "terminate_plugin",
        ordered_terminate,
    )
    monkeypatch.setattr(
        type(plugin_manager_pm.extensions),
        "deactivate",
        mock_deactivate,
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_reload_unlocked",
        mock_reload,
    )

    try:
        await plugin_manager_pm.lifecycle.turn_off_plugin(plugin.root_dir_name)

        assert plugin_tool.active is False
        assert other_tool.active is True
        assert preferences["inactivated_plugins"] == [plugin.module_path]
        assert preferences["inactivated_llm_tools"] == [plugin_tool.name]
        assert plugin.activated is False
        assert transition_order == ["drain", "terminate"]
        cast(
            Any,
            plugin_manager_pm.loader._execution_context,
        )._platform_manager.refresh_registered_commands.assert_awaited_once()

        await plugin_manager_pm.lifecycle.turn_on_plugin(plugin.root_dir_name)

        assert plugin_tool.active is True
        assert other_tool.active is True
        assert preferences["inactivated_plugins"] == []
        assert preferences["inactivated_llm_tools"] == []
    finally:
        tool_manager.func_list = original_func_list
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_load_reports_unregistered_plugin_without_index_error(
    plugin_manager_pm: PluginManager, monkeypatch
):
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_root = Path(plugin_manager_pm.packages.store_path).parents[1]
    plugin_name = "broken_plugin"
    plugin_path = Path(plugin_manager_pm.packages.store_path) / plugin_name
    plugin_path.mkdir(parents=True)
    (plugin_path / "metadata.yaml").write_text(
        yaml.dump(
            {
                "name": plugin_name,
                "author": "AstrBot Team",
                "desc": "Broken test plugin",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    (plugin_path / "main.py").write_text("VALUE = 1\n", encoding="utf-8")

    async def mock_global_get(key, default=None):
        del key
        return default

    async def mock_sync_command_configs():
        return None

    monkeypatch.syspath_prepend(str(plugin_root))
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle._preferences, "global_get", mock_global_get
    )
    monkeypatch.setattr(
        loader_module, "sync_command_configs", mock_sync_command_configs
    )

    try:
        success, error = await plugin_manager_pm.lifecycle.load(
            specified_dir_name=plugin_name
        )
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
        _clear_module_cache()

    assert success is False
    assert error is not None
    assert "未声明 Star 类" in error
    assert "继承自 Star 的插件主类" in error
    assert "list index out of range" not in error
    assert plugin_name in plugin_manager_pm.loader._failed_plugins


@pytest.mark.asyncio
async def test_failed_plugin_record_redacts_error_and_traceback(
    plugin_manager_pm: PluginManager,
):
    plugin_path = Path(plugin_manager_pm.packages.store_path) / "broken"
    plugin_path.mkdir(parents=True, exist_ok=True)
    secret_error = RuntimeError(
        "password=top-secret https://internal.example.test/private/config"
    )
    try:
        raise secret_error
    except RuntimeError as exc:
        record = plugin_manager_pm.loader._build_failed_plugin_record(
            root_dir_name="broken",
            plugin_dir_path=str(plugin_path),
            reserved=False,
            error=exc,
            error_trace=traceback.format_exc(),
        )

    assert "top-secret" not in record["error"]
    assert "internal.example.test" not in record["error"]
    assert "top-secret" not in record["traceback"]
    assert "internal.example.test" not in record["traceback"]


@pytest.mark.asyncio
async def test_ensure_plugin_requirements_reraises_cancelled_error(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    _write_requirements(local_updator)
    _mock_missing_requirements(monkeypatch, {"networkx"})

    async def mock_install_requirements(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        mock_install_requirements,
    )

    with pytest.raises(asyncio.CancelledError):
        await plugin_manager_pm.packages.ensure_requirements(
            str(local_updator),
            TEST_PLUGIN_DIR,
        )


@pytest.mark.asyncio
async def test_ensure_plugin_requirements_wraps_generic_dependency_install_failure(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    _write_requirements(local_updator)
    _mock_missing_requirements(monkeypatch, {"networkx"})

    async def mock_install_requirements(*args, **kwargs):
        raise RuntimeError("pip failed")

    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        mock_install_requirements,
    )

    with pytest.raises(PluginDependencyInstallError, match="pip failed") as exc_info:
        await plugin_manager_pm.packages.ensure_requirements(
            str(local_updator),
            TEST_PLUGIN_DIR,
        )

    assert exc_info.value.plugin_label == TEST_PLUGIN_DIR
    assert exc_info.value.requirements_path == str(local_updator / "requirements.txt")
    assert isinstance(exc_info.value.__cause__, RuntimeError)


@pytest.mark.asyncio
async def test_ensure_plugin_requirements_wraps_pip_install_error(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    _write_requirements(local_updator)
    _mock_missing_requirements(monkeypatch, {"networkx"})

    async def mock_install_requirements(*args, **kwargs):
        raise PipInstallError("install failed", code=2)

    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        mock_install_requirements,
    )

    with pytest.raises(
        PluginDependencyInstallError, match="install failed"
    ) as exc_info:
        await plugin_manager_pm.packages.ensure_requirements(
            str(local_updator),
            TEST_PLUGIN_DIR,
        )

    assert isinstance(exc_info.value.__cause__, PipInstallError)


@pytest.mark.asyncio
async def test_ensure_plugin_requirements_logs_requirements_file_install_for_missing_dependencies(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    _write_requirements(local_updator)
    _mock_missing_requirements(monkeypatch, {"networkx"})
    logged_lines = []

    async def mock_install_requirements(*args, **kwargs):
        return None

    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        mock_install_requirements,
    )
    monkeypatch.setattr(
        runtime_common_module.logger,
        "info",
        lambda line, *args: logged_lines.append(line % args if args else line),
    )

    await plugin_manager_pm.packages.ensure_requirements(
        str(local_updator),
        TEST_PLUGIN_DIR,
    )

    assert any("按 requirements.txt 安装" in line for line in logged_lines)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version_mismatch_names", "expected_allow_target_upgrade"),
    [
        (set(), False),
        ({"networkx"}, True),
    ],
)
async def test_ensure_plugin_requirements_sets_target_upgrade_based_on_version_mismatch(
    plugin_manager_pm: PluginManager,
    local_updator: Path,
    monkeypatch,
    version_mismatch_names,
    expected_allow_target_upgrade: bool,
):
    _write_requirements(local_updator)
    _mock_missing_requirements_plan(
        monkeypatch,
        {"networkx"},
        ["networkx"],
        version_mismatch_names=version_mismatch_names,
    )
    observed_calls = []

    async def mock_install_requirements(*args, **kwargs):
        observed_calls.append(kwargs)

    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        mock_install_requirements,
    )

    await plugin_manager_pm.packages.ensure_requirements(
        str(local_updator),
        TEST_PLUGIN_DIR,
    )

    assert len(observed_calls) == 1
    assert observed_calls[0]["allow_target_upgrade"] is expected_allow_target_upgrade


@pytest.mark.asyncio
async def test_import_plugin_prefers_installed_dependencies_before_first_import(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("networkx\n", encoding="utf-8")
    events = []
    sentinel_module = object()

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "prefer_installed_dependencies",
        lambda requirements_path: events.append(("prefer", requirements_path)),
    )
    monkeypatch.setattr(
        loader_module,
        "plan_missing_requirements_install",
        lambda requirements_path: MissingRequirementsPlan(
            missing_names=frozenset(),
            install_lines=(),
            version_mismatch_names=frozenset(),
        ),
    )

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        del globals, locals, level
        events.append(("import", name, tuple(fromlist)))
        return sentinel_module

    monkeypatch.setattr(loader_module, "import_module", fake_import)

    imported_module = await plugin_manager_pm.loader.import_with_dependency_recovery(
        path="data.plugins.helloworld.main",
        module_str="main",
        root_dir_name=TEST_PLUGIN_DIR,
        requirements_path=str(requirements_path),
    )

    assert imported_module is sentinel_module
    assert events == [
        ("prefer", str(requirements_path)),
        ("import", "data.plugins.helloworld.main", ("main",)),
    ]


@pytest.mark.asyncio
async def test_import_plugin_logs_error_when_missing_requirements_are_skipped_on_import(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("melon-lua>=5.3.0\n", encoding="utf-8")
    events = []
    errors = []
    sentinel_module = object()

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "prefer_installed_dependencies",
        lambda requirements_path: events.append(("prefer", requirements_path)),
    )
    monkeypatch.setattr(
        loader_module,
        "plan_missing_requirements_install",
        lambda requirements_path: MissingRequirementsPlan(
            missing_names=frozenset({"melon-lua"}),
            install_lines=("melon-lua>=5.3.0",),
            version_mismatch_names=frozenset(),
        ),
    )
    monkeypatch.setattr(
        loader_module.logger,
        "error",
        lambda msg, *args, **kwargs: errors.append(msg % args if args else msg),
    )

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        del globals, locals, level
        events.append(("import", name, tuple(fromlist)))
        return sentinel_module

    monkeypatch.setattr(loader_module, "import_module", fake_import)

    imported_module = await plugin_manager_pm.loader.import_with_dependency_recovery(
        path="data.plugins.helloworld.main",
        module_str="main",
        root_dir_name=TEST_PLUGIN_DIR,
        requirements_path=str(requirements_path),
    )

    assert imported_module is sentinel_module
    assert events == [
        ("prefer", str(requirements_path)),
        ("import", "data.plugins.helloworld.main", ("main",)),
    ]
    assert len(errors) == 1
    assert TEST_PLUGIN_DIR in errors[0]
    assert "melon-lua" in errors[0]


@pytest.mark.asyncio
async def test_import_reserved_plugin_skips_preloading_user_site_dependencies(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("networkx\n", encoding="utf-8")
    events = []
    sentinel_module = object()

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "prefer_installed_dependencies",
        lambda requirements_path: events.append(("prefer", requirements_path)),
    )

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        del globals, locals, level
        events.append(("import", name, tuple(fromlist)))
        return sentinel_module

    monkeypatch.setattr(loader_module, "import_module", fake_import)

    imported_module = await plugin_manager_pm.loader.import_with_dependency_recovery(
        path="astrbot.builtin_stars.web_searcher.main",
        module_str="main",
        root_dir_name="web_searcher",
        requirements_path=str(requirements_path),
        reserved=True,
    )

    assert imported_module is sentinel_module
    assert events == [
        ("import", "astrbot.builtin_stars.web_searcher.main", ("main",)),
    ]


@pytest.mark.asyncio
async def test_import_plugin_skips_preloading_when_requirements_version_mismatch_detected(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("networkx>=3\n", encoding="utf-8")
    events = []
    sentinel_module = object()

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "prefer_installed_dependencies",
        lambda requirements_path: events.append(("prefer", requirements_path)),
    )
    monkeypatch.setattr(
        loader_module,
        "plan_missing_requirements_install",
        lambda requirements_path: MissingRequirementsPlan(
            missing_names=frozenset({"networkx"}),
            install_lines=("networkx>=3",),
            version_mismatch_names=frozenset({"networkx"}),
        ),
    )

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        del globals, locals, level
        events.append(("import", name, tuple(fromlist)))
        return sentinel_module

    monkeypatch.setattr(loader_module, "import_module", fake_import)

    imported_module = await plugin_manager_pm.loader.import_with_dependency_recovery(
        path="data.plugins.helloworld.main",
        module_str="main",
        root_dir_name=TEST_PLUGIN_DIR,
        requirements_path=str(requirements_path),
    )

    assert imported_module is sentinel_module
    assert events == [
        ("import", "data.plugins.helloworld.main", ("main",)),
    ]


@pytest.mark.asyncio
async def test_import_plugin_reinstalls_when_version_mismatch_import_fails(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("networkx>=3\n", encoding="utf-8")
    events = []
    sentinel_module = object()
    import_attempts = {"count": 0}

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "prefer_installed_dependencies",
        lambda requirements_path: events.append(("prefer", requirements_path)),
    )
    monkeypatch.setattr(
        loader_module,
        "plan_missing_requirements_install",
        lambda requirements_path: MissingRequirementsPlan(
            missing_names=frozenset({"networkx"}),
            install_lines=("networkx>=3",),
            version_mismatch_names=frozenset({"networkx"}),
        ),
    )

    async def mock_ensure_requirements(_plugin_dir_path, plugin_label):
        events.append(("reinstall", plugin_label))

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "ensure_requirements",
        mock_ensure_requirements,
    )

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        del globals, locals, level
        import_attempts["count"] += 1
        events.append(("import", name, tuple(fromlist), import_attempts["count"]))
        if import_attempts["count"] == 1:
            raise ModuleNotFoundError("networkx")
        return sentinel_module

    monkeypatch.setattr(loader_module, "import_module", fake_import)

    imported_module = await plugin_manager_pm.loader.import_with_dependency_recovery(
        path="data.plugins.helloworld.main",
        module_str="main",
        root_dir_name=TEST_PLUGIN_DIR,
        requirements_path=str(requirements_path),
    )

    assert imported_module is sentinel_module
    assert events == [
        ("import", "data.plugins.helloworld.main", ("main",), 1),
        ("reinstall", TEST_PLUGIN_DIR),
        ("import", "data.plugins.helloworld.main", ("main",), 2),
    ]


@pytest.mark.asyncio
async def test_import_plugin_skips_preloading_when_requirement_precheck_is_unavailable(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("networkx\n", encoding="utf-8")
    events = []
    sentinel_module = object()

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "prefer_installed_dependencies",
        lambda requirements_path: events.append(("prefer", requirements_path)),
    )
    monkeypatch.setattr(
        loader_module,
        "plan_missing_requirements_install",
        lambda requirements_path: None,
    )

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        del globals, locals, level
        events.append(("import", name, tuple(fromlist)))
        return sentinel_module

    monkeypatch.setattr(loader_module, "import_module", fake_import)

    imported_module = await plugin_manager_pm.loader.import_with_dependency_recovery(
        path="data.plugins.helloworld.main",
        module_str="main",
        root_dir_name=TEST_PLUGIN_DIR,
        requirements_path=str(requirements_path),
    )

    assert imported_module is sentinel_module
    assert events == [
        ("import", "data.plugins.helloworld.main", ("main",)),
    ]


@pytest.mark.asyncio
async def test_import_plugin_attempts_dependency_recovery_when_precheck_is_unavailable(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("networkx\n", encoding="utf-8")
    events = []
    sentinel_module = object()
    import_attempts = {"count": 0}

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "prefer_installed_dependencies",
        lambda requirements_path: events.append(("prefer", requirements_path)),
    )
    monkeypatch.setattr(
        loader_module,
        "plan_missing_requirements_install",
        lambda requirements_path: None,
    )

    async def unexpected_check_plugin_dept_update(*args, **kwargs):
        raise AssertionError("dependency install fallback should not run")

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "ensure_requirements",
        unexpected_check_plugin_dept_update,
    )

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        del globals, locals, level
        import_attempts["count"] += 1
        events.append(("import", name, tuple(fromlist), import_attempts["count"]))
        if import_attempts["count"] == 1:
            raise ModuleNotFoundError("networkx")
        return sentinel_module

    monkeypatch.setattr(loader_module, "import_module", fake_import)

    imported_module = await plugin_manager_pm.loader.import_with_dependency_recovery(
        path="data.plugins.helloworld.main",
        module_str="main",
        root_dir_name=TEST_PLUGIN_DIR,
        requirements_path=str(requirements_path),
    )

    assert imported_module is sentinel_module
    assert events == [
        ("import", "data.plugins.helloworld.main", ("main",), 1),
        ("prefer", str(requirements_path)),
        ("import", "data.plugins.helloworld.main", ("main",), 2),
    ]


@pytest.mark.asyncio
async def test_import_plugin_does_not_recover_from_plain_import_error(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("networkx\n", encoding="utf-8")
    events = []

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "prefer_installed_dependencies",
        lambda requirements_path: events.append(("prefer", requirements_path)),
    )
    monkeypatch.setattr(
        loader_module,
        "plan_missing_requirements_install",
        lambda requirements_path: MissingRequirementsPlan(
            missing_names=frozenset(),
            install_lines=(),
            version_mismatch_names=frozenset(),
        ),
    )

    async def unexpected_check_plugin_dept_update(*args, **kwargs):
        raise AssertionError("dependency install fallback should not run")

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "ensure_requirements",
        unexpected_check_plugin_dept_update,
    )

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        del globals, locals, level
        events.append(("import", name, tuple(fromlist)))
        raise ImportError("plugin import error")

    monkeypatch.setattr(loader_module, "import_module", fake_import)

    with pytest.raises(ImportError, match="plugin import error"):
        await plugin_manager_pm.loader.import_with_dependency_recovery(
            path="data.plugins.helloworld.main",
            module_str="main",
            root_dir_name=TEST_PLUGIN_DIR,
            requirements_path=str(requirements_path),
        )

    assert events == [
        ("prefer", str(requirements_path)),
        ("import", "data.plugins.helloworld.main", ("main",)),
    ]


@pytest.mark.asyncio
async def test_import_plugin_surfaces_unexpected_recovery_errors(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("networkx\n", encoding="utf-8")
    events = []

    def raising_prefer_installed_dependencies(requirements_path):
        events.append(("prefer", requirements_path))
        raise RuntimeError("unexpected recovery failure")

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "prefer_installed_dependencies",
        raising_prefer_installed_dependencies,
    )
    monkeypatch.setattr(
        loader_module,
        "plan_missing_requirements_install",
        lambda requirements_path: None,
    )

    async def unexpected_check_plugin_dept_update(*args, **kwargs):
        raise AssertionError("dependency install fallback should not run")

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "ensure_requirements",
        unexpected_check_plugin_dept_update,
    )

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        del globals, locals, level
        events.append(("import", name, tuple(fromlist)))
        raise ModuleNotFoundError("networkx")

    monkeypatch.setattr(loader_module, "import_module", fake_import)

    with pytest.raises(RuntimeError, match="unexpected recovery failure"):
        await plugin_manager_pm.loader.import_with_dependency_recovery(
            path="data.plugins.helloworld.main",
            module_str="main",
            root_dir_name=TEST_PLUGIN_DIR,
            requirements_path=str(requirements_path),
        )

    assert events == [
        ("import", "data.plugins.helloworld.main", ("main",)),
        ("prefer", str(requirements_path)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency_install_fails", [False, True])
async def test_update_plugin_dependency_install_flow(
    plugin_manager_pm: PluginManager,
    local_updator: Path,
    monkeypatch,
    dependency_install_fails: bool,
):
    mock_star = MockStar()
    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
        cast(StarMetadata, mock_star)
    )

    _write_requirements(local_updator)
    events = []
    _mock_missing_requirements(monkeypatch, {"networkx"})

    async def mock_update(
        plugin, proxy="", download_url="", repo_url="", *, target_dir=None
    ):
        del proxy, download_url, repo_url
        if target_dir is not None and Path(target_dir) != local_updator:
            shutil.copytree(local_updator, target_dir)
        events.append(("update", plugin.name))

    monkeypatch.setattr(plugin_manager_pm.packages._updator, "update", mock_update)
    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        _build_dependency_install_mock(events, dependency_install_fails),
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "_reload_unlocked", _build_reload_mock(events)
    )

    if dependency_install_fails:
        with pytest.raises(PluginDependencyInstallError, match="pip failed"):
            await plugin_manager_pm.lifecycle.update_plugin(TEST_PLUGIN_NAME)
        dep_event = next(event for event in events if event[0] == "deps")
        _assert_dependency_install_event_matches(
            dep_event,
            expected_original_path=local_updator / "requirements.txt",
            expected_content="networkx\n",
        )
    else:
        await plugin_manager_pm.lifecycle.update_plugin(TEST_PLUGIN_NAME)
        dep_event = next(event for event in events if event[0] == "deps")
        _assert_dependency_install_event_matches(
            dep_event,
            expected_original_path=local_updator / "requirements.txt",
            expected_content="networkx\n",
        )
        assert ("reload", TEST_PLUGIN_DIR) in events


@pytest.mark.asyncio
async def test_install_plugin_skips_dependency_install_when_no_requirements_missing(
    plugin_manager_pm: PluginManager, monkeypatch
):
    plugin_path = Path(plugin_manager_pm.packages.store_path) / TEST_PLUGIN_DIR
    events = []
    _mock_missing_requirements(monkeypatch, set())

    async def mock_install(
        repo_url: str, proxy="", download_url="", *, target_dir=None
    ):
        dest = Path(target_dir) if target_dir is not None else plugin_path
        _write_local_test_plugin(dest, repo_url)
        _write_requirements(dest)
        return str(dest)

    monkeypatch.setattr(plugin_manager_pm.packages._updator, "install", mock_install)
    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        _build_dependency_install_mock(events, False),
    )

    def mock_load_and_register(*args, **kwargs):
        plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
            cast(StarMetadata, MockStar())
        )
        return _build_load_mock(events)(*args, **kwargs)

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "_load_unlocked", mock_load_and_register
    )

    await plugin_manager_pm.lifecycle.install_plugin(TEST_PLUGIN_REPO)

    assert "deps" not in [e[0] for e in events]
    assert ("load", TEST_PLUGIN_DIR) in events


@pytest.mark.asyncio
async def test_install_plugin_runs_dependency_install_when_precheck_fails(
    plugin_manager_pm: PluginManager, monkeypatch
):
    plugin_path = Path(plugin_manager_pm.packages.store_path) / TEST_PLUGIN_DIR
    events = []

    async def mock_install(
        repo_url: str, proxy="", download_url="", *, target_dir=None
    ):
        dest = Path(target_dir) if target_dir is not None else plugin_path
        _write_local_test_plugin(dest, repo_url)
        _write_requirements(dest)
        return str(dest)

    _mock_precheck_fails(monkeypatch)
    monkeypatch.setattr(plugin_manager_pm.packages._updator, "install", mock_install)
    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        _build_dependency_install_mock(events, False),
    )

    def mock_load_and_register(*args, **kwargs):
        plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
            cast(StarMetadata, MockStar())
        )
        return _build_load_mock(events)(*args, **kwargs)

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "_load_unlocked", mock_load_and_register
    )

    await plugin_manager_pm.lifecycle.install_plugin(TEST_PLUGIN_REPO)

    dep_event = next(event for event in events if event[0] == "deps")
    _assert_dependency_install_event_matches(
        dep_event,
        expected_original_path=plugin_path / "requirements.txt",
    )
    assert ("load", TEST_PLUGIN_DIR) in events


@pytest.mark.asyncio
async def test_ensure_plugin_requirements_installs_only_missing_requirement_lines(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text(
        "aiohttp>=3.0\nboto3==1.2\nbotocore\n",
        encoding="utf-8",
    )
    events = []
    _mock_missing_requirements_plan(
        monkeypatch, {"boto3", "botocore"}, ["boto3==1.2", "botocore"]
    )

    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        _build_dependency_install_mock(events, False, capture_content=True),
    )

    await plugin_manager_pm.packages.ensure_requirements(
        str(local_updator),
        TEST_PLUGIN_DIR,
    )

    assert len(events) == 1
    kind, used_path, content = events[0]
    assert kind == "deps"
    assert used_path != str(requirements_path)
    assert content == "boto3==1.2\nbotocore\n"
    assert not Path(used_path).exists()


@pytest.mark.asyncio
async def test_ensure_plugin_requirements_creates_temp_dir_before_filtered_install(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch, tmp_path
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("boto3\n", encoding="utf-8")
    temp_dir = tmp_path / "missing-temp-dir"
    events = []
    _mock_missing_requirements_plan(monkeypatch, {"boto3"}, ["boto3"])

    monkeypatch.setattr(
        runtime_common_module,
        "get_astrbot_temp_path",
        lambda: str(temp_dir),
    )
    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        _build_dependency_install_mock(events, False, capture_content=True),
    )

    await plugin_manager_pm.packages.ensure_requirements(
        str(local_updator),
        TEST_PLUGIN_DIR,
    )

    assert temp_dir.is_dir()
    assert len(events) == 1


@pytest.mark.asyncio
async def test_ensure_plugin_requirements_falls_back_when_missing_names_have_no_install_lines(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("boto3\n", encoding="utf-8")
    events = []

    monkeypatch.setattr(
        runtime_common_module,
        "plan_missing_requirements_install",
        lambda path: MissingRequirementsPlan(
            missing_names=frozenset({"botocore"}),
            install_lines=(),
            fallback_reason="unmapped missing requirement names",
        ),
    )
    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        _build_dependency_install_mock(events, False),
    )

    await plugin_manager_pm.packages.ensure_requirements(
        str(local_updator),
        TEST_PLUGIN_DIR,
    )

    assert events == [("deps", str(requirements_path))]


@pytest.mark.asyncio
async def test_ensure_plugin_requirements_fallback_full_install_keeps_upgrade_for_version_mismatch(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("boto3>=2\n", encoding="utf-8")
    observed_calls = []

    monkeypatch.setattr(
        runtime_common_module,
        "plan_missing_requirements_install",
        lambda path: MissingRequirementsPlan(
            missing_names=frozenset({"boto3"}),
            install_lines=(),
            version_mismatch_names=frozenset({"boto3"}),
            fallback_reason="unmapped missing requirement names",
        ),
    )

    async def mock_install_requirements(*args, **kwargs):
        observed_calls.append(kwargs)

    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        mock_install_requirements,
    )

    await plugin_manager_pm.packages.ensure_requirements(
        str(local_updator),
        TEST_PLUGIN_DIR,
    )

    assert len(observed_calls) == 1
    assert observed_calls[0]["requirements_path"] == str(requirements_path)
    assert observed_calls[0]["allow_target_upgrade"] is True


@pytest.mark.asyncio
async def test_ensure_plugin_requirements_does_not_mask_install_error_when_cleanup_fails(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch, tmp_path
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("boto3\n", encoding="utf-8")
    temp_dir = tmp_path / "cleanup-fails"
    _mock_missing_requirements_plan(monkeypatch, {"boto3"}, ["boto3"])
    warning_logs = []

    async def mock_install_requirements(
        *, requirements_path: str | None = None, **kwargs
    ):
        del kwargs, requirements_path
        raise RuntimeError("pip failed")

    original_remove = os.remove

    def flaky_remove(path):
        if str(path).endswith("_plugin_requirements.txt"):
            raise OSError("cleanup failed")
        return original_remove(path)

    monkeypatch.setattr(
        runtime_common_module,
        "get_astrbot_temp_path",
        lambda: str(temp_dir),
    )
    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        mock_install_requirements,
    )
    monkeypatch.setattr(runtime_common_module.os, "remove", flaky_remove)
    monkeypatch.setattr(
        runtime_common_module.logger,
        "warning",
        lambda line, *args: warning_logs.append(line % args if args else line),
    )

    with pytest.raises(PluginDependencyInstallError, match="pip failed"):
        await plugin_manager_pm.packages.ensure_requirements(
            str(local_updator),
            TEST_PLUGIN_DIR,
        )

    assert any("删除临时插件依赖文件失败" in log for log in warning_logs)


# --- Tests for plugin_id KV cleanup logic ---


@pytest.mark.asyncio
async def test_cleanup_plugin_optional_artifacts_clears_kv_when_plugin_id_present(
    plugin_manager_pm: PluginManager, monkeypatch
):
    cleared = []

    class MockDB:
        async def clear_preferences(self, scope, scope_id):
            cleared.append((scope, scope_id))

    monkeypatch.setattr(
        plugin_manager_pm.loader._execution_context,
        "database",
        MockDB(),
    )

    await plugin_manager_pm.packages.cleanup_optional_artifacts(
        root_dir_name="test_plugin",
        plugin_label="TestPlugin",
        plugin_id="test_author/test_plugin",
        delete_config=False,
        delete_data=True,
    )

    assert cleared == [("plugin", "test_author/test_plugin")]


@pytest.mark.asyncio
async def test_cleanup_plugin_optional_artifacts_skips_kv_when_plugin_id_none(
    plugin_manager_pm: PluginManager, monkeypatch
):
    cleared = []

    class MockDB:
        async def clear_preferences(self, scope, scope_id):
            cleared.append((scope, scope_id))

    monkeypatch.setattr(
        plugin_manager_pm.loader._execution_context,
        "get_db",
        MockDB,
        raising=False,
    )

    await plugin_manager_pm.packages.cleanup_optional_artifacts(
        root_dir_name="test_plugin",
        plugin_label="TestPlugin",
        plugin_id=None,
        delete_config=False,
        delete_data=True,
    )

    assert cleared == []


@pytest.mark.asyncio
async def test_uninstall_plugin_reads_plugin_id_from_metadata(
    plugin_manager_pm: PluginManager, monkeypatch
):
    cleanup_calls = []
    transition_order = []

    mock_star = MockStar()
    mock_star.root_dir_name = TEST_PLUGIN_DIR
    mock_star.name = TEST_PLUGIN_NAME
    mock_star.module_path = "data.plugins.helloworld.main"
    mock_star.reserved = False
    mock_star.star_cls = None
    mock_star.plugin_id = "mock_author/mock_name"

    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
        cast(StarMetadata, mock_star)
    )

    async def mock_deactivate(_coordinator, plugin, *, reason, release=False):
        assert plugin is mock_star
        assert reason == "uninstall"
        assert release is True
        transition_order.append("drain")

    async def mock_terminate(_plugin):
        transition_order.append("terminate")

    monkeypatch.setattr(plugin_manager_pm.lifecycle, "terminate_plugin", mock_terminate)
    monkeypatch.setattr(
        type(plugin_manager_pm.extensions),
        "deactivate",
        mock_deactivate,
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader, "unpublish_plugin", lambda _module_path: None
    )
    monkeypatch.setattr(
        "astrbot.core.star.plugin_lifecycle.remove_dir",
        lambda p: None,
    )

    async def mock_cleanup(
        *, root_dir_name, plugin_label, plugin_id, delete_config, delete_data
    ):
        cleanup_calls.append(
            {
                "root_dir_name": root_dir_name,
                "plugin_label": plugin_label,
                "plugin_id": plugin_id,
            }
        )

    monkeypatch.setattr(
        plugin_manager_pm.packages, "cleanup_optional_artifacts", mock_cleanup
    )

    await plugin_manager_pm.lifecycle.uninstall_plugin(
        TEST_PLUGIN_NAME, delete_config=False, delete_data=True
    )

    assert transition_order == ["drain", "terminate"]

    assert len(cleanup_calls) == 1
    assert cleanup_calls[0]["plugin_id"] == "mock_author/mock_name"


@pytest.mark.asyncio
async def test_uninstall_plugin_handles_disabled_plugin_with_plugin_id(
    plugin_manager_pm: PluginManager, monkeypatch
):
    cleanup_calls = []

    mock_star = MockStar()
    mock_star.root_dir_name = TEST_PLUGIN_DIR
    mock_star.name = TEST_PLUGIN_NAME
    mock_star.module_path = "data.plugins.helloworld.main"
    mock_star.star_cls = None
    mock_star.plugin_id = "mock_author/mock_name"

    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
        cast(StarMetadata, mock_star)
    )

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "terminate_plugin", lambda p: asyncio.sleep(0)
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader, "unpublish_plugin", lambda _module_path: None
    )
    monkeypatch.setattr(
        "astrbot.core.star.plugin_lifecycle.remove_dir",
        lambda p: None,
    )

    async def mock_cleanup(
        *, root_dir_name, plugin_label, plugin_id, delete_config, delete_data
    ):
        cleanup_calls.append(
            {
                "root_dir_name": root_dir_name,
                "plugin_label": plugin_label,
                "plugin_id": plugin_id,
            }
        )

    monkeypatch.setattr(
        plugin_manager_pm.packages, "cleanup_optional_artifacts", mock_cleanup
    )

    await plugin_manager_pm.lifecycle.uninstall_plugin(
        TEST_PLUGIN_NAME, delete_config=False, delete_data=True
    )

    assert len(cleanup_calls) == 1
    assert cleanup_calls[0]["plugin_id"] == "mock_author/mock_name"


@pytest.mark.asyncio
async def test_uninstall_failed_plugin_rejects_nested_path(plugin_manager_pm):
    pm = plugin_manager_pm
    name = "other_plugin/nested"
    pm.loader._failed_plugins[name] = {"error": "Import failed"}
    with pytest.raises(ValueError):
        await pm.lifecycle.uninstall_failed_plugin(name)
    assert name in pm.loader._failed_plugins


@pytest.mark.asyncio
async def test_uninstall_failed_plugin_passes_plugin_id_from_record(
    plugin_manager_pm: PluginManager, monkeypatch
):
    cleanup_calls = []

    plugin_manager_pm.loader._failed_plugins[TEST_PLUGIN_DIR] = {
        "name": TEST_PLUGIN_NAME,
        "display_name": "Hello World",
        "plugin_id": "astrbot_team/helloworld",
    }

    monkeypatch.setattr(
        "astrbot.core.star.plugin_lifecycle.remove_dir",
        lambda p: None,
    )

    async def mock_cleanup(
        *, root_dir_name, plugin_label, plugin_id, delete_config, delete_data
    ):
        cleanup_calls.append(
            {
                "root_dir_name": root_dir_name,
                "plugin_label": plugin_label,
                "plugin_id": plugin_id,
            }
        )

    monkeypatch.setattr(
        plugin_manager_pm.packages, "cleanup_optional_artifacts", mock_cleanup
    )

    await plugin_manager_pm.lifecycle.uninstall_failed_plugin(
        TEST_PLUGIN_DIR, delete_config=False, delete_data=True
    )

    assert len(cleanup_calls) == 1
    assert cleanup_calls[0]["plugin_id"] == "astrbot_team/helloworld"


@pytest.mark.asyncio
async def test_uninstall_failed_plugin_without_plugin_id_in_record(
    plugin_manager_pm: PluginManager, monkeypatch
):
    cleanup_calls = []

    plugin_manager_pm.loader._failed_plugins[TEST_PLUGIN_DIR] = {
        "name": TEST_PLUGIN_NAME,
        "display_name": "Hello World",
    }

    monkeypatch.setattr(
        "astrbot.core.star.plugin_lifecycle.remove_dir",
        lambda p: None,
    )

    async def mock_cleanup(
        *, root_dir_name, plugin_label, plugin_id, delete_config, delete_data
    ):
        cleanup_calls.append(
            {
                "root_dir_name": root_dir_name,
                "plugin_label": plugin_label,
                "plugin_id": plugin_id,
            }
        )

    monkeypatch.setattr(
        plugin_manager_pm.packages, "cleanup_optional_artifacts", mock_cleanup
    )

    await plugin_manager_pm.lifecycle.uninstall_failed_plugin(
        TEST_PLUGIN_DIR, delete_config=False, delete_data=True
    )

    assert len(cleanup_calls) == 1
    assert cleanup_calls[0]["plugin_id"] is None


# --- reload + deactivated plugin regression tests ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("inactivated_plugins", "expected_activated"),
    [
        ([], True),
        (["data.plugins.demo_plugin.main"], False),
    ],
)
async def test_load_syncs_existing_metadata_activation_from_preferences(
    plugin_manager_pm: PluginManager,
    monkeypatch,
    inactivated_plugins: list[str],
    expected_activated: bool,
):
    """Existing plugin metadata activation follows persisted preferences."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "demo_plugin"
    module_path = f"data.plugins.{plugin_name}.main"

    class DemoPlugin:
        def __init__(self, context):
            self.context = context

    preferences = {
        "inactivated_plugins": inactivated_plugins,
        "inactivated_llm_tools": [],
        "alter_cmd": {},
    }

    async def mock_global_get(key, default=None):
        return preferences.get(key, default)

    async def mock_import_plugin_with_dependency_recovery(
        path,
        module_str,
        root_dir_name,
        requirements_path,
        *,
        reserved=False,
    ):
        del module_str, root_dir_name, requirements_path, reserved
        assert path == module_path
        return ModuleType(module_path)

    async def mock_sync_command_configs(*_args):
        return None

    def mock_load_plugin_metadata(**_kwargs):
        return StarMetadata(
            name=plugin_name,
            author="AstrBot Team",
            desc="Demo plugin",
            version="1.0.0",
            root_dir_name=plugin_name,
            module_path=module_path,
            activated=False,
        )

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle._preferences, "global_get", mock_global_get
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "discover_modules",
        lambda: [{"pname": plugin_name, "module": "main"}],
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "import_with_dependency_recovery",
        mock_import_plugin_with_dependency_recovery,
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader,
        "load_metadata",
        mock_load_plugin_metadata,
    )
    monkeypatch.setattr(
        loader_module,
        "sync_command_configs",
        mock_sync_command_configs,
    )
    _mock_star_declaration(monkeypatch, module_path, DemoPlugin)

    try:
        success, error = await plugin_manager_pm.lifecycle.load(
            specified_module_path=module_path,
        )
        registered = plugin_manager_pm.catalog.runtime_catalogs.plugins.get_by_module(
            module_path
        )

        assert success is True
        assert error is None
        assert registered is not None
        assert registered.activated is expected_activated
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_failed_reload_deactivated_plugin_keeps_stale_tools(
    plugin_manager_pm: PluginManager, monkeypatch
):
    """A failed stage never removes tools from a disabled live generation."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "demo_plugin"
    module_path = f"data.plugins.{plugin_name}.main"
    metadata = StarMetadata(
        name=plugin_name,
        root_dir_name=plugin_name,
        module_path=module_path,
        activated=False,
    )
    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(metadata)

    plugin_tool = FunctionTool(
        name="plugin_search",
        description="plugin search",
        parameters={"type": "object", "properties": {}},
        handler_module_path=f"data.plugins.{plugin_name}.main.tools.search",
    )
    tool_manager = plugin_manager_pm.catalog.runtime_catalogs.tools
    original_func_list = tool_manager.func_list
    tool_manager.func_list = [plugin_tool]

    try:
        success, _error = await plugin_manager_pm.lifecycle.reload(plugin_name)
        assert success is False
        assert tool_manager.func_list == [plugin_tool]
    finally:
        tool_manager.func_list = original_func_list
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_failed_reload_does_not_unpublish_live_module(
    plugin_manager_pm: PluginManager, monkeypatch
):
    """Staging failure must not call the destructive live unpublish path."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "demo_plugin"
    module_path = f"data.plugins.{plugin_name}.main"
    metadata = StarMetadata(
        name=plugin_name,
        root_dir_name=plugin_name,
        module_path=module_path,
        activated=True,
    )
    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(metadata)

    unbound = []

    def mock_unbind(path):
        unbound.append(path)

    monkeypatch.setattr(plugin_manager_pm.loader, "unpublish_plugin", mock_unbind)

    try:
        success, _error = await plugin_manager_pm.lifecycle.reload(plugin_name)
        assert success is False
        assert unbound == []
        assert (
            plugin_manager_pm.catalog.runtime_catalogs.plugins.get_by_module(
                module_path
            )
            is metadata
        )
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_successful_staged_reload_replaces_live_catalog(
    plugin_manager_pm: PluginManager, monkeypatch
):
    """Successful promotion replaces only the old plugin-owned declarations."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "demo_plugin"
    module_path = f"data.plugins.{plugin_name}.main"
    current = StarMetadata(
        name=plugin_name,
        root_dir_name=plugin_name,
        module_path=module_path,
    )
    catalogs = plugin_manager_pm.catalog.runtime_catalogs
    catalogs.plugins.publish(current)

    async def old_handler(*_args: object) -> None:
        return None

    old_handler_metadata = StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name=f"{module_path}.old_handler",
        handler_name="old_handler",
        handler_module_path=module_path,
        handler=old_handler,
        event_filters=[],
    )
    catalogs.handlers.append(old_handler_metadata)
    old_tool = FunctionTool(
        name="demo_plugin_tool",
        description="old tool",
        parameters={"type": "object", "properties": {}},
        handler_module_path=module_path,
    )
    catalogs.tools.func_list.append(old_tool)

    staged_catalogs = RuntimeCatalogs()
    staged_catalog = PluginCatalog(staged_catalogs)
    replacement = StarMetadata(
        name=plugin_name,
        root_dir_name=plugin_name,
        module_path=module_path,
    )
    staged_catalogs.plugins.publish(replacement)

    async def replacement_handler(*_args: object) -> None:
        return None

    replacement_handler_metadata = StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name=f"{module_path}.replacement_handler",
        handler_name="replacement_handler",
        handler_module_path=module_path,
        handler=replacement_handler,
        event_filters=[],
    )
    staged_catalogs.handlers.append(replacement_handler_metadata)
    replacement_tool = FunctionTool(
        name="demo_plugin_tool",
        description="replacement tool",
        parameters={"type": "object", "properties": {}},
        handler_module_path=module_path,
    )
    staged_catalogs.tools.func_list.append(replacement_tool)

    context = SimpleNamespace(dashboard_extensions=None)
    context._rebind_runtime_catalogs = MagicMock()
    staged = SimpleNamespace(
        metadata=replacement,
        catalog=staged_catalog,
        extensions=PluginExtensionCoordinator(DashboardExtensionRegistry()),
        execution_context=SimpleNamespace(),
        plugin_context=context,
    )

    async def stage_generation(_current):
        return staged, None

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_stage_reload_generation",
        stage_generation,
    )
    terminate_plugin = AsyncMock()
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "terminate_plugin", terminate_plugin
    )

    try:
        success, error = await plugin_manager_pm.lifecycle.reload(plugin_name)
        assert success is True
        assert error is None
        assert catalogs.plugins.get_by_module(module_path) is replacement
        assert list(catalogs.handlers) == [replacement_handler_metadata]
        assert catalogs.tools.func_list == [replacement_tool]
        terminate_plugin.assert_awaited_once_with(current)
        context._rebind_runtime_catalogs.assert_called_once_with(catalogs)
    finally:
        _clear_plugin_runtime_state(catalogs)


@pytest.mark.asyncio
async def test_staged_reload_keeps_live_module_published_during_initialize_await(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A staged initializer must never expose its module via ``sys.modules``."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "module_stage_isolation"
    module_path = f"data.plugins.{plugin_name}.main"
    plugin_path = Path(plugin_manager_pm.packages.store_path) / plugin_name
    plugin_path.mkdir()
    (plugin_path / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": plugin_name,
                "author": "AstrBot Team",
                "desc": "module stage isolation",
                "short_desc": "module stage isolation",
                "version": "1.0.0",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (plugin_path / "main.py").write_text(
        "from astrbot.api.star import Star\n\nclass LiveGeneration(Star):\n    pass\n",
        encoding="utf-8",
    )
    runtime_root = Path(plugin_manager_pm.packages.store_path).parents[1]
    monkeypatch.syspath_prepend(str(runtime_root))
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle._preferences,
        "global_get",
        AsyncMock(side_effect=lambda _key, default=None: default),
    )

    probe_name = "plugin_stage_isolation_probe"
    probe = ModuleType(probe_name)
    probe.entered = asyncio.Event()
    probe.release = asyncio.Event()
    monkeypatch.setitem(sys.modules, probe_name, probe)

    reload_task: asyncio.Task[tuple[bool, str | None]] | None = None
    try:
        success, error = await plugin_manager_pm.lifecycle.load(
            specified_dir_name=plugin_name,
        )
        assert success is True
        assert error is None
        original_module = sys.modules[module_path]
        original_metadata = plugin_manager_pm.catalog.plugins.get_by_module(module_path)

        (plugin_path / "main.py").write_text(
            "from astrbot.api.star import Star\n"
            f"from {probe_name} import entered, release\n"
            "\n"
            "class ReplacementGeneration(Star):\n"
            "    async def initialize(self):\n"
            "        entered.set()\n"
            "        await release.wait()\n"
            "\n"
            "# Deliberately changes the source size to invalidate timestamp pyc caches.\n",
            encoding="utf-8",
        )
        importlib.invalidate_caches()
        reload_task = asyncio.create_task(
            plugin_manager_pm.lifecycle.reload(plugin_name)
        )
        await asyncio.wait_for(probe.entered.wait(), timeout=1)

        assert sys.modules[module_path] is original_module
        assert (
            plugin_manager_pm.catalog.plugins.get_by_module(module_path)
            is original_metadata
        )

        probe.release.set()
        success, error = await reload_task
        assert success is True
        assert error is None
        assert sys.modules[module_path] is not original_module
        assert (
            plugin_manager_pm.catalog.plugins.get_by_module(module_path)
            is not original_metadata
        )
    finally:
        if reload_task is not None and not reload_task.done():
            probe.release.set()
            await reload_task
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
        for name in tuple(sys.modules):
            if name == f"data.plugins.{plugin_name}" or name.startswith(
                f"data.plugins.{plugin_name}."
            ):
                sys.modules.pop(name, None)


@pytest.mark.asyncio
async def test_staged_reload_does_not_share_legacy_task_registrations(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed staging must not append deprecated tasks to the live context."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "staged_task_isolation"
    module_path = f"data.plugins.{plugin_name}.main"
    current = StarMetadata(
        name=plugin_name,
        root_dir_name=plugin_name,
        module_path=module_path,
    )
    plugin_manager_pm.catalog.plugins.publish(current)
    live_context = plugin_manager_pm.loader._execution_context
    live_context._register_tasks = []
    live_context.background_tasks = set()
    registered_coroutine = None
    observed: list[bool] = []

    async def staged_load(self, **_kwargs):
        nonlocal registered_coroutine
        observed.extend(
            [
                self._execution_context._register_tasks is live_context._register_tasks,
                self._execution_context.background_tasks
                is live_context.background_tasks,
            ],
        )

        async def deprecated_task() -> None:
            await asyncio.Event().wait()

        registered_coroutine = deprecated_task()
        self._execution_context._register_tasks.append(registered_coroutine)
        self._catalog.plugins.publish(
            StarMetadata(
                name=plugin_name,
                root_dir_name=plugin_name,
                module_path=module_path,
            ),
        )
        return False, "staged initialization failed"

    monkeypatch.setattr(PluginRuntimeLoader, "load", staged_load)
    try:
        success, error = await plugin_manager_pm.lifecycle.reload(plugin_name)
        assert success is False
        assert error == "staged initialization failed"
        assert observed == [False, False]
        assert live_context._register_tasks == []
        assert live_context.background_tasks == set()
        assert registered_coroutine is not None
        assert registered_coroutine.cr_frame is None
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


def _make_staged_generation(
    plugin_name: str,
) -> tuple[StarMetadata, SimpleNamespace, StarHandlerMetadata, FunctionTool]:
    """Build a small staged package for reload transaction tests."""
    module_path = f"data.plugins.{plugin_name}.main"
    catalogs = RuntimeCatalogs()
    catalog = PluginCatalog(catalogs)
    replacement = StarMetadata(
        name=plugin_name,
        root_dir_name=plugin_name,
        module_path=module_path,
    )
    catalogs.plugins.publish(replacement)

    async def replacement_handler(*_args: object) -> None:
        return None

    handler = StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name=f"{module_path}.replacement_handler",
        handler_name="replacement_handler",
        handler_module_path=module_path,
        handler=replacement_handler,
        event_filters=[],
    )
    catalogs.handlers.append(handler)
    tool = FunctionTool(
        name=f"{plugin_name}_tool",
        description="replacement tool",
        parameters={"type": "object", "properties": {}},
        handler_module_path=module_path,
    )
    catalogs.tools.func_list.append(tool)
    context = SimpleNamespace(dashboard_extensions=None)
    context._rebind_runtime_catalogs = MagicMock()
    return (
        replacement,
        SimpleNamespace(
            metadata=replacement,
            catalog=catalog,
            extensions=PluginExtensionCoordinator(DashboardExtensionRegistry()),
            execution_context=SimpleNamespace(),
            plugin_context=context,
        ),
        handler,
        tool,
    )


@pytest.mark.asyncio
async def test_batch_reload_rolls_back_catalog_after_second_extension_promotion_fails(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure on the second promotion must restore the first package too."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    catalogs = plugin_manager_pm.catalog.runtime_catalogs
    original: list[tuple[StarMetadata, StarHandlerMetadata, FunctionTool]] = []
    staged: list[SimpleNamespace] = []
    for plugin_name in ("reload_batch_one", "reload_batch_two"):
        module_path = f"data.plugins.{plugin_name}.main"
        metadata = StarMetadata(
            name=plugin_name,
            root_dir_name=plugin_name,
            module_path=module_path,
        )
        catalogs.plugins.publish(metadata)

        async def old_handler(*_args: object) -> None:
            return None

        handler = StarHandlerMetadata(
            event_type=EventType.AdapterMessageEvent,
            handler_full_name=f"{module_path}.old_handler",
            handler_name="old_handler",
            handler_module_path=module_path,
            handler=old_handler,
            event_filters=[],
        )
        catalogs.handlers.append(handler)
        tool = FunctionTool(
            name=f"{plugin_name}_tool",
            description="old tool",
            parameters={"type": "object", "properties": {}},
            handler_module_path=module_path,
        )
        catalogs.tools.func_list.append(tool)
        original.append((metadata, handler, tool))
        _replacement, generation, _handler, _tool = _make_staged_generation(
            plugin_name,
        )
        staged.append(generation)

    async def stage_generation(_current: StarMetadata):
        return staged.pop(0), None

    promotion_calls = 0

    async def fail_second_promotion(
        _coordinator,
        _staging,
        _current,
        _replacement,
        *,
        reason,
    ) -> None:
        del reason
        nonlocal promotion_calls
        promotion_calls += 1
        if promotion_calls == 2:
            raise RuntimeError("second extension promotion failed")

    terminate_plugin = AsyncMock()
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_stage_reload_generation",
        stage_generation,
    )
    monkeypatch.setattr(
        type(plugin_manager_pm.extensions),
        "promote_staged_generation",
        fail_second_promotion,
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "terminate_plugin", terminate_plugin
    )
    try:
        success, error = await plugin_manager_pm.lifecycle.reload()
        assert success is False
        assert error == "second extension promotion failed"
        assert promotion_calls == 2
        assert [
            catalogs.plugins.get_by_module(item[0].module_path) for item in original
        ] == [item[0] for item in original]
        assert list(catalogs.handlers) == [item[1] for item in original]
        assert catalogs.tools.func_list == [item[2] for item in original]
        terminate_plugin.assert_not_awaited()
    finally:
        _clear_plugin_runtime_state(catalogs)


@pytest.mark.asyncio
async def test_reload_rolls_back_catalog_when_command_refresh_fails(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post-promotion command refresh failure cannot leave new declarations live."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "reload_refresh_failure"
    module_path = f"data.plugins.{plugin_name}.main"
    catalogs = plugin_manager_pm.catalog.runtime_catalogs
    current = StarMetadata(
        name=plugin_name,
        root_dir_name=plugin_name,
        module_path=module_path,
    )
    catalogs.plugins.publish(current)

    async def old_handler(*_args: object) -> None:
        return None

    old_metadata = StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name=f"{module_path}.old_handler",
        handler_name="old_handler",
        handler_module_path=module_path,
        handler=old_handler,
        event_filters=[],
    )
    catalogs.handlers.append(old_metadata)
    old_tool = FunctionTool(
        name=f"{plugin_name}_tool",
        description="old tool",
        parameters={"type": "object", "properties": {}},
        handler_module_path=module_path,
    )
    catalogs.tools.func_list.append(old_tool)
    _replacement, staged, _replacement_handler, _replacement_tool = (
        _make_staged_generation(plugin_name)
    )

    async def stage_generation(_current: StarMetadata):
        return staged, None

    terminate_plugin = AsyncMock()
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_stage_reload_generation",
        stage_generation,
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_refresh_command_surfaces",
        AsyncMock(side_effect=[RuntimeError("command refresh failed"), None]),
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "terminate_plugin", terminate_plugin
    )
    try:
        success, error = await plugin_manager_pm.lifecycle.reload(plugin_name)
        assert success is False
        assert error == "command refresh failed"
        assert catalogs.plugins.get_by_module(module_path) is current
        assert list(catalogs.handlers) == [old_metadata]
        assert catalogs.tools.func_list == [old_tool]
        terminate_plugin.assert_not_awaited()
    finally:
        _clear_plugin_runtime_state(catalogs)


@pytest.mark.asyncio
async def test_turn_on_plugin_after_deactivated_reload_reactivates_tools(
    plugin_manager_pm: PluginManager, monkeypatch
):
    """turn_on_plugin reactivates tools after a deactivated plugin is reloaded."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "demo_plugin"
    module_path = f"data.plugins.{plugin_name}.main"
    plugin = StarMetadata(
        name=plugin_name,
        root_dir_name=plugin_name,
        module_path=module_path,
        activated=False,
    )
    plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(plugin)

    plugin_tool = FunctionTool(
        name="plugin_search",
        description="plugin search",
        parameters={"type": "object", "properties": {}},
        handler_module_path=f"data.plugins.{plugin_name}.main.tools.search",
    )
    plugin_tool.active = False  # simulate deactivated state
    tool_manager = plugin_manager_pm.catalog.runtime_catalogs.tools
    original_func_list = tool_manager.func_list
    tool_manager.func_list = [plugin_tool]
    preferences = {
        "inactivated_plugins": [module_path],
        "inactivated_llm_tools": [plugin_tool.name],
    }

    async def mock_global_get(key, default=None):
        return preferences.get(key, default)

    async def mock_global_put(key, value):
        preferences[key] = value

    async def mock_terminate(smd):
        pass

    async def mock_reload(plugin_name_arg):
        assert plugin_name_arg == plugin_name
        plugin.activated = True
        return True, None

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle._preferences, "global_get", mock_global_get
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle._preferences, "global_put", mock_global_put
    )
    monkeypatch.setattr(plugin_manager_pm.lifecycle, "terminate_plugin", mock_terminate)
    monkeypatch.setattr(plugin_manager_pm.lifecycle, "_reload_unlocked", mock_reload)

    try:
        await plugin_manager_pm.lifecycle.turn_on_plugin(plugin_name)
        assert plugin_tool.active is True
        assert module_path not in preferences["inactivated_plugins"]
        assert plugin.activated is True
    finally:
        tool_manager.func_list = original_func_list
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_reload_rollback_cancels_only_staged_background_tasks(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed promotion must not cancel process-wide live background tasks."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "reload_task_ownership"
    module_path = f"data.plugins.{plugin_name}.main"
    current = StarMetadata(
        name=plugin_name,
        root_dir_name=plugin_name,
        module_path=module_path,
    )
    plugin_manager_pm.catalog.plugins.publish(current)
    _replacement, staged, _handler, _tool = _make_staged_generation(plugin_name)
    live_context = plugin_manager_pm.loader._execution_context
    live_task = asyncio.create_task(asyncio.Event().wait())
    staged_task = asyncio.create_task(asyncio.Event().wait())
    live_context.background_tasks = {live_task}
    staged.execution_context.background_tasks = {staged_task}

    async def stage_generation(_current: StarMetadata):
        return staged, None

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_stage_reload_generation",
        stage_generation,
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_refresh_command_surfaces",
        AsyncMock(side_effect=[RuntimeError("command refresh failed"), None]),
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "terminate_plugin",
        AsyncMock(),
    )
    try:
        success, error = await plugin_manager_pm.lifecycle.reload(plugin_name)
        assert success is False
        assert error == "command refresh failed"
        assert staged_task.done()
        assert not live_task.done()
    finally:
        for task in (staged_task, live_task):
            task.cancel()
        await asyncio.gather(staged_task, live_task, return_exceptions=True)
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_successful_reload_adopts_promoted_background_tasks(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A promoted generation must track future tasks in the live registry."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    plugin_name = "reload_task_adoption"
    module_path = f"data.plugins.{plugin_name}.main"
    current = StarMetadata(
        name=plugin_name,
        root_dir_name=plugin_name,
        module_path=module_path,
    )
    plugin_manager_pm.catalog.plugins.publish(current)
    _replacement, staged, _handler, _tool = _make_staged_generation(plugin_name)
    live_context = plugin_manager_pm.loader._execution_context
    live_tasks: set[asyncio.Task] = set()
    staged_tasks: set[asyncio.Task] = set()
    live_task = asyncio.create_task(asyncio.Event().wait())
    staged_task = asyncio.create_task(asyncio.Event().wait())
    live_tasks.add(live_task)
    staged_tasks.add(staged_task)
    live_context.background_tasks = live_tasks
    staged.execution_context.background_tasks = staged_tasks

    async def stage_generation(_current: StarMetadata):
        return staged, None

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_stage_reload_generation",
        stage_generation,
    )
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "terminate_plugin",
        AsyncMock(),
    )
    try:
        success, error = await plugin_manager_pm.lifecycle.reload(plugin_name)
        assert success is True
        assert error is None
        assert staged.execution_context.background_tasks is live_tasks
        assert staged_task in live_tasks

        staged_task.cancel()
        await asyncio.gather(staged_task, return_exceptions=True)
        assert staged_task not in live_tasks
    finally:
        for task in (staged_task, live_task):
            task.cancel()
        await asyncio.gather(staged_task, live_task, return_exceptions=True)
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_install_plugin_staging_root_does_not_shadow_the_marker_file(
    plugin_manager_pm: PluginManager, monkeypatch, tmp_path
):
    """Installing must not fail when the temp dir holds the marker file."""
    system_temp = tmp_path / "system_temp"
    system_temp.mkdir()
    marker = system_temp / ".astrbot"
    marker.write_text("", encoding="utf-8")
    monkeypatch.setattr(tempfile, "tempdir", str(system_temp))
    monkeypatch.setattr(
        "astrbot.core.star.plugin_package_installer.get_astrbot_system_tmp_path",
        get_astrbot_system_tmp_path,
    )

    events = []
    _mock_missing_requirements(monkeypatch, {"networkx"})

    async def mock_install(
        repo_url: str, proxy="", download_url="", *, target_dir=None
    ):
        staged_path = Path(target_dir)
        _write_local_test_plugin(staged_path, repo_url)
        _write_requirements(staged_path)
        return str(staged_path)

    monkeypatch.setattr(plugin_manager_pm.packages._updator, "install", mock_install)
    monkeypatch.setattr(
        plugin_manager_pm.packages._pip_installer,
        "install",
        _build_dependency_install_mock(events, False),
    )

    def mock_load_and_register(*args, **kwargs):
        plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
            cast(StarMetadata, MockStar())
        )
        return _build_load_mock(events)(*args, **kwargs)

    monkeypatch.setattr(
        plugin_manager_pm.lifecycle, "_load_unlocked", mock_load_and_register
    )

    await plugin_manager_pm.lifecycle.install_plugin(TEST_PLUGIN_REPO)

    assert marker.is_file()
    assert events[-1] == ("load", TEST_PLUGIN_DIR)


@pytest.mark.asyncio
async def test_import_plugin_uses_install_import_guard_without_deadlocking_on_install(
    plugin_manager_pm: PluginManager, local_updator: Path, monkeypatch
):
    requirements_path = local_updator / "requirements.txt"
    requirements_path.write_text("networkx\n", encoding="utf-8")
    sentinel_module = object()
    attempts = {"count": 0}
    events = []
    pip_installer = PipInstaller("")
    monkeypatch.setattr(plugin_manager_pm.packages, "_pip_installer", pip_installer)
    install_lock = pip_installer._install_lock

    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(
        loader_module,
        "plan_missing_requirements_install",
        lambda requirements_path: MissingRequirementsPlan(
            missing_names=frozenset({"networkx"}),
            install_lines=("networkx>=3",),
            version_mismatch_names=frozenset({"networkx"}),
        ),
    )

    async def mock_ensure_requirements(plugin_dir_path, plugin_label):
        del plugin_dir_path, plugin_label
        assert not install_lock.locked()
        async with install_lock:
            events.append("install")

    monkeypatch.setattr(
        plugin_manager_pm.packages,
        "ensure_requirements",
        mock_ensure_requirements,
    )

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        del name, globals, locals, fromlist, level
        assert install_lock.locked()
        attempts["count"] += 1
        events.append(f"import-{attempts['count']}")
        if attempts["count"] == 1:
            raise ModuleNotFoundError("networkx")
        return sentinel_module

    monkeypatch.setattr(loader_module, "import_module", fake_import)

    module = await plugin_manager_pm.loader.import_with_dependency_recovery(
        path="data.plugins.helloworld.main",
        module_str="main",
        root_dir_name=TEST_PLUGIN_DIR,
        requirements_path=str(requirements_path),
    )

    assert module is sentinel_module
    assert events == ["import-1", "install", "import-2"]


@pytest.mark.asyncio
async def test_reload_loads_named_installed_plugin_from_matching_directory(
    plugin_manager_pm: PluginManager, monkeypatch
):
    store = Path(plugin_manager_pm.loader._plugin_store_path)
    plugin_name = "reload_new_plugin"
    plugin_dir = store / plugin_name
    plugin_dir.mkdir()
    (plugin_dir / "main.py").write_text(
        "from astrbot.api.star import Star\n\nclass NewPlugin(Star):\n    pass\n",
        encoding="utf-8",
    )
    (plugin_dir / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": plugin_name,
                "author": "tester",
                "desc": "first load test",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    calls: list[dict[str, Any]] = []

    async def fake_load(**kwargs: Any) -> tuple[bool, str | None]:
        calls.append(kwargs)
        plugin_manager_pm.catalog.runtime_catalogs.plugins.publish(
            StarMetadata(
                name=plugin_name,
                root_dir_name=plugin_name,
                module_path=f"data.plugins.{plugin_name}.main",
            )
        )
        return True, None

    monkeypatch.setattr(plugin_manager_pm.lifecycle, "_load_unlocked", fake_load)
    try:
        assert await plugin_manager_pm.lifecycle.reload(
            plugin_name,
            load_if_missing=True,
        ) == (True, None)
        assert calls == [{"specified_dir_name": plugin_name}]
        assert (
            plugin_manager_pm.catalog.runtime_catalogs.plugins.get_by_name(plugin_name)
            is not None
        )
    finally:
        _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_reload_first_load_rejects_unknown_mismatched_and_invalid_plugins(
    plugin_manager_pm: PluginManager, monkeypatch
):
    store = Path(plugin_manager_pm.loader._plugin_store_path)
    loaded: list[dict[str, Any]] = []

    async def fake_load(**kwargs: Any) -> tuple[bool, str | None]:
        loaded.append(kwargs)
        return True, None

    monkeypatch.setattr(plugin_manager_pm.lifecycle, "_load_unlocked", fake_load)

    assert (await plugin_manager_pm.lifecycle.reload("missing", load_if_missing=True))[
        0
    ] is False

    mismatch_dir = store / "mismatch_plugin"
    mismatch_dir.mkdir()
    (mismatch_dir / "main.py").write_text("", encoding="utf-8")
    (mismatch_dir / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "other_plugin",
                "author": "tester",
                "desc": "mismatch",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    assert (
        await plugin_manager_pm.lifecycle.reload(
            "mismatch_plugin",
            load_if_missing=True,
        )
    )[0] is False

    no_entry_dir = store / "no_entry_plugin"
    no_entry_dir.mkdir()
    (no_entry_dir / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "no_entry_plugin",
                "author": "tester",
                "desc": "missing entry",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    assert (
        await plugin_manager_pm.lifecycle.reload(
            "no_entry_plugin",
            load_if_missing=True,
        )
    )[0] is False

    assert (
        await plugin_manager_pm.lifecycle.reload("../escape", load_if_missing=True)
    )[0] is False
    assert loaded == []


@pytest.mark.asyncio
async def test_reload_first_load_reports_missing_star_registration(
    plugin_manager_pm: PluginManager, monkeypatch
):
    store = Path(plugin_manager_pm.loader._plugin_store_path)
    plugin_name = "unregistered_plugin"
    plugin_dir = store / plugin_name
    plugin_dir.mkdir()
    (plugin_dir / "main.py").write_text("", encoding="utf-8")
    (plugin_dir / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": plugin_name,
                "author": "tester",
                "desc": "no registration",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )

    async def fake_load(**_kwargs: Any) -> tuple[bool, str | None]:
        return True, None

    monkeypatch.setattr(plugin_manager_pm.lifecycle, "_load_unlocked", fake_load)

    success, error = await plugin_manager_pm.lifecycle.reload(
        plugin_name,
        load_if_missing=True,
    )
    assert success is False
    assert error == f"插件 {plugin_name} 未能注册 Star。"


@pytest.mark.asyncio
async def test_reload_unknown_name_without_load_if_missing_reports_not_found(
    plugin_manager_pm: PluginManager, monkeypatch
):
    calls: list[dict[str, Any]] = []

    async def fake_load(**kwargs: Any) -> tuple[bool, str | None]:
        calls.append(kwargs)
        return True, None

    monkeypatch.setattr(plugin_manager_pm.lifecycle, "_load_unlocked", fake_load)

    assert await plugin_manager_pm.lifecycle.reload("missing") == (
        False,
        "Plugin missing was not found.",
    )
    assert calls == []


class _MemoryCommandStore:
    def __init__(self, configs: list[CommandConfig] | None = None) -> None:
        self.configs = {cfg.handler_full_name: cfg for cfg in configs or []}
        self.deleted: list[str] = []

    async def get_command_configs(self) -> list[CommandConfig]:
        return list(self.configs.values())

    async def get_command_config(self, handler_full_name: str):
        return self.configs.get(handler_full_name)

    async def delete_command_configs(self, handler_full_names: list[str]) -> None:
        self.deleted.extend(handler_full_names)
        for name in handler_full_names:
            self.configs.pop(name, None)


def _use_memory_preferences(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
    values: dict[str, Any] | None = None,
) -> dict[str, Any]:
    preferences: dict[str, Any] = {
        "inactivated_plugins": [],
        "inactivated_llm_tools": [],
        "alter_cmd": {},
    }
    if values:
        preferences.update(values)

    async def global_get(key: str, default=None):
        return preferences.get(key, default)

    async def global_put(key: str, value) -> None:
        preferences[key] = value

    preferences_port = SimpleNamespace(global_get=global_get, global_put=global_put)
    monkeypatch.setattr(plugin_manager_pm.loader, "_preferences", preferences_port)
    monkeypatch.setattr(
        plugin_manager_pm.lifecycle,
        "_preferences",
        preferences_port,
    )
    monkeypatch.setattr(
        plugin_manager_pm.loader._execution_context,
        "database",
        _MemoryCommandStore(),
    )
    return preferences


def _write_deferred_test_plugin(plugin_dir: Path, version: str = "1.0.0") -> None:
    _write_local_test_plugin(plugin_dir, TEST_PLUGIN_REPO, version=version)
    (plugin_dir / "main.py").write_text(
        """import os

from astrbot.api.event import filter
from astrbot.api.star import Star


class HelloWorld(Star):
    async def initialize(self):
        if os.environ.get("ASTRBOT_TEST_FAIL_INIT") == "1":
            raise RuntimeError("init failed")

    @filter.command("hidden")
    async def hidden(self, event):
        pass

    @filter.llm_tool(name="lookup")
    async def lookup(self, event):
        return "ok"
""",
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_disabled_plugin_defers_import_and_restores_settings_on_enable(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
):
    """First activation must honor saved command and tool settings."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    pm = plugin_manager_pm
    module_path = f"data.plugins.{TEST_PLUGIN_DIR}.main"
    handler_name = f"{module_path}_hidden"
    plugin_dir = Path(pm.packages.store_path) / TEST_PLUGIN_DIR
    _write_deferred_test_plugin(plugin_dir)
    monkeypatch.syspath_prepend(str(plugin_dir.parents[2]))
    preferences = _use_memory_preferences(
        pm,
        monkeypatch,
        {
            "inactivated_plugins": [module_path],
            "inactivated_llm_tools": ["lookup", "other"],
        },
    )
    store = _MemoryCommandStore(
        [
            CommandConfig(
                handler_full_name=handler_name,
                command_id=f"{TEST_PLUGIN_NAME}:hidden",
                plugin_name=TEST_PLUGIN_NAME,
                module_path=module_path,
                original_command="hidden",
                enabled=False,
            )
        ]
    )
    monkeypatch.setattr(
        pm.loader._execution_context,
        "database",
        store,
    )
    try:
        assert await pm.lifecycle.load() == (True, None)
        plugin = pm.catalog.plugins.get_by_name(TEST_PLUGIN_NAME)
        assert plugin is not None
        assert plugin.import_deferred is True
        assert plugin.activated is False
        assert plugin.star_cls is None
        assert module_path not in sys.modules

        metadata = yaml.safe_load((plugin_dir / "metadata.yaml").read_text())
        metadata["version"] = "2.0.0"
        (plugin_dir / "metadata.yaml").write_text(
            yaml.safe_dump(metadata),
            encoding="utf-8",
        )
        assert await pm.lifecycle.reload(TEST_PLUGIN_NAME) == (True, None)
        plugin = pm.catalog.plugins.get_by_name(TEST_PLUGIN_NAME)
        assert plugin is not None
        assert plugin.version == "2.0.0"
        assert plugin.import_deferred is True
        assert plugin.activated is False
        assert module_path not in sys.modules

        monkeypatch.setenv("ASTRBOT_TEST_FAIL_INIT", "1")
        with pytest.raises(Exception, match="init failed"):
            await pm.lifecycle.turn_on_plugin(TEST_PLUGIN_NAME)
        assert preferences["inactivated_plugins"] == [module_path]
        assert preferences["inactivated_llm_tools"] == ["lookup", "other"]
        plugin = pm.catalog.plugins.get_by_name(TEST_PLUGIN_NAME)
        assert plugin is not None
        assert plugin.import_deferred is True
        assert plugin.activated is False
        assert module_path not in sys.modules

        monkeypatch.setenv("ASTRBOT_TEST_FAIL_INIT", "0")
        await pm.lifecycle.turn_on_plugin(TEST_PLUGIN_NAME)
        plugin = pm.catalog.plugins.get_by_name(TEST_PLUGIN_NAME)
        assert plugin is not None
        assert plugin.activated is True
        assert plugin.import_deferred is False
        assert plugin.star_cls is not None
        handler = pm.catalog.runtime_catalogs.handlers.get_handler_by_full_name(
            handler_name
        )
        assert handler is not None
        assert handler.enabled is False
        tools = pm.catalog.runtime_catalogs.tools.func_list
        assert len(tools) == 1
        assert tools[0].name == "lookup"
        assert tools[0].active is True
        assert preferences["inactivated_llm_tools"] == ["other"]
    finally:
        _clear_module_cache()
        _clear_plugin_runtime_state(pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_disabled_imported_plugin_reload_keeps_declarations(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
):
    """Reloading a runtime-disabled plugin keeps its imported declarations."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    pm = plugin_manager_pm
    module_path = f"data.plugins.{TEST_PLUGIN_DIR}.main"
    handler_name = f"{module_path}_hidden"
    plugin_dir = Path(pm.packages.store_path) / TEST_PLUGIN_DIR
    _write_deferred_test_plugin(plugin_dir)
    monkeypatch.syspath_prepend(str(plugin_dir.parents[2]))
    preferences = _use_memory_preferences(pm, monkeypatch)
    try:
        assert await pm.lifecycle.load() == (True, None)
        await pm.lifecycle.turn_off_plugin(TEST_PLUGIN_NAME)
        plugin = pm.catalog.plugins.get_by_name(TEST_PLUGIN_NAME)
        assert plugin is not None
        assert plugin.activated is False
        assert plugin.import_deferred is False

        assert await pm.lifecycle.reload(TEST_PLUGIN_NAME) == (True, None)
        plugin = pm.catalog.plugins.get_by_name(TEST_PLUGIN_NAME)
        assert plugin is not None
        assert plugin.activated is False
        assert plugin.import_deferred is False
        assert plugin.star_cls is None
        assert module_path in sys.modules
        assert (
            pm.catalog.runtime_catalogs.handlers.get_handler_by_full_name(handler_name)
            is not None
        )
        tools = pm.catalog.runtime_catalogs.tools.func_list
        assert [tool.name for tool in tools] == ["lookup"]
        assert tools[0].active is False
        assert preferences["inactivated_plugins"] == [module_path]
    finally:
        _clear_module_cache()
        _clear_plugin_runtime_state(pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_disabled_imported_plugin_update_keeps_declarations(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    """Updating a runtime-disabled plugin keeps its imported declarations."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    pm = plugin_manager_pm
    module_path = f"data.plugins.{TEST_PLUGIN_DIR}.main"
    handler_name = f"{module_path}_hidden"
    plugin_dir = Path(pm.packages.store_path) / TEST_PLUGIN_DIR
    _write_deferred_test_plugin(plugin_dir)
    staged_source = tmp_path / "staged_source"
    shutil.copytree(plugin_dir, staged_source)
    metadata = yaml.safe_load((staged_source / "metadata.yaml").read_text())
    metadata["version"] = "2.0.0"
    (staged_source / "metadata.yaml").write_text(
        yaml.safe_dump(metadata),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(plugin_dir.parents[2]))
    preferences = _use_memory_preferences(pm, monkeypatch)

    async def mock_update(
        plugin, proxy="", download_url="", repo_url="", *, target_dir=None
    ):
        del plugin, proxy, download_url, repo_url
        shutil.copytree(staged_source, target_dir)

    monkeypatch.setattr(pm.packages._updator, "update", mock_update)
    try:
        assert await pm.lifecycle.load() == (True, None)
        await pm.lifecycle.turn_off_plugin(TEST_PLUGIN_NAME)

        await pm.lifecycle.update_plugin(TEST_PLUGIN_NAME)
        plugin = pm.catalog.plugins.get_by_name(TEST_PLUGIN_NAME)
        assert plugin is not None
        assert plugin.version == "2.0.0"
        assert plugin.activated is False
        assert plugin.import_deferred is False
        assert plugin.star_cls is None
        assert module_path in sys.modules
        assert (
            pm.catalog.runtime_catalogs.handlers.get_handler_by_full_name(handler_name)
            is not None
        )
        tools = pm.catalog.runtime_catalogs.tools.func_list
        assert [tool.name for tool in tools] == ["lookup"]
        assert tools[0].active is False
        assert preferences["inactivated_plugins"] == [module_path]
    finally:
        _clear_module_cache()
        _clear_plugin_runtime_state(pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize(
    ("delete_config", "delete_data"),
    [(False, False), (False, True), (True, False)],
)
async def test_uninstall_only_deletes_requested_command_configs(
    plugin_manager_pm: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
    failed: bool,
    delete_config: bool,
    delete_data: bool,
):
    """Missing handlers must survive sync and unrelated plugin removals."""
    _clear_plugin_runtime_state(plugin_manager_pm.catalog.runtime_catalogs)
    pm = plugin_manager_pm
    module_path = f"data.plugins.{TEST_PLUGIN_DIR}.main"
    plugin_dir = Path(pm.packages.store_path) / TEST_PLUGIN_DIR
    _write_local_test_plugin(plugin_dir, TEST_PLUGIN_REPO)
    monkeypatch.syspath_prepend(str(plugin_dir.parents[2]))
    _use_memory_preferences(
        pm,
        monkeypatch,
        {"inactivated_plugins": [module_path]} if not failed else {},
    )
    root = f"data.plugins.{TEST_PLUGIN_DIR}"
    owned = {f"{root}.main", f"{root}.commands"}
    other = f"{root}_extra.main"
    configs = [
        CommandConfig(
            handler_full_name=f"{path}_run",
            command_id=f"{path}:run",
            plugin_name=TEST_PLUGIN_NAME,
            module_path=path,
            original_command="run",
        )
        for path in sorted(owned | {other})
    ]
    store = _MemoryCommandStore(configs)
    monkeypatch.setattr(pm.loader._execution_context, "database", store)
    if failed:
        (plugin_dir / "main.py").write_text(
            "raise RuntimeError('broken')\n",
            encoding="utf-8",
        )

    try:
        success, _ = await pm.lifecycle.load()
        assert success is not failed
        assert {c.module_path for c in await store.get_command_configs()} == (
            owned | {other}
        )
        if failed:
            await pm.lifecycle.uninstall_failed_plugin(
                TEST_PLUGIN_DIR,
                delete_config=delete_config,
                delete_data=delete_data,
            )
        else:
            await pm.lifecycle.uninstall_plugin(
                TEST_PLUGIN_DIR,
                delete_config=delete_config,
                delete_data=delete_data,
            )
        assert {c.module_path for c in await store.get_command_configs()} == (
            {other} if delete_config else owned | {other}
        )
    finally:
        _clear_module_cache()
        _clear_plugin_runtime_state(pm.catalog.runtime_catalogs)


@pytest.mark.asyncio
async def test_rename_command_migration_replaces_stale_destination_conflict() -> None:
    class ConflictStore:
        def __init__(self) -> None:
            self.conflicts = [
                SimpleNamespace(
                    id=1,
                    config_id="profile-a",
                    conflict_key="ping",
                    handler_full_name="data.plugins.OldName.main_ping",
                    command_id="OldName:ping",
                    plugin_name="OldName",
                    status="resolved",
                    resolution="renamed",
                    resolved_command="ping",
                    note="old row",
                    extra_data=None,
                    auto_generated=False,
                ),
                SimpleNamespace(
                    id=2,
                    config_id="profile-a",
                    conflict_key="ping",
                    handler_full_name="data.plugins.oldname.main_ping",
                    command_id="oldname:ping",
                    plugin_name="oldname",
                    status="pending",
                    resolution=None,
                    resolved_command=None,
                    note="stale takeover",
                    extra_data={"stale": True},
                    auto_generated=True,
                ),
                SimpleNamespace(
                    id=3,
                    config_id="profile-b",
                    conflict_key="ping",
                    handler_full_name="data.plugins.OldName.main_ping",
                    command_id="OldName:ping",
                    plugin_name="OldName",
                    status="resolved",
                    resolution="renamed",
                    resolved_command="ping",
                    note="profile b",
                    extra_data=None,
                    auto_generated=False,
                ),
            ]
            self.deleted: list[int] = []
            self._next_id = 4

        async def get_command_configs(self) -> list[SimpleNamespace]:
            return []

        async def list_command_conflicts(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(**vars(item)) for item in self.conflicts]

        def _assert_unique(self, record: SimpleNamespace, ignore_id) -> None:
            key = (record.config_id, record.conflict_key, record.command_id)
            for item in self.conflicts:
                if item.id == ignore_id:
                    continue
                if (item.config_id, item.conflict_key, item.command_id) == key:
                    raise RuntimeError("UNIQUE constraint failed: command_conflicts")

        async def update_command_conflict(
            self,
            conflict_id: int,
            *,
            handler_full_name: str,
            plugin_name: str,
            command_id: str,
        ) -> SimpleNamespace | None:
            record = next(
                (item for item in self.conflicts if item.id == conflict_id),
                None,
            )
            if record is None:
                return None
            previous_command_id = record.command_id
            record.handler_full_name = handler_full_name
            record.plugin_name = plugin_name
            record.command_id = command_id
            try:
                self._assert_unique(record, conflict_id)
            except RuntimeError:
                record.command_id = previous_command_id
                raise
            return SimpleNamespace(**vars(record))

        async def delete_command_conflicts(self, ids: list[int]) -> None:
            self.deleted.extend(ids)
            self.conflicts = [item for item in self.conflicts if item.id not in ids]

        async def upsert_command_conflict(
            self,
            conflict_key: str,
            handler_full_name: str,
            plugin_name: str,
            **kwargs: Any,
        ) -> SimpleNamespace:
            config_id = kwargs.get("config_id") or ""
            command_id = kwargs.get("command_id") or ""
            record = next(
                (
                    item
                    for item in self.conflicts
                    if item.config_id == config_id
                    and item.conflict_key == conflict_key
                    and item.command_id == command_id
                ),
                None,
            )
            if record is None:
                record = SimpleNamespace(
                    id=self._next_id,
                    config_id=config_id,
                    conflict_key=conflict_key,
                    command_id=command_id,
                )
                self._next_id += 1
                self.conflicts.append(record)
            record.handler_full_name = handler_full_name
            record.plugin_name = plugin_name
            for name in (
                "status",
                "resolution",
                "resolved_command",
                "note",
                "extra_data",
                "auto_generated",
            ):
                setattr(record, name, kwargs.get(name))
            return SimpleNamespace(**vars(record))

    store = ConflictStore()
    lifecycle = PluginLifecycle.__new__(PluginLifecycle)
    undo_actions: list[Any] = []

    await lifecycle._migrate_renamed_command_state(
        store,
        old_module_prefix="data.plugins.OldName",
        new_module_prefix="data.plugins.oldname",
        old_name="OldName",
        new_name="oldname",
        undo_actions=undo_actions,
    )

    assert store.deleted == [2]
    migrated = {item.id: item for item in store.conflicts}
    assert migrated[1].command_id == "oldname:ping"
    assert migrated[1].plugin_name == "oldname"
    assert migrated[1].note == "old row"
    assert migrated[3].command_id == "oldname:ping"
    assert migrated[3].config_id == "profile-b"

    for undo in reversed(undo_actions):
        await undo()

    restored = {item.config_id: item for item in store.conflicts if item.id in (1, 3)}
    assert restored["profile-a"].command_id == "OldName:ping"
    assert restored["profile-a"].handler_full_name == ("data.plugins.OldName.main_ping")
    assert restored["profile-b"].command_id == "OldName:ping"
    stale_rows = [
        item
        for item in store.conflicts
        if item.config_id == "profile-a" and item.id != 1
    ]
    assert len(stale_rows) == 1
    assert stale_rows[0].command_id == "oldname:ping"
    assert stale_rows[0].plugin_name == "oldname"
    assert stale_rows[0].status == "pending"
    assert stale_rows[0].note == "stale takeover"
    assert stale_rows[0].extra_data == {"stale": True}


@pytest.mark.asyncio
async def test_rename_state_migration_ignores_stale_failed_residue_name(
    tmp_path: Path,
) -> None:
    class MemoryPreferences:
        def __init__(self) -> None:
            self.values: dict[str, Any] = {
                "alter_cmd": {
                    "stale_plugin_name": {
                        "stale_plugin_name:ping": {"enabled": False},
                    }
                }
            }
            self.put_keys: list[str] = []

        async def global_get(self, key: str, default: Any = None) -> Any:
            value = self.values.get(key, default)
            return copy.deepcopy(value)

        async def global_put(self, key: str, value: Any) -> None:
            self.put_keys.append(key)
            self.values[key] = value

    class CommandStore:
        def __init__(self) -> None:
            self.configs = [
                SimpleNamespace(
                    handler_full_name="data.plugins.OldName.main_ping",
                    command_id="stale_plugin_name:ping",
                    plugin_name="stale_plugin_name",
                    module_path="data.plugins.OldName.main",
                    original_command="ping",
                    resolved_command="ping",
                    enabled=True,
                    conflict_key="ping",
                    resolution_strategy=None,
                    note=None,
                    extra_data=None,
                    auto_managed=False,
                )
            ]

        async def get_command_configs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(**vars(item)) for item in self.configs]

        async def upsert_command_config(
            self,
            handler_full_name: str,
            plugin_name: str,
            module_path: str,
            original_command: str,
            **kwargs: Any,
        ) -> SimpleNamespace:
            previous = kwargs.get("previous_handler_full_name")
            record = next(
                (
                    item
                    for item in self.configs
                    if item.handler_full_name in (handler_full_name, previous)
                ),
                None,
            )
            assert record is not None
            record.handler_full_name = handler_full_name
            record.plugin_name = plugin_name
            record.module_path = module_path
            record.original_command = original_command
            if kwargs.get("command_id") is not None:
                record.command_id = kwargs["command_id"]
            return SimpleNamespace(**vars(record))

        async def delete_command_config(self, handler_full_name: str) -> None:
            self.configs = [
                item
                for item in self.configs
                if item.handler_full_name != handler_full_name
            ]

        async def list_command_conflicts(self) -> list[SimpleNamespace]:
            return []

    preferences = MemoryPreferences()
    database = CommandStore()
    lifecycle = PluginLifecycle(
        refresh_platform_commands=AsyncMock(),
        catalog=cast(Any, SimpleNamespace(refresh_command_catalogs=lambda: None)),
        loader=cast(
            Any,
            SimpleNamespace(
                _plugin_config_path=str(tmp_path / "config"),
                _execution_context=SimpleNamespace(database=database),
                unpublish_plugin=MagicMock(),
            ),
        ),
        packages=MagicMock(),
        extensions=cast(Any, SimpleNamespace(deactivate=AsyncMock())),
        preferences=cast(Any, preferences),
        plugin_store_path=str(tmp_path / "plugins"),
        reserved_plugin_path=str(tmp_path / "builtin_stars"),
        background_tasks=set(),
    )
    old = StarMetadata(
        name="stale_plugin_name",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
    )
    new = StarMetadata(
        name="oldname",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
    )

    await lifecycle._migrate_renamed_plugin_state(old, new)

    assert "alter_cmd" not in preferences.put_keys
    assert preferences.values["alter_cmd"] == {
        "stale_plugin_name": {
            "stale_plugin_name:ping": {"enabled": False},
        }
    }
    assert len(database.configs) == 1
    migrated = database.configs[0]
    assert migrated.handler_full_name == "data.plugins.oldname.main_ping"
    assert migrated.module_path == "data.plugins.oldname.main"
    assert migrated.plugin_name == "oldname"
    assert migrated.command_id == "stale_plugin_name:ping"
