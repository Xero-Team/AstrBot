import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from astrbot.core.star.plugin_package_installer import PluginPackageInstaller
from astrbot.core.star.plugin_runtime_common import PluginVersionUnsupportedError
from astrbot.core.star.updator import PluginUpdator


@pytest.mark.asyncio
async def test_extraction_failure_keeps_the_installed_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = tmp_path / "plugins"
    plugin_dir = store / "demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "main.py").write_text("VALUE = 'old'\n", encoding="utf-8")

    updater = PluginUpdator.__new__(PluginUpdator)
    updater.plugin_store_path = str(store)
    plugin = SimpleNamespace(
        name="demo",
        repo="https://github.com/example/demo",
        root_dir_name="demo",
    )

    async def fake_download(plugin_path: str, *_args, **_kwargs) -> None:
        Path(plugin_path + ".zip").write_bytes(b"not-a-real-zip")

    monkeypatch.setattr(updater, "download_from_repo_url", fake_download)
    monkeypatch.setattr(updater, "validate_plugin_archive", lambda _path: None)
    monkeypatch.setattr(
        updater,
        "unzip_file",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("disk full")),
    )

    with pytest.raises(RuntimeError, match="disk full"):
        await updater.update(plugin)

    assert (plugin_dir / "main.py").read_text(encoding="utf-8") == "VALUE = 'old'\n"
    assert not list(store.glob(".plugin-update-*"))


@pytest.mark.asyncio
async def test_reload_failure_restores_the_previous_plugin_tree(tmp_path: Path):
    store = tmp_path / "plugins"
    target = store / "demo"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old", encoding="utf-8")

    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "new.txt").write_text("new", encoding="utf-8")
    (staged / "metadata.yaml").write_text(
        yaml.safe_dump(
            {"name": "demo", "desc": "demo", "version": "2.0.0", "author": "test"}
        ),
        encoding="utf-8",
    )

    plugin = SimpleNamespace(name="demo", root_dir_name="demo", reserved=False)
    removed_failed_dirs: list[str] = []
    loader = SimpleNamespace(
        plugin_dir_name_from_metadata=lambda _path: "demo",
        load_metadata=lambda **_kwargs: None,
        record_failed_install=lambda **_kwargs: None,
        remove_failed_plugin=lambda dir_name: removed_failed_dirs.append(dir_name),
    )
    reload_calls = 0

    async def reload_plugin(_name):
        nonlocal reload_calls
        reload_calls += 1
        if reload_calls == 1:
            return False, "import failed"
        return True, None

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda name: plugin if name == "demo" else None,
            all=lambda: [plugin],
        )
    )
    installer.ensure_requirements = AsyncMock()

    with pytest.raises(Exception, match="import failed"):
        await installer._install_from_staged_directory(
            str(staged),
            ignore_version_check=True,
            loader=loader,
            load_plugin=AsyncMock(return_value=(False, "unused")),
            reload_plugin=reload_plugin,
            terminate_plugin=None,
        )

    assert (target / "old.txt").read_text(encoding="utf-8") == "old"
    assert not (target / "new.txt").exists()
    assert reload_calls == 2
    assert removed_failed_dirs == ["demo"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "load_result",
    ["load_failed", "no_entry_point", "repaired"],
)
async def test_failed_plugin_update_repairs_in_place_and_restores_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, load_result: str
):
    store = tmp_path / "plugins"
    target = store / "legacy_dir"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old", encoding="utf-8")

    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    monkeypatch.setattr(
        "astrbot.core.star.updator.get_astrbot_system_tmp_path",
        lambda: str(staging_root),
    )
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "renamed_demo",
                "desc": "demo",
                "version": "2.0.0",
                "author": "test",
            }
        ),
        encoding="utf-8",
    )
    (staged / "new.txt").write_text("new", encoding="utf-8")

    old_record = {"name": "renamed_demo", "error": "old import failed"}
    failed_records: dict[str, dict] = {"legacy_dir": old_record}
    loaded_plugins: list[SimpleNamespace] = []

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, _path: str) -> str:
            return "renamed_demo"

        def load_metadata(self, **_kwargs):
            return None

        def failed_plugin(self, dir_name: str):
            record = failed_records.get(dir_name)
            return dict(record) if record is not None else None

        def restore_failed_plugin_record(self, dir_name: str, record):
            if record is None:
                failed_records.pop(dir_name, None)
            else:
                failed_records[dir_name] = dict(record)

        def remove_failed_plugin(self, dir_name: str):
            failed_records.pop(dir_name, None)

    loader = FakeLoader()
    catalog = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda name: (
                None
                if not loaded_plugins
                else (loaded_plugins[0] if loaded_plugins[0].name == name else None)
            ),
            all=lambda: list(loaded_plugins),
        )
    )

    async def fake_download(_url: str, _path: str, **_kwargs):
        return None

    def fake_unzip(_zip_path: str, target_dir: str):
        staged_files = Path(target_dir)
        staged_files.mkdir(parents=True, exist_ok=True)
        for item in staged.iterdir():
            (staged_files / item.name).write_bytes(item.read_bytes())

    updater = PluginUpdator.__new__(PluginUpdator)
    updater.plugin_store_path = str(store)
    monkeypatch.setattr(updater, "_download_file", fake_download)
    monkeypatch.setattr(updater, "unzip_file", fake_unzip)
    monkeypatch.setattr(updater, "validate_plugin_archive", lambda _path: None)

    async def load_plugin(**_kwargs):
        if load_result == "load_failed":
            return False, "new import failed"
        if load_result == "no_entry_point":
            return True, None
        loaded_plugins.append(
            SimpleNamespace(
                name="renamed_demo",
                root_dir_name="legacy_dir",
                reserved=False,
                repo="https://github.com/example/renamed_demo",
            )
        )
        failed_records.pop("legacy_dir", None)
        return True, None

    async def unexpected_reload(_name: str):
        raise AssertionError("failed plugin update should load by directory")

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._updator = updater
    installer._catalogs = catalog
    installer.ensure_requirements = AsyncMock()

    if load_result != "repaired":
        error_pattern = (
            "new import failed"
            if load_result == "load_failed"
            else "更新插件 legacy_dir 失败"
        )
        with pytest.raises(Exception, match=error_pattern):
            await installer.update(
                "renamed_demo",
                download_url="https://cdn.example/renamed.zip",
                loader=loader,
                load_plugin=load_plugin,
                reload_plugin=unexpected_reload,
                failed_dir_name="legacy_dir",
            )
        assert (target / "old.txt").read_text(encoding="utf-8") == "old"
        assert not (target / "new.txt").exists()
        assert failed_records["legacy_dir"]["error"] == "old import failed"
        assert loaded_plugins == []
    else:
        await installer.update(
            "renamed_demo",
            download_url="https://cdn.example/renamed.zip",
            loader=loader,
            load_plugin=load_plugin,
            reload_plugin=unexpected_reload,
            failed_dir_name="legacy_dir",
        )
        assert (target / "new.txt").read_text(encoding="utf-8") == "new"
        assert not (target / "old.txt").exists()
        assert not failed_records
        assert [plugin.root_dir_name for plugin in loaded_plugins] == ["legacy_dir"]
    assert list(store.iterdir()) == [target]


