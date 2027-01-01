import shutil
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from astrbot.core.star.plugin_package_installer import (
    PluginPackageInstaller,
    RenameUndo,
)
from astrbot.core.star.plugin_runtime_common import PluginVersionUnsupportedError
from astrbot.core.star.updator import PluginUpdator
from tests.helpers.filesystem import is_case_insensitive_filesystem


def _patch_store_entries(
    monkeypatch: pytest.MonkeyPatch, store: Path, names: tuple[str, ...]
) -> None:
    """Report a store listing with entries that only a case-sensitive disk holds."""
    original_iterdir = Path.iterdir
    entries = [store / name for name in names]

    def fake_iterdir(self: Path):
        if self == store:
            return iter(entries)
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", fake_iterdir)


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
        failed_plugin=lambda _dir_name: None,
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
async def test_case_only_rename_load_failure_restores_old_generation(
    tmp_path: Path,
):
    store = tmp_path / "plugins"
    target = store / "OldName"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old", encoding="utf-8")

    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "new.txt").write_text("new", encoding="utf-8")

    old_plugin = SimpleNamespace(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
        reserved=False,
    )
    removed_failed_dirs: list[str] = []

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, path: str) -> str:
            return "OldName" if Path(path).name == "OldName" else "oldname"

        def load_metadata(self, **_kwargs):
            return SimpleNamespace(name="oldname")

        def failed_plugin(self, _dir_name: str):
            return None

        def remove_failed_plugin(self, dir_name: str) -> None:
            removed_failed_dirs.append(dir_name)

    load_calls: list[str] = []

    async def load_plugin(**kwargs):
        load_calls.append(kwargs["specified_dir_name"])
        if kwargs["specified_dir_name"] == "oldname":
            return False, "new import failed"
        return True, None

    async def unexpected_reload(_name: str):
        raise AssertionError("case-only rename rollback must load by directory")

    undo = AsyncMock()

    async def begin_rename(_old, replacement):
        assert replacement.name == "oldname"
        assert replacement.module_path == "data.plugins.oldname.main"
        return undo

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda _name: None,
            all=lambda: [old_plugin],
        )
    )
    installer.ensure_requirements = AsyncMock()

    with pytest.raises(Exception, match="new import failed"):
        await installer._install_from_staged_directory(
            str(staged),
            ignore_version_check=True,
            loader=FakeLoader(),
            load_plugin=load_plugin,
            reload_plugin=unexpected_reload,
            terminate_plugin=None,
            begin_rename=begin_rename,
        )

    assert sorted(entry.name for entry in store.iterdir()) == ["OldName"]
    assert (target / "old.txt").read_text(encoding="utf-8") == "old"
    assert not (target / "new.txt").exists()
    assert load_calls == ["oldname", "OldName"]
    assert undo.await_count == 1
    assert removed_failed_dirs == ["OldName", "oldname"]


@pytest.mark.asyncio
async def test_case_only_rename_post_publish_failure_unpublishes_replacement(
    tmp_path: Path,
):
    store = tmp_path / "plugins"
    target = store / "OldName"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old", encoding="utf-8")

    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "new.txt").write_text("new", encoding="utf-8")

    old_plugin = SimpleNamespace(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
        reserved=False,
    )
    replacement = SimpleNamespace(
        name="OldName",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
        reserved=False,
    )
    published = [old_plugin]
    cleanup_calls: list[str] = []
    bytecode_calls: list[str] = []

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, path: str) -> str:
            return "OldName" if Path(path).name == "OldName" else "oldname"

        def load_metadata(self, **_kwargs):
            return SimpleNamespace(name="OldName")

        def failed_plugin(self, _dir_name: str):
            return None

        def remove_failed_plugin(self, _dir_name: str) -> None:
            return None

        def cleanup_failed_package(
            self,
            dir_name: str,
            *,
            reserved: bool = False,
        ) -> None:
            cleanup_calls.append(dir_name)
            published[:] = [
                plugin for plugin in published if plugin.root_dir_name != dir_name
            ]

        def clear_plugin_bytecode(
            self,
            dir_name: str,
            *,
            reserved: bool = False,
        ) -> None:
            bytecode_calls.append(dir_name)

    load_calls: list[str] = []

    async def load_plugin(**kwargs):
        load_calls.append(kwargs["specified_dir_name"])
        if kwargs["specified_dir_name"] == "oldname":
            published.append(replacement)
            raise RuntimeError("post publish failure")
        return True, None

    async def unexpected_reload(_name: str):
        raise AssertionError("rollback must reload the restored directory")

    undo = AsyncMock()

    async def begin_rename(_old, replacement_metadata):
        assert replacement_metadata.module_path == "data.plugins.oldname.main"
        published.remove(old_plugin)
        return undo

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda name: next(
                (plugin for plugin in published if plugin.name == name), None
            ),
            all=lambda: list(published),
        )
    )
    installer.ensure_requirements = AsyncMock()

    with pytest.raises(RuntimeError, match="post publish failure"):
        await installer._install_from_staged_directory(
            str(staged),
            ignore_version_check=True,
            loader=FakeLoader(),
            load_plugin=load_plugin,
            reload_plugin=unexpected_reload,
            terminate_plugin=None,
            begin_rename=begin_rename,
        )

    assert sorted(entry.name for entry in store.iterdir()) == ["OldName"]
    assert (target / "old.txt").read_text(encoding="utf-8") == "old"
    assert not (target / "new.txt").exists()
    assert cleanup_calls == ["oldname"]
    assert bytecode_calls == ["oldname", "OldName"]
    assert load_calls == ["oldname", "OldName"]
    assert undo.await_count == 1


