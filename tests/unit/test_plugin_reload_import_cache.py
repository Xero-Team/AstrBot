import importlib
import importlib.util
import os
import sys
from pathlib import Path

import pytest

from astrbot.core.star.plugin_runtime_loader import clear_plugin_bytecode


def test_clear_plugin_bytecode_removes_generated_cache(tmp_path: Path) -> None:
    plugin_root = tmp_path / "alpha"
    plugin_root.mkdir()
    source = plugin_root / "main.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    importlib.invalidate_caches()
    cached = Path(importlib.util.cache_from_source(str(source)))
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"stale bytecode")
    outside = tmp_path / "outside.py"
    outside.write_text("VALUE = 2\n", encoding="utf-8")
    outside_cached = Path(importlib.util.cache_from_source(str(outside)))
    outside_cached.parent.mkdir(parents=True, exist_ok=True)
    outside_cached.write_bytes(b"keep bytecode")

    clear_plugin_bytecode(plugin_root)

    assert not cached.exists()
    assert source.exists()
    assert outside_cached.exists()


def test_clear_plugin_bytecode_honors_pycache_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_prefix = tmp_path / "pycache-prefix"
    monkeypatch.setattr(sys, "pycache_prefix", str(cache_prefix))
    plugin_root = tmp_path / "beta"
    plugin_root.mkdir()
    source = plugin_root / "main.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    cached = Path(importlib.util.cache_from_source(str(source)))
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"stale bytecode")

    clear_plugin_bytecode(plugin_root)

    assert not cached.exists()


def test_clear_plugin_bytecode_ignores_missing_root(tmp_path: Path) -> None:
    clear_plugin_bytecode(tmp_path / "missing")


def test_clear_plugin_bytecode_rejects_symlinked_plugin_root(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    source = target / "main.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    cached = Path(importlib.util.cache_from_source(str(source)))
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"stale bytecode")
    plugin_root = tmp_path / "linked_plugin"
    plugin_root.symlink_to(target, target_is_directory=True)

    clear_plugin_bytecode(plugin_root)

    # A linked plugin entry resolves to its target, so accepting it as the
    # containment boundary would let cleanup walk the target directory.
    assert cached.exists()


def test_clear_plugin_bytecode_clears_symlinked_sources_and_skips_external_directories(
    tmp_path: Path,
) -> None:
    plugin_root = tmp_path / "linked_plugin"
    plugin_root.mkdir()
    file_target_dir = tmp_path / "file_target"
    file_target_dir.mkdir()
    file_target = file_target_dir / "shared.py"
    file_target.write_text("VALUE = 1\n", encoding="utf-8")
    dir_target = tmp_path / "dir_target"
    dir_target.mkdir()
    nested = dir_target / "nested.py"
    nested.write_text("VALUE = 2\n", encoding="utf-8")
    unrelated = tmp_path / "unrelated.py"
    unrelated.write_text("VALUE = 3\n", encoding="utf-8")
    link_file = plugin_root / "alias.py"
    link_file.symlink_to(file_target)
    linked_dir = plugin_root / "linked_pkg"
    linked_dir.symlink_to(dir_target, target_is_directory=True)
    importlib.invalidate_caches()
    file_alias_cache = Path(importlib.util.cache_from_source(str(link_file)))
    file_target_cache = Path(importlib.util.cache_from_source(str(file_target)))
    dir_alias_cache = Path(
        importlib.util.cache_from_source(str(linked_dir / "nested.py"))
    )
    unrelated_cache = Path(importlib.util.cache_from_source(str(unrelated)))
    for cached in (
        file_alias_cache,
        file_target_cache,
        dir_alias_cache,
        unrelated_cache,
    ):
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(b"stale bytecode")

    clear_plugin_bytecode(plugin_root)

    assert not file_alias_cache.exists()
    assert file_target_cache.exists()
    # A directory link that resolves outside the plugin root must not be
    # traversed, otherwise a link to / or the plugin store would clear
    # unrelated bytecode across the filesystem.
    assert dir_alias_cache.exists()
    assert unrelated_cache.exists()


def test_clear_plugin_bytecode_clears_every_symlink_alias_cache_with_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_prefix = tmp_path / "pycache-prefix"
    monkeypatch.setattr(sys, "pycache_prefix", str(cache_prefix))
    plugin_root = tmp_path / "aliased"
    real_dir = plugin_root / "real"
    real_dir.mkdir(parents=True)
    source = real_dir / "nested.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    alias_dir = plugin_root / "alias"
    alias_dir.symlink_to(real_dir, target_is_directory=True)
    importlib.invalidate_caches()
    real_cache = Path(importlib.util.cache_from_source(str(source)))
    alias_cache = Path(importlib.util.cache_from_source(str(alias_dir / "nested.py")))
    assert real_cache != alias_cache
    for cached in (real_cache, alias_cache):
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(b"stale bytecode")

    clear_plugin_bytecode(plugin_root)

    assert not real_cache.exists()
    assert not alias_cache.exists()


def test_clear_plugin_bytecode_refreshes_same_second_same_size_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_root = tmp_path / "cache_reload_fixture"
    plugin_root.mkdir()
    source = plugin_root / "main.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    module_name = "cache_reload_fixture.main"
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop(module_name, None)
    importlib.invalidate_caches()
    try:
        first = importlib.import_module(module_name)
        assert first.VALUE == 1
        original_stat = source.stat()
        source.write_text("VALUE = 9\n", encoding="utf-8")
        os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        assert source.stat().st_size == original_stat.st_size
        cached = Path(importlib.util.cache_from_source(str(source)))
        assert cached.exists()

        clear_plugin_bytecode(plugin_root)
        sys.modules.pop(module_name, None)
        importlib.invalidate_caches()
        reloaded = importlib.import_module(module_name)

        assert reloaded.VALUE == 9
    finally:
        sys.modules.pop(module_name, None)
        importlib.invalidate_caches()


def test_clear_plugin_bytecode_keeps_external_cache_behind_symlinked_pycache(
    tmp_path: Path,
) -> None:
    plugin_root = tmp_path / "pycache_link"
    plugin_root.mkdir()
    source = plugin_root / "main.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    cached = Path(importlib.util.cache_from_source(str(source)))
    cache_name = cached.name
    outside_dir = tmp_path / "outside_cache"
    outside_dir.mkdir()
    outside_cached = outside_dir / cache_name
    outside_cached.write_bytes(b"keep bytecode")
    (plugin_root / "__pycache__").symlink_to(outside_dir, target_is_directory=True)

    clear_plugin_bytecode(plugin_root)

    assert outside_cached.exists()
