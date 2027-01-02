from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import astrbot.dashboard.services.chat_service as chat_service_module
from astrbot.core.message.interactive_ui import (
    ViewError,
    ViewResult,
    ViewSpec,
    ViewStore,
)
from astrbot.core.star.star import PluginRegistry, StarMetadata
from astrbot.dashboard.services.chat_service import ChatService


def _store(tmp_path) -> ViewStore:
    store = ViewStore(tmp_path / "views.db")
    store.ensure_schema()
    return store


def _spec() -> ViewSpec:
    return ViewSpec(
        name="card",
        module="views/card/app.js",
        styles=[],
        assets_manifest="views/card/assets.v1.json",
        actions=["approve"],
    )


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    metadata = StarMetadata(
        name="plugin",
        display_name="Plugin",
        module_path="tests.plugin",
        star_cls=object(),
        activated=True,
        views=[_spec()],
    )
    registry.publish(metadata)
    return registry


def _service(
    tmp_path,
    *,
    plugins: PluginRegistry | None = None,
    config_plugin_set: list[str] | None = None,
    preferences: object | None = None,
) -> ChatService:
    service = ChatService.__new__(ChatService)
    service.db = MagicMock()
    service.db.get_platform_session_by_id = AsyncMock()
    service.db.get_webchat_thread_by_id = AsyncMock()
    service.db.get_platform_message_history_by_id = AsyncMock()
    service.plugins = plugins if plugins is not None else _registry()
    service.preferences = preferences or SimpleNamespace(
        get_async=AsyncMock(return_value={})
    )
    service.config_manager = SimpleNamespace(
        get_conf=lambda _umo: {"plugin_set": config_plugin_set or ["*"]}
    )
    service.chat_run_states = {}
    return service


def _record(store: ViewStore, **overrides) -> dict:
    created = store.create(
        "tests.plugin",
        _spec(),
        ViewResult(name="card", data={"count": 1}, text="Fallback"),
        owner="alice",
        session_id="session-1",
        platform_id="webchat",
        history_platform_id="webchat",
        run_id="run-1",
    )
    if overrides:
        with store.transaction() as db:
            for key, value in overrides.items():
                db.execute(
                    f"UPDATE interactive_views SET {key}=? WHERE id=?",
                    (value, created["id"]),
                )
        created.update(overrides)
    return created


@pytest.mark.asyncio
async def test_get_chat_view_authorizes_owner_message_and_plugin(
    tmp_path,
    monkeypatch,
) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(chat_service_module, "view_store", store)
    record = _record(store, message_id="10")
    service = _service(tmp_path)
    service.db.get_platform_session_by_id.return_value = SimpleNamespace(
        creator="alice",
        platform_id="webchat",
        session_id="session-1",
    )
    service.db.get_platform_message_history_by_id.return_value = SimpleNamespace(
        user_id="session-1",
        platform_id="webchat",
        content={"message": [{"type": "view", "id": record["id"]}]},
    )

    result, plugin, spec = await service.get_chat_view("alice", record["id"])

    assert result["id"] == record["id"]
    assert plugin.name == "plugin"
    assert spec.name == "card"
    umo = "webchat:FriendMessage:webchat!alice!session-1"
    service.db.get_platform_session_by_id.assert_awaited_once_with("session-1")

    with pytest.raises(ViewError) as forbidden:
        await service.get_chat_view("bob", record["id"])
    assert forbidden.value.code == "FORBIDDEN"

    service.db.get_platform_session_by_id.return_value = SimpleNamespace(
        creator="bob",
        platform_id="webchat",
        session_id="session-1",
    )
    with pytest.raises(ViewError) as missing_session:
        await service.get_chat_view("alice", record["id"])
    assert missing_session.value.code == "VIEW_UNAVAILABLE"

    service.db.get_platform_session_by_id.return_value = SimpleNamespace(
        creator="alice",
        platform_id="webchat",
        session_id="session-1",
    )
    service.preferences = SimpleNamespace(
        get_async=AsyncMock(return_value={umo: {"disabled_plugins": ["plugin"]}})
    )
    with pytest.raises(ViewError) as disabled:
        await service.get_chat_view("alice", record["id"])
    assert disabled.value.code == "FORBIDDEN"