@pytest.mark.asyncio
async def test_case_only_rename_rollback_discards_replacement_before_restore(
    tmp_path: Path,
):
    store = tmp_path / "plugins"
    target = store / "OldName"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old", encoding="utf-8")

    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "new.txt").write_text("new", encoding="utf-8")

    old_plugin = SimpleNamespace(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
        reserved=False,
    )
    replacement = SimpleNamespace(
        name="OldName",
        root_dir_name="oldname",
        module_path="data.plugins.oldname.main",
        reserved=False,
    )
    published = [old_plugin]
    events: list[str] = []

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, path: str) -> str:
            return "OldName" if Path(path).name == "OldName" else "oldname"

        def load_metadata(self, **_kwargs):
            return SimpleNamespace(name="OldName")

        def failed_plugin(self, _dir_name: str):
            return None

        def remove_failed_plugin(self, _dir_name: str) -> None:
            return None

        def cleanup_failed_package(
            self,
            dir_name: str,
            *,
            reserved: bool = False,
        ) -> None:
            events.append(f"cleanup:{dir_name}")
            published[:] = [
                plugin for plugin in published if plugin.root_dir_name != dir_name
            ]

        def clear_plugin_bytecode(
            self,
            dir_name: str,
            *,
            reserved: bool = False,
        ) -> None:
            return None

    async def load_plugin(**kwargs):
        if kwargs["specified_dir_name"] == "oldname":
            published.append(replacement)
            raise RuntimeError("post publish failure")
        return True, None

    async def unexpected_reload(_name: str):
        raise AssertionError("rollback must reload the restored directory")

    async def restore() -> None:
        events.append("restore")

    async def discard_replacement() -> None:
        events.append("discard")
        published[:] = [
            plugin for plugin in published if plugin.root_dir_name != "oldname"
        ]

    async def commit() -> None:
        events.append("commit")

    undo = RenameUndo(
        restore,
        commit=commit,
        discard_replacement=discard_replacement,
    )

    async def begin_rename(_old, _replacement_metadata):
        published.remove(old_plugin)
        return undo

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda name: next(
                (plugin for plugin in published if plugin.name == name), None
            ),
            all=lambda: list(published),
        )
    )
    installer.ensure_requirements = AsyncMock()

    with pytest.raises(RuntimeError, match="post publish failure"):
        await installer._install_from_staged_directory(
            str(staged),
            ignore_version_check=True,
            loader=FakeLoader(),
            load_plugin=load_plugin,
            reload_plugin=unexpected_reload,
            terminate_plugin=None,
            begin_rename=begin_rename,
        )

    assert events == ["discard", "cleanup:oldname", "restore"]
    assert sorted(entry.name for entry in store.iterdir()) == ["OldName"]


