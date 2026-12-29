"""Tests for runtime-owned shared preferences."""

import asyncio
from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.star.base import Star
from astrbot.core.star.plugin_context import PluginStorageCapability
from astrbot.core.utils.shared_preferences import SharedPreferences


@pytest_asyncio.fixture
async def preferences(tmp_path):
    database = SQLiteDatabase(str(tmp_path / "preferences.db"))
    await database.initialize()
    store = SharedPreferences(database, tmp_path / "preferences.json")
    await store.initialize()
    try:
        yield store, database
    finally:
        await store.terminate()
        await database.close()


@pytest.mark.asyncio
async def test_plugin_storage_shares_legacy_data_and_keeps_its_owner(preferences):
    store, _ = preferences
    capability = PluginStorageCapability(store, object())
    plugin = Star(
        type("Ctx", (), {"storage": capability.for_plugin("alice/weather")})()
    )
    plugin.plugin_id = "alice/weather"
    await plugin.put_kv_data("z", None)
    store.invalidate_cache()

    with pytest.raises(RuntimeError, match="plugin callback"):
        capability.for_plugin("")
    storage = capability.for_plugin("alice/weather")
    assert await storage.has("z") and await storage.get("z", 42) is None
    assert not await storage.has("missing")
    assert await storage.get("missing", 42) == 42
    await storage.set("a", {"enabled": True})
    with pytest.raises(ValueError):
        await storage.set("a", {"invalid": b"bytes"})
    assert await plugin.get_kv_data("a", None) == {"enabled": True}

    other = capability.for_plugin("bob/weather")
    await other.set("z", "other")
    assert await storage.keys() == ["a", "z"]
    assert await storage.items() == [("a", {"enabled": True}), ("z", None)]
    assert await storage.count() == 2
    await storage.delete("a")
    assert await plugin.get_kv_data("a", None) is None
    await storage.clear()
    assert await storage.count() == 0 and not await storage.has("z")
    assert await other.items() == [("z", "other")]


@pytest.mark.asyncio
async def test_put_updates_cache_and_persists(preferences):
    store, database = preferences

    await store.global_put("theme", "dark")

    assert await store.global_get("theme") == "dark"
    persisted = await database.get_preference("global", "global", "theme")
    assert persisted is not None
    assert persisted.value == {"val": "dark"}


@pytest.mark.asyncio
async def test_sender_get_and_put_use_sender_scope(preferences):
    store, database = preferences
    sender_id = "im:napcat:bot:99"

    await store.sender_put(sender_id, "session_service_config", {"blocked": True})

    assert await store.sender_get(sender_id, "session_service_config") == {
        "blocked": True
    }
    persisted = await database.get_preference(
        "sender", sender_id, "session_service_config"
    )
    assert persisted is not None
    assert persisted.value == {"val": {"blocked": True}}
    assert await store.sender_get(sender_id, "missing", {}) == {}

    await store.sender_remove(sender_id, "session_service_config")
    assert await store.sender_get(sender_id, "session_service_config") is None
    assert (
        await database.get_preference("sender", sender_id, "session_service_config")
        is None
    )


@pytest.mark.asyncio
async def test_remove_and_clear_update_cache_and_persist(preferences):
    store, database = preferences
    await store.put_async("umo", "session", "first", 1)
    await store.put_async("umo", "session", "second", 2)

    await store.remove_async("umo", "session", "first")
    assert await store.get_async("umo", "session", "first") is None

    await store.clear_async("umo", "session")
    assert await store.range_get_async("umo", "session") == []
    assert await database.get_preferences("umo", "session") == []


@pytest.mark.asyncio
async def test_initialize_does_not_load_all_preferences(tmp_path, monkeypatch):
    database = SQLiteDatabase(str(tmp_path / "preload.db"))
    await database.initialize()

    original_get_preferences = database.get_preferences

    async def fail_on_unfiltered_load(scope=None, scope_id=None, key=None):
        if scope is None and scope_id is None and key is None:
            raise AssertionError("initialize() must not load all preferences")
        return await original_get_preferences(scope, scope_id, key)

    monkeypatch.setattr(database, "get_preferences", fail_on_unfiltered_load)

    store = SharedPreferences(database, tmp_path / "preferences.json")
    try:
        await store.initialize()
        assert store._cache == {}
    finally:
        await store.terminate()
        await database.close()


