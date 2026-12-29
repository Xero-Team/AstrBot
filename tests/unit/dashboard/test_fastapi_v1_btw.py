"""Route tests for BTW work-session visibility."""

from __future__ import annotations

import copy

import pytest

from astrbot.core.agent.btw import runtime_registry
from astrbot.core.agent.btw.types import WorkDelegation, WorkSessionStatus
from astrbot.core.agent.btw.work_sessions import WorkSessionManager
from tests.unit.dashboard.fastapi_v1_support import *  # noqa: F403


@pytest.fixture
def isolated_registry(monkeypatch):
    monkeypatch.setattr(runtime_registry, "_managers", {})
    return runtime_registry


def _enable_btw_profile(fake_core_lifecycle, config_id: str) -> None:
    configs = fake_core_lifecycle.astrbot_config_mgr.confs
    profile = copy.deepcopy(dict(configs["default"]))
    profile["btw"] = {"enabled": True}
    configs[config_id] = profile


@pytest.fixture
def btw_enabled_profile(fake_core_lifecycle):
    _enable_btw_profile(fake_core_lifecycle, "default")
    return fake_core_lifecycle


@pytest.mark.asyncio
async def test_the_route_lists_sessions_and_delegation_timelines(
    asgi_client, isolated_registry, btw_enabled_profile
):
    del btw_enabled_profile
    manager = WorkSessionManager()
    session = await manager.create(
        "webchat:FriendMessage:user",
        "x" * 2500 + " https://private.example/path?api_key=sk-abcdefghijklmnop",
    )
    await manager.update_status(session.id, WorkSessionStatus.RUNNING)
    delegation = WorkDelegation(
        run_id="run-1",
        agent_id="codex",
        agent_name="Codex",
        agent_type="codex",
        workspace="run-1",
    )
    await manager.start_delegation(session.id, delegation)
    await manager.record_delegation_event(
        session.id,
        "run-1",
        event_type="tool_call",
        summary="shell: pytest -q",
        tool="shell",
        status="running",
    )
    isolated_registry.register("default", manager)

    response = await asgi_client.get(
        "/api/v1/btw/work-sessions", headers=_jwt_headers()
    )

    assert response.status_code == 200
    payload = response.json()["data"]["sessions"]
    assert len(payload) == 1
    assert payload[0]["id"] == session.id
    assert payload[0]["config_id"] == "default"
    assert payload[0]["status"] == "running"
    assert len(payload[0]["request"]) == 2000
    assert payload[0]["delegations"][0]["agent_name"] == "Codex"
    assert payload[0]["delegations"][0]["recent_events"][0]["summary"] == (
        "shell: pytest -q"
    )
    assert "sk-abcdefghijklmnop" not in response.text
    assert "private.example" not in response.text

    root = "/api/v1/btw/work-sessions"
    summary = await asgi_client.get(
        root, params={"summary": True}, headers=_jwt_headers()
    )
    row = summary.json()["data"]["sessions"][0]["delegations"][0]
    assert row == {**payload[0]["delegations"][0], "recent_events": []}
    await manager.create("other", "another")
    detail = await asgi_client.get(
        root,
        params={"config_id": "default", "session_id": session.id},
        headers=_jwt_headers(),
    )
    assert detail.json()["data"]["sessions"] == payload


@pytest.mark.asyncio
async def test_the_route_returns_an_empty_list_without_runtime_sessions(
    asgi_client, isolated_registry
):
    del isolated_registry
    response = await asgi_client.get(
        "/api/v1/btw/work-sessions", headers=_jwt_headers()
    )

    assert response.status_code == 200
    assert response.json()["data"]["sessions"] == []


@pytest.mark.asyncio
async def test_a_disabled_profile_does_not_expose_registered_sessions(
    asgi_client, isolated_registry
):
    manager = WorkSessionManager()
    await manager.create("webchat:FriendMessage:user", "task")
    isolated_registry.register("default", manager)

    response = await asgi_client.get(
        "/api/v1/btw/work-sessions", headers=_jwt_headers()
    )

    assert response.status_code == 200
    assert response.json()["data"]["sessions"] == []


@pytest.mark.asyncio
async def test_a_chat_scope_api_key_cannot_read_internal_work_sessions(
    asgi_client, fake_db, isolated_registry
):
    manager = WorkSessionManager()
    await manager.create(
        "telegram:GroupMessage:private-user",
        "SECRET USER TASK",
    )
    isolated_registry.register("profile-a", manager)
    raw_key = "abk_btw_work_sessions_chat_only"
    fake_db.add_api_key(raw_key, scopes=["chat"])

    response = await asgi_client.get(
        "/api/v1/btw/work-sessions", headers={"X-API-Key": raw_key}
    )

    assert response.status_code == 403
    assert "SECRET USER TASK" not in response.text


@pytest.mark.asyncio
async def test_the_route_filters_sessions_by_requested_config(
    asgi_client, isolated_registry, fake_core_lifecycle
):
    _enable_btw_profile(fake_core_lifecycle, "profile-a")
    _enable_btw_profile(fake_core_lifecycle, "profile-b")
    manager_a = WorkSessionManager()
    session_a = await manager_a.create("webchat:FriendMessage:a", "task-a")
    manager_b = WorkSessionManager()
    session_b = await manager_b.create("webchat:FriendMessage:b", "task-b")
    isolated_registry.register("profile-a", manager_a)
    isolated_registry.register("profile-b", manager_b)

    async def wrong_manager():
        pytest.fail("The unrequested profile should not be enumerated")

    manager_b.list_sessions = wrong_manager

    response = await asgi_client.get(
        "/api/v1/btw/work-sessions",
        params={"config_id": "profile-a"},
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    payload = response.json()["data"]["sessions"]
    assert [item["id"] for item in payload] == [session_a.id]
    assert session_b.id not in response.text
    assert await isolated_registry.list_work_sessions(config_id="missing") == []
    assert (
        await isolated_registry.list_work_sessions(
            config_id="profile-a", session_id=session_b.id
        )
        == []
    )