@pytest.mark.asyncio
async def test_rename_migration_failure_keeps_deferred_import_state(tmp_path: Path):
    store = tmp_path / "plugins"
    target = store / "OldName"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old", encoding="utf-8")

    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "new.txt").write_text("new", encoding="utf-8")

    old_plugin = SimpleNamespace(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
        import_deferred=False,
        reserved=False,
    )
    published = [old_plugin]

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, path: str) -> str:
            return "OldName" if Path(path).name == "OldName" else "oldname"

        def load_metadata(self, **_kwargs):
            return SimpleNamespace(name="oldname")

        def failed_plugin(self, _dir_name: str):
            return None

        def remove_failed_plugin(self, _dir_name: str) -> None:
            return None

    load_calls: list[dict] = []

    async def load_plugin(**kwargs):
        load_calls.append(kwargs)
        return True, None

    async def begin_rename(_old, _replacement):
        # Simulate unpublishing the old generation before migration raises.
        published.clear()
        raise RuntimeError("migration failed")

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda _name: published[0] if published else None,
            all=lambda: list(published),
        )
    )
    installer.ensure_requirements = AsyncMock()

    with pytest.raises(RuntimeError, match="migration failed"):
        await installer._install_from_staged_directory(
            str(staged),
            ignore_version_check=True,
            loader=FakeLoader(),
            load_plugin=load_plugin,
            reload_plugin=AsyncMock(),
            terminate_plugin=None,
            begin_rename=begin_rename,
        )

    assert load_calls[-1]["specified_dir_name"] == "OldName"
    assert load_calls[-1]["live_import_deferred"] is False
    assert (target / "old.txt").read_text(encoding="utf-8") == "old"


@pytest.mark.asyncio
async def test_update_reloads_plugin_matching_target_directory_case(tmp_path: Path):
    store = tmp_path / "plugins"
    target = store / "Foo"
    target.mkdir(parents=True)
    (target / "metadata.yaml").write_text(
        yaml.safe_dump({"name": "foo", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (target / "old.txt").write_text("old", encoding="utf-8")

    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "metadata.yaml").write_text(
        yaml.safe_dump({"name": "Foo", "version": "2.0.0"}),
        encoding="utf-8",
    )
    (staged / "new.txt").write_text("new", encoding="utf-8")

    plugin = SimpleNamespace(
        name="foo",
        root_dir_name="Foo",
        module_path="data.plugins.Foo.main",
        repo="https://github.com/example/foo",
        reserved=False,
    )

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, path: str) -> str:
            return "foo" if Path(path).name == "Foo" else "Foo"

        def load_metadata(self, **_kwargs):
            return SimpleNamespace(name="Foo")

        def failed_plugin(self, _dir_name: str):
            return None

    reload_calls: list[str] = []
    load_plugin = AsyncMock()

    async def reload_plugin(name: str):
        reload_calls.append(name)
        return True, None

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda name: plugin if plugin.name == name else None,
            all=lambda: [plugin],
        )
    )
    installer.ensure_requirements = AsyncMock()

    result = await installer._install_from_staged_directory(
        str(staged),
        ignore_version_check=True,
        loader=FakeLoader(),
        load_plugin=load_plugin,
        reload_plugin=reload_plugin,
        terminate_plugin=AsyncMock(),
    )

    assert result is not None
    assert result["name"] == "foo"
    assert reload_calls == ["foo"]
    load_plugin.assert_not_awaited()
    assert (target / "new.txt").read_text(encoding="utf-8") == "new"
    assert not (target / "old.txt").exists()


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


@pytest.mark.asyncio
async def test_metadata_name_case_change_retires_old_generation(tmp_path: Path):
    store = tmp_path / "plugins"
    target = store / "Foo"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old", encoding="utf-8")
    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "new.txt").write_text("new", encoding="utf-8")

    plugin = SimpleNamespace(
        name="foo",
        root_dir_name="Foo",
        module_path="data.plugins.Foo.main",
        repo="https://github.com/example/foo",
        reserved=False,
    )
    rename_calls: list[tuple[str, str, str]] = []

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, path: str) -> str:
            return "foo" if Path(path).name == "Foo" else "Foo"

        def load_metadata(self, **_kwargs):
            return SimpleNamespace(name="Foo")

        def failed_plugin(self, _dir_name: str):
            return None

        def remove_failed_plugin(self, _dir_name: str) -> None:
            return None

    load_calls: list[str] = []

    async def load_plugin(**kwargs):
        load_calls.append(kwargs["specified_dir_name"])
        return True, None

    async def reload_plugin(_name: str):
        raise AssertionError("renamed generation must load by directory")

    async def begin_rename(old, replacement):
        rename_calls.append((old.name, replacement.name, replacement.root_dir_name))
        return AsyncMock()

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda name: plugin if plugin.name == name else None,
            all=lambda: [plugin],
        )
    )
    installer.ensure_requirements = AsyncMock()

    result = await installer._install_from_staged_directory(
        str(staged),
        ignore_version_check=True,
        loader=FakeLoader(),
        load_plugin=load_plugin,
        reload_plugin=reload_plugin,
        terminate_plugin=AsyncMock(),
        begin_rename=begin_rename,
    )

    assert result is not None
    assert rename_calls == [("foo", "Foo", "Foo")]
    assert load_calls == ["Foo"]
    assert (target / "new.txt").read_text(encoding="utf-8") == "new"
    assert not (target / "old.txt").exists()