@pytest.mark.asyncio
async def test_get_chat_view_requires_live_source_message(
    tmp_path, monkeypatch
) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(chat_service_module, "view_store", store)
    service = _service(tmp_path)
    session = SimpleNamespace(creator="alice", platform_id="webchat", session_id="s")
    service.db.get_platform_session_by_id.return_value = session

    unbound = _record(store)
    with pytest.raises(ViewError) as unavailable:
        await service.get_chat_view("alice", unbound["id"])
    assert unavailable.value.code == "VIEW_UNAVAILABLE"

    service.chat_run_states[str(unbound["run_id"])] = object()
    result, _plugin, _spec = await service.get_chat_view("alice", unbound["id"])
    assert result["id"] == unbound["id"]
    service.chat_run_states.clear()

    bad_message = _record(store, message_id="not-a-number")
    with pytest.raises(ViewError):
        await service.get_chat_view("alice", bad_message["id"])

    record = _record(store, message_id="11")
    message = SimpleNamespace(
        user_id="session-1",
        platform_id="webchat",
        content={"message": [{"type": "view", "id": record["id"]}]},
    )
    service.db.get_platform_message_history_by_id.return_value = message
    await service.get_chat_view("alice", record["id"])

    for broken in (
        SimpleNamespace(
            user_id="other",
            platform_id="webchat",
            content={"message": [{"type": "view", "id": record["id"]}]},
        ),
        SimpleNamespace(
            user_id="session-1",
            platform_id="other",
            content={"message": [{"type": "view", "id": record["id"]}]},
        ),
        SimpleNamespace(
            user_id="session-1",
            platform_id="webchat",
            content={"message": [{"type": "view", "id": "other-view"}]},
        ),
        SimpleNamespace(
            user_id="session-1",
            platform_id="webchat",
            content={"message": "not-a-list"},
        ),
    ):
        service.db.get_platform_message_history_by_id.return_value = broken
        with pytest.raises(ViewError) as error:
            await service.get_chat_view("alice", record["id"])
        assert error.value.code == "VIEW_UNAVAILABLE"

    service.db.get_platform_message_history_by_id.return_value = None
    with pytest.raises(ViewError) as missing_message:
        await service.get_chat_view("alice", record["id"])
    assert missing_message.value.code == "VIEW_UNAVAILABLE"


@pytest.mark.asyncio
async def test_get_chat_view_uses_thread_scope_and_config_plugin_set(
    tmp_path,
    monkeypatch,
) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(chat_service_module, "view_store", store)
    record = _record(
        store,
        history_platform_id="webchat_thread",
        session_id="thread-1",
        message_id="12",
    )
    monkeypatch.setattr(
        chat_service_module,
        "view_store",
        store,
    )
    service = _service(tmp_path, config_plugin_set=["other-plugin"])
    service.db.get_webchat_thread_by_id.return_value = SimpleNamespace(
        creator="alice",
        thread_id="thread-1",
    )
    service.db.get_platform_message_history_by_id.return_value = SimpleNamespace(
        user_id="thread-1",
        platform_id="webchat_thread",
        content={"message": [{"type": "view", "id": record["id"]}]},
    )

    with pytest.raises(ViewError) as blocked_by_config:
        await service.get_chat_view("alice", record["id"])
    assert blocked_by_config.value.code == "FORBIDDEN"

    service.config_manager = None
    utmo = "webchat:FriendMessage:webchat!alice!thread-1"
    service.preferences = SimpleNamespace(
        get_async=AsyncMock(return_value={utmo: {"disabled_plugins": ["plugin"]}})
    )
    with pytest.raises(ViewError) as blocked_by_session:
        await service.get_chat_view("alice", record["id"])
    assert blocked_by_session.value.code == "FORBIDDEN"

    service.preferences = SimpleNamespace(
        get_async=AsyncMock(return_value={utmo: {"enabled_plugins": ["plugin"]}})
    )
    result, _plugin, _spec = await service.get_chat_view("alice", record["id"])
    assert result["message_id"] == "12"
    service.db.get_webchat_thread_by_id.assert_awaited_with("thread-1")

    service.db.get_webchat_thread_by_id.return_value = None
    with pytest.raises(ViewError) as missing_thread:
        await service.get_chat_view("alice", record["id"])
    assert missing_thread.value.code == "VIEW_UNAVAILABLE"


@pytest.mark.asyncio
async def test_delete_paths_cleanup_view_session_rows(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    calls: list[tuple[str, str]] = []
    original = store.delete_session

    def record_delete(platform_id: str, session_id: str) -> None:
        calls.append((platform_id, session_id))
        original(platform_id, session_id)

    monkeypatch.setattr(chat_service_module, "view_store", store)
    monkeypatch.setattr(store, "delete_session", record_delete)

    store.create(
        "tests.plugin",
        _spec(),
        ViewResult(name="card", data={}, text="Fallback"),
        owner="alice",
        session_id="thread-1",
        platform_id="webchat_thread",
        history_platform_id="webchat_thread",
        run_id="run-1",
    )
    store.create(
        "tests.plugin",
        _spec(),
        ViewResult(name="card", data={}, text="Fallback"),
        owner="alice",
        session_id="session-1",
        platform_id="webchat",
        history_platform_id="webchat",
        run_id="run-2",
    )

    service = _service(tmp_path)
    service.active_event_control = SimpleNamespace(
        request_agent_stop_all=MagicMock(return_value=0)
    )
    service.webchat_run_coordinator = SimpleNamespace(close_session=AsyncMock())
    service.conv_mgr = SimpleNamespace(delete_conversations_by_user_id=AsyncMock())
    service.platform_history_mgr = SimpleNamespace(
        get=AsyncMock(return_value=[]),
        delete=AsyncMock(),
    )
    service.umop_config_router = SimpleNamespace(delete_route=AsyncMock())
    service.db.delete_webchat_threads_by_parent_session = AsyncMock(return_value=[])
    service.db.delete_platform_session = AsyncMock()

    await service.delete_threads_by_ids(["thread-1"], "alice")
    assert ("webchat_thread", "thread-1") in calls

    session = SimpleNamespace(
        session_id="session-1",
        platform_id="webchat",
        creator="alice",
    )
    await service.delete_session_internal(session, "alice")
    assert ("webchat", "session-1") in calls
    service.db.delete_platform_session.assert_awaited_once_with("session-1")