@pytest.mark.asyncio
async def test_get_async_falls_back_to_database_without_caching(preferences):
    store, database = preferences
    await database.insert_preference_or_update(
        "plugin",
        "heavy_plugin",
        "blob",
        {"val": {"payload": [1, 2, 3]}},
    )

    assert store._cache == {}
    value = await store.get_async("plugin", "heavy_plugin", "blob")
    assert value == {"payload": [1, 2, 3]}
    value["payload"].append(4)
    assert await store.get_async("plugin", "heavy_plugin", "blob") == {
        "payload": [1, 2, 3]
    }
    assert await store.get_async("plugin", "heavy_plugin", "missing", "d") == "d"
    assert store._cache == {}


@pytest.mark.asyncio
async def test_flush_preserves_write_order(preferences):
    store, database = preferences

    first = asyncio.create_task(store.global_put("ordered", "first"))
    second = asyncio.create_task(store.global_put("ordered", "second"))
    await asyncio.gather(first, second)
    await store.flush()

    persisted = await database.get_preference("global", "global", "ordered")
    assert persisted is not None
    assert persisted.value == {"val": "second"}


@pytest.mark.asyncio
async def test_bounded_write_queue_backpressures_and_persists(tmp_path):
    database = SQLiteDatabase(str(tmp_path / "preferences.db"))
    await database.initialize()
    store = SharedPreferences(database, tmp_path / "preferences.json")
    await store.initialize()
    store._write_queue = asyncio.Queue(maxsize=1)

    resume = asyncio.Event()
    entered = asyncio.Event()
    original_insert = database.insert_preference_or_update

    async def stalled_insert(scope, scope_id, key, value):
        entered.set()
        await resume.wait()
        return await original_insert(scope, scope_id, key, value)

    database.insert_preference_or_update = stalled_insert
    try:
        first = asyncio.create_task(store.put_async("global", "global", "k1", "v1"))
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert not first.done()
        assert await store.get_async("global", "global", "k1") == "v1"

        second = asyncio.create_task(store.put_async("global", "global", "k2", "v2"))
        await asyncio.sleep(0.05)
        assert not second.done()

        resume.set()
        await asyncio.gather(first, second)

        assert await store.get_async("global", "global", "k1") == "v1"
        assert await store.get_async("global", "global", "k2") == "v2"
        persisted_first = await database.get_preference("global", "global", "k1")
        persisted_second = await database.get_preference("global", "global", "k2")
        assert persisted_first is not None
        assert persisted_first.value == {"val": "v1"}
        assert persisted_second is not None
        assert persisted_second.value == {"val": "v2"}
    finally:
        resume.set()
        await store.terminate()
        await database.close()


@pytest.mark.asyncio
async def test_initialize_creates_bounded_write_queue(tmp_path):
    database = SQLiteDatabase(str(tmp_path / "preferences.db"))
    await database.initialize()
    store = SharedPreferences(database, tmp_path / "preferences.json")
    try:
        await store.initialize()
        assert store._write_queue is not None
        assert store._write_queue.maxsize == 1024
    finally:
        await store.terminate()
        await database.close()


@pytest.mark.asyncio
async def test_terminate_cancels_temporary_cache_cleanup_once(tmp_path):
    preferences = SharedPreferences(
        db_helper=MagicMock(),
        json_storage_path=str(tmp_path / "preferences.json"),
    )
    await preferences.initialize()
    cleanup = preferences._cache_cleanup  # noqa: SLF001

    assert cleanup is not None
    assert not cleanup.cancelled()

    await preferences.terminate()
    await preferences.terminate()

    assert cleanup.cancelled()
    assert preferences._cache_cleanup is None  # noqa: SLF001


@pytest.mark.asyncio
async def test_temporary_cache_cleanup_reschedules_on_loop(tmp_path):
    preferences = SharedPreferences(
        db_helper=MagicMock(),
        json_storage_path=str(tmp_path / "preferences.json"),
    )
    await preferences.initialize()
    try:
        preferences.temporary_cache["scope"]["key"] = "value"
        preferences._clear_temporary_cache()  # noqa: SLF001

        assert preferences.temporary_cache == {}
        assert preferences._cache_cleanup is not None  # noqa: SLF001
        assert not preferences._cache_cleanup.cancelled()  # noqa: SLF001
    finally:
        await preferences.terminate()