@pytest.mark.asyncio
async def test_metadata_name_case_change_replaces_plugin_in_mismatched_directory(
    tmp_path: Path,
):
    store = tmp_path / "plugins"
    target = store / "legacy_dir"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old", encoding="utf-8")
    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "new.txt").write_text("new", encoding="utf-8")

    plugin = SimpleNamespace(
        name="OldName",
        root_dir_name="legacy_dir",
        module_path="data.plugins.legacy_dir.main",
        repo="https://github.com/example/oldname",
        reserved=False,
    )
    rename_calls: list[tuple[str, str, str]] = []

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, path: str) -> str:
            return "OldName" if Path(path).name == "legacy_dir" else "oldname"

        def load_metadata(self, **_kwargs):
            return SimpleNamespace(name="oldname")

        def failed_plugin(self, _dir_name: str):
            return None

    load_calls: list[str] = []

    async def load_plugin(**kwargs):
        load_calls.append(kwargs["specified_dir_name"])
        return True, None

    async def reload_plugin(_name: str):
        raise AssertionError("renamed generation must load by directory")

    async def begin_rename(old, replacement):
        rename_calls.append((old.name, replacement.name, replacement.root_dir_name))
        return AsyncMock()

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda name: plugin if plugin.name == name else None,
            all=lambda: [plugin],
        )
    )
    installer.ensure_requirements = AsyncMock()

    result = await installer._install_from_staged_directory(
        str(staged),
        ignore_version_check=True,
        loader=FakeLoader(),
        load_plugin=load_plugin,
        reload_plugin=reload_plugin,
        terminate_plugin=AsyncMock(),
        begin_rename=begin_rename,
    )

    assert result is not None
    assert rename_calls == [("OldName", "oldname", "legacy_dir")]
    assert load_calls == ["legacy_dir"]
    assert sorted(entry.name for entry in store.iterdir()) == ["legacy_dir"]
    assert (target / "new.txt").read_text(encoding="utf-8") == "new"
    assert not (target / "old.txt").exists()


@pytest.mark.asyncio
async def test_rename_failure_before_unpublish_reactivates_old_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    store = tmp_path / "plugins"
    target = store / "OldName"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old", encoding="utf-8")
    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "new.txt").write_text("new", encoding="utf-8")

    plugin = SimpleNamespace(
        name="OldName",
        root_dir_name="OldName",
        module_path="data.plugins.OldName.main",
        reserved=False,
    )
    reload_calls: list[str] = []

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, path: str) -> str:
            return "OldName" if Path(path).name == "OldName" else "oldname"

        def load_metadata(self, **_kwargs):
            return SimpleNamespace(name="oldname")

        def failed_plugin(self, _dir_name: str):
            return None

    async def reload_plugin(name: str):
        reload_calls.append(name)
        return True, None

    def failing_copytree(*_args, **_kwargs):
        raise OSError("backup disk full")

    monkeypatch.setattr(
        "astrbot.core.star.plugin_package_installer.shutil.copytree",
        failing_copytree,
    )

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda name: plugin if plugin.name == name else None,
            all=lambda: [plugin],
        )
    )
    installer.ensure_requirements = AsyncMock()

    with pytest.raises(OSError, match="backup disk full"):
        await installer._install_from_staged_directory(
            str(staged),
            ignore_version_check=True,
            loader=FakeLoader(),
            load_plugin=AsyncMock(),
            reload_plugin=reload_plugin,
            terminate_plugin=AsyncMock(),
        )

    assert reload_calls == ["OldName"]
    assert (target / "old.txt").read_text(encoding="utf-8") == "old"