@pytest.mark.asyncio
async def test_failed_plugin_update_rejects_incompatible_version(tmp_path: Path):
    store = tmp_path / "plugins"
    target = store / "legacy_dir"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old", encoding="utf-8")
    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "new.txt").write_text("new", encoding="utf-8")

    old_record = {"name": "renamed_demo", "error": "old import failed"}
    failed_records: dict[str, dict] = {"legacy_dir": old_record}

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, _path: str) -> str:
            return "renamed_demo"

        def load_metadata(self, **_kwargs):
            return SimpleNamespace(astrbot_version=">=999.0")

        def failed_plugin(self, dir_name: str):
            record = failed_records.get(dir_name)
            return dict(record) if record is not None else None

        def restore_failed_plugin_record(self, dir_name: str, record):
            failed_records[dir_name] = dict(record)

        def remove_failed_plugin(self, dir_name: str):
            failed_records.pop(dir_name, None)

    async def fake_update(_plugin, **kwargs):
        shutil.copytree(staged, kwargs["target_dir"])

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._updator = SimpleNamespace(update=fake_update)
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda _name: None,
            all=list,
        )
    )
    installer.ensure_requirements = AsyncMock()
    load_plugin = AsyncMock()
    reload_plugin = AsyncMock()

    with pytest.raises(PluginVersionUnsupportedError, match=">=999.0"):
        await installer.update(
            "renamed_demo",
            download_url="https://cdn.example/renamed.zip",
            loader=FakeLoader(),
            load_plugin=load_plugin,
            reload_plugin=reload_plugin,
            failed_dir_name="legacy_dir",
        )

    assert (target / "old.txt").read_text(encoding="utf-8") == "old"
    assert not (target / "new.txt").exists()
    assert failed_records == {"legacy_dir": old_record}
    load_plugin.assert_not_awaited()
    reload_plugin.assert_not_awaited()
    installer.ensure_requirements.assert_not_awaited()