@pytest.mark.asyncio
async def test_failed_residue_case_rename_migrates_state_and_clears_record(
    tmp_path: Path,
):
    store = tmp_path / "plugins"
    target = store / "OldName"
    target.mkdir(parents=True)
    (target / "metadata.yaml").write_text(
        yaml.safe_dump({"name": "OldName", "version": "1.0.0"}),
        encoding="utf-8",
    )
    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "metadata.yaml").write_text(
        yaml.safe_dump({"name": "oldname", "version": "2.0.0"}),
        encoding="utf-8",
    )

    failed_records: dict[str, dict] = {
        "OldName": {"name": "OldName", "error": "old import failed"},
    }
    rename_calls: list[tuple[str, str, str, str]] = []

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, _path: str) -> str:
            return "oldname"

        def load_metadata(self, *, plugin_path: str):
            if Path(plugin_path).name == "OldName":
                return SimpleNamespace(name="OldName")
            return SimpleNamespace(name="oldname")

        def failed_plugin(self, dir_name: str):
            record = failed_records.get(dir_name)
            return dict(record) if record is not None else None

        def remove_failed_plugin(self, dir_name: str) -> None:
            failed_records.pop(dir_name, None)

    async def load_plugin(**kwargs):
        assert kwargs["specified_dir_name"] == "oldname"
        # A renamed failed residue has no published generation, so it must not
        # be treated as a live import that bypasses the inactivated list.
        assert kwargs.get("live_import_deferred") is None
        return True, None

    async def begin_rename(old, replacement):
        rename_calls.append(
            (
                old.name,
                old.root_dir_name,
                replacement.name,
                replacement.module_path,
            )
        )
        return AsyncMock()

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda _name: None,
            all=list,
        )
    )
    installer.ensure_requirements = AsyncMock()

    result = await installer._install_from_staged_directory(
        str(staged),
        ignore_version_check=True,
        loader=FakeLoader(),
        load_plugin=load_plugin,
        reload_plugin=AsyncMock(),
        terminate_plugin=None,
        begin_rename=begin_rename,
    )

    assert result is None
    assert rename_calls == [
        ("OldName", "OldName", "oldname", "data.plugins.oldname.main"),
    ]
    assert failed_records == {}
    assert (store / "oldname").is_dir()
    assert [entry.name for entry in store.iterdir()] == ["oldname"]


@pytest.mark.asyncio
async def test_failed_residue_update_ignores_unrelated_case_variant_directory(
    tmp_path: Path,
):
    if is_case_insensitive_filesystem(tmp_path):
        pytest.skip("requires distinct directories that differ only by case")
    store = tmp_path / "plugins"
    unrelated = store / "Legacy_Dir"
    unrelated.mkdir(parents=True)
    (unrelated / "keep.txt").write_text("keep", encoding="utf-8")
    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "metadata.yaml").write_text(
        yaml.safe_dump({"name": "legacy_dir", "version": "2.0.0"}),
        encoding="utf-8",
    )
    (staged / "new.txt").write_text("new", encoding="utf-8")

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, _path: str) -> str:
            return "legacy_dir"

        def load_metadata(self, **_kwargs):
            return SimpleNamespace(name="legacy_dir")

        def failed_plugin(self, dir_name: str):
            return {"name": dir_name, "error": "old import failed"}

        def record_failed_install(self, **_kwargs) -> None:
            return None

    async def load_plugin(**_kwargs):
        return True, None

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda _name: None,
            all=lambda: [],
        )
    )
    installer.ensure_requirements = AsyncMock()

    await installer._install_from_staged_directory(
        str(staged),
        ignore_version_check=True,
        loader=FakeLoader(),
        load_plugin=load_plugin,
        reload_plugin=AsyncMock(),
        terminate_plugin=None,
        failed_dir_name="legacy_dir",
    )

    assert (unrelated / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (store / "legacy_dir" / "new.txt").read_text(encoding="utf-8") == "new"
    assert sorted(entry.name for entry in store.iterdir()) == [
        "Legacy_Dir",
        "legacy_dir",
    ]


@pytest.mark.asyncio
async def test_case_variant_lookup_prefers_metadata_name_over_directory(
    tmp_path: Path,
):
    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(tmp_path / "plugins")
    unrelated = SimpleNamespace(name="bar", root_dir_name="foo", reserved=False)
    target = SimpleNamespace(name="Foo", root_dir_name="somewhere", reserved=False)
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(all=lambda: [unrelated, target])
    )
    loader = SimpleNamespace(
        plugin_dir_name_from_metadata=lambda _path: "bar",
    )

    assert installer._case_variant_plugin("foo", loader) is target


@pytest.mark.asyncio
async def test_case_variant_lookup_uses_unicode_casefold(tmp_path: Path):
    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(tmp_path / "plugins")
    target = SimpleNamespace(name="Straße", root_dir_name="Straße", reserved=False)
    installer._catalogs = SimpleNamespace(plugins=SimpleNamespace(all=lambda: [target]))

    assert installer._case_variant_plugin("STRASSE", None) is target
    assert installer._matches_ignoring_case("Straße", "STRASSE")


@pytest.mark.asyncio
async def test_case_variant_lookup_rejects_ambiguous_plugin_matches(tmp_path: Path):
    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(tmp_path / "plugins")
    first = SimpleNamespace(name="Foo", root_dir_name="Foo", reserved=False)
    second = SimpleNamespace(name="FOO", root_dir_name="FOO", reserved=False)
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(all=lambda: [first, second])
    )

    with pytest.raises(Exception, match="多个大小写变体插件"):
        installer._case_variant_plugin("foo", None)


@pytest.mark.asyncio
async def test_case_variant_lookup_rejects_ambiguous_directory_matches(tmp_path: Path):
    store = tmp_path / "plugins"
    (store / "Foo").mkdir(parents=True)
    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    first = SimpleNamespace(name="bar", root_dir_name="Foo", reserved=False)
    second = SimpleNamespace(name="baz", root_dir_name="FOO", reserved=False)
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(all=lambda: [first, second])
    )
    loader = SimpleNamespace(
        plugin_dir_name_from_metadata=lambda path: Path(path).name.lower(),
    )

    with pytest.raises(Exception, match="多个大小写变体插件"):
        installer._case_variant_plugin("foo", loader)


def test_find_existing_plugin_entry_rejects_ambiguous_case_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "plugins"
    store.mkdir(parents=True)
    _patch_store_entries(monkeypatch, store, ("Foo", "FOO"))
    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)

    with pytest.raises(Exception, match="多个大小写变体目录"):
        installer._find_existing_plugin_entry("foo")


def test_find_existing_plugin_entry_rejects_exact_and_variant_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "plugins"
    store.mkdir(parents=True)
    _patch_store_entries(monkeypatch, store, ("Foo", "foo"))
    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)

    with pytest.raises(Exception, match="多个大小写变体目录"):
        installer._find_existing_plugin_entry("foo")


def test_find_existing_plugin_entry_exact_lookup_uses_canonical_form(
    tmp_path: Path,
) -> None:
    store = tmp_path / "plugins"
    nfc_name = unicodedata.normalize("NFC", "Café")
    nfd_name = unicodedata.normalize("NFD", "Café")
    assert nfc_name != nfd_name
    (store / nfd_name).mkdir(parents=True)
    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)

    found = installer._find_existing_plugin_entry(nfc_name, exact=True)

    assert found is not None
    assert found.name == nfd_name


@pytest.mark.asyncio
async def test_case_variant_lookup_rejects_directory_match_with_other_metadata(
    tmp_path: Path,
):
    store = tmp_path / "plugins"
    (store / "foo").mkdir(parents=True)
    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    unrelated = SimpleNamespace(name="bar", root_dir_name="foo", reserved=False)
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(all=lambda: [unrelated])
    )
    loader = SimpleNamespace(
        plugin_dir_name_from_metadata=lambda _path: "bar",
    )

    assert installer._case_variant_plugin("foo", loader) is None


@pytest.mark.asyncio
async def test_install_rejects_symlink_target_before_reading_metadata(tmp_path: Path):
    store = tmp_path / "plugins"
    store.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "metadata.yaml").write_text(
        yaml.safe_dump({"name": "foo", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (store / "foo").symlink_to(outside, target_is_directory=True)
    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "metadata.yaml").write_text(
        yaml.safe_dump({"name": "foo", "version": "2.0.0"}),
        encoding="utf-8",
    )

    metadata_calls: list[str] = []

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, path: str) -> str:
            metadata_calls.append(path)
            if Path(path) == staged:
                return "foo"
            raise AssertionError(f"unexpected metadata read for {path}")

        def failed_plugin(self, _dir_name: str):
            return None

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(get_by_name=lambda _name: None, all=list)
    )
    installer.ensure_requirements = AsyncMock()

    with pytest.raises(Exception, match="已存在"):
        await installer._install_from_staged_directory(
            str(staged),
            ignore_version_check=True,
            loader=FakeLoader(),
            load_plugin=AsyncMock(),
            reload_plugin=AsyncMock(),
            terminate_plugin=None,
        )

    assert metadata_calls == [str(staged)]


@pytest.mark.asyncio
async def test_install_rejects_case_variant_target_for_other_plugin_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = tmp_path / "plugins"
    loaded_root = store / "Foo"
    stale_root = store / "foo"
    loaded_root.mkdir(parents=True)
    stale_root.mkdir(exist_ok=True)
    (stale_root / "keep.txt").write_text("keep", encoding="utf-8")
    (loaded_root / "metadata.yaml").write_text(
        yaml.safe_dump({"name": "Foo", "version": "1.0.0"}),
        encoding="utf-8",
    )
    _patch_store_entries(monkeypatch, store, ("Foo", "foo"))
    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "metadata.yaml").write_text(
        yaml.safe_dump({"name": "foo", "version": "2.0.0"}),
        encoding="utf-8",
    )

    loaded_plugin = SimpleNamespace(name="Foo", root_dir_name="Foo", reserved=False)

    class FakeLoader:
        def plugin_dir_name_from_metadata(self, _path: str) -> str:
            return "foo"

        def load_metadata(self, **_kwargs):
            return SimpleNamespace(name="foo")

        def failed_plugin(self, _dir_name: str):
            return None

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(
            get_by_name=lambda name: loaded_plugin if name == "Foo" else None,
            all=lambda: [loaded_plugin],
        )
    )
    installer.ensure_requirements = AsyncMock()

    with pytest.raises(Exception, match=r"安装失败：存在多个大小写变体目录 foo。"):
        await installer._install_from_staged_directory(
            str(staged),
            ignore_version_check=True,
            loader=FakeLoader(),
            load_plugin=AsyncMock(),
            reload_plugin=AsyncMock(),
            terminate_plugin=None,
        )

    assert (stale_root / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (loaded_root / "metadata.yaml").is_file()


@pytest.mark.asyncio
async def test_failed_residue_update_clears_bytecode_before_direct_load(
    tmp_path: Path,
):
    store = tmp_path / "plugins"
    target = store / "Broken"
    target.mkdir(parents=True)
    (target / "old.txt").write_text("old", encoding="utf-8")
    staging_root = tmp_path / "staging"
    staged = staging_root / "plugin"
    staged.mkdir(parents=True)
    (staged / "new.txt").write_text("new", encoding="utf-8")
    events: list[tuple[str, str]] = []
    failed_records: dict[str, dict] = {
        "Broken": {"name": "Broken", "error": "old import failed"},
    }

    class FakeLoader:
        def load_metadata(self, **_kwargs):
            return SimpleNamespace(name="Broken")

        def failed_plugin(self, dir_name: str):
            record = failed_records.get(dir_name)
            return dict(record) if record is not None else None

        def remove_failed_plugin(self, dir_name: str) -> None:
            failed_records.pop(dir_name, None)

        def clear_plugin_bytecode(
            self,
            dir_name: str,
            *,
            reserved: bool = False,
        ) -> None:
            events.append(("clear", dir_name))

    async def load_plugin(**kwargs):
        events.append(("load", kwargs["specified_dir_name"]))
        return True, None

    installer = PluginPackageInstaller.__new__(PluginPackageInstaller)
    installer._plugin_store_path = str(store)
    installer._staging_root = lambda: staging_root
    installer._plugin_config_path = str(tmp_path / "config")
    installer._background_tasks = set()
    installer._catalogs = SimpleNamespace(
        plugins=SimpleNamespace(get_by_name=lambda _name: None, all=list)
    )
    installer.ensure_requirements = AsyncMock()

    await installer._replace_installed_plugin(
        plugin_path=str(staged),
        target_plugin_path=str(target),
        existing_plugin_path=str(target),
        plugin=None,
        ignore_version_check=True,
        loader=FakeLoader(),
        load_plugin=load_plugin,
        reload_plugin=AsyncMock(),
        terminate_plugin=None,
        failed_dir_name=None,
    )

    assert events == [("clear", "Broken"), ("load", "Broken")]
    assert (target / "new.txt").read_text(encoding="utf-8") == "new"
    assert failed_records == {}
