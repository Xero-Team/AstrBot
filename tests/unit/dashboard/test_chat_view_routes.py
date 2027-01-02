from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

import astrbot.dashboard.api.chat as chat_routes
from astrbot.core.message.components import UIInteraction
from astrbot.core.message.interactive_ui import (
    ViewActionRequest,
    ViewError,
    ViewResult,
    ViewSpec,
    ViewStore,
)
from astrbot.core.star.star import PluginRegistry, StarMetadata
from astrbot.dashboard.services.chat_view_session_service import (
    CHAT_VIEW_SESSION_COOKIE_NAME,
    ChatViewSessionService,
)
from tests.unit.dashboard.fastapi_v1_support import *  # noqa: F403


def _write_asset(root: Path, relative: str, content: bytes) -> dict:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return {
        "path": relative,
        "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content),
    }


def _spec() -> ViewSpec:
    return ViewSpec(
        name="card",
        title="Card",
        module="views/card/app.js",
        styles=["views/card/style.css"],
        assets_manifest="views/card/assets.v1.json",
        actions=["approve"],
    )


def _view_registry(tmp_path: Path) -> PluginRegistry:
    root = tmp_path / "plugin"
    root.mkdir()
    files = [
        _write_asset(root, "views/card/app.js", b"export default 1;\n"),
        _write_asset(root, "views/card/style.css", b"body { color: red; }\n"),
    ]
    (root / "views/card/assets.v1.json").write_text(
        json.dumps({"version": 1, "files": files}),
        encoding="utf-8",
    )
    metadata = StarMetadata(
        name="plugin",
        display_name="Plugin",
        module_path="tests.plugin",
        star_cls=object(),
        activated=True,
        views=[_spec()],
        dashboard_root=root.resolve(),
    )
    registry = PluginRegistry()
    registry.publish(metadata)
    return registry


def _store(tmp_path: Path) -> ViewStore:
    store = ViewStore(tmp_path / "views.db")
    store.ensure_schema()
    return store


def _view_record(store: ViewStore, *, message_id: str | None = "42") -> dict:
    record = store.create(
        "tests.plugin",
        _spec(),
        ViewResult(name="card", data={"count": 1}, text="Fallback", title="Card"),
        owner="fastapi-v1-test",
        session_id="session-1",
        platform_id="webchat",
        history_platform_id="webchat",
        run_id="run-1",
    )
    if message_id is not None:
        store.bind_message(
            record["id"],
            message_id,
            platform_id="webchat",
            session_id="session-1",
            history_platform_id="webchat",
        )
        record["message_id"] = message_id
    return record


def _chat_service(record: dict):
    service = SimpleNamespace()
    service.get_chat_view = AsyncMock(
        return_value=(
            record,
            SimpleNamespace(name="plugin", display_name="Plugin"),
            _spec(),
        )
    )
    service.build_chat_stream = AsyncMock()

    async def stream():
        yield 'data: {"type": "ui_action_result", "data": {"ok": true}}\n\n'

    service.build_chat_stream.return_value = stream()
    return service


@pytest.mark.asyncio
async def test_get_chat_view_route_returns_snapshot_and_cookie(
    asgi_app: FastAPI,
    asgi_client: httpx.AsyncClient,
    tmp_path: Path,
) -> None:
    sessions = ChatViewSessionService(_view_registry(tmp_path), "route-test-secret")
    asgi_app.state.services.chat_view_sessions = sessions
    store = _store(tmp_path)
    record = _view_record(store)
    asgi_app.state.services.chat = _chat_service(record)

    response = await asgi_client.get(
        f"/api/v1/chat/views/{record['id']}",
        headers=_jwt_headers(),
    )

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["id"] == record["id"]
    assert body["name"] == "card"
    assert body["title"] == "Card"
    assert body["actions"] == ["approve"]
    assert body["plugin"] == {"name": "plugin", "display_name": "Plugin"}
    assert body["session"]["protocol_version"] == 1
    assert body["session"]["iframe_url"].startswith("/api/chat-views/v1/sessions/")
    assert response.headers["Cache-Control"] == "no-store"
    cookie = response.cookies.get(CHAT_VIEW_SESSION_COOKIE_NAME)
    assert cookie
    set_cookie = response.headers["set-cookie"].lower()
    assert "httponly" in set_cookie
    assert "samesite=strict" in set_cookie
    assert f"path={body['session']['iframe_url']}".lower() in set_cookie
    await sessions.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "status_code"),
    [
        ("FORBIDDEN", 403),
        ("VIEW_UNAVAILABLE", 404),
        ("ACTION_NOT_FOUND", 404),
        ("INVALID_INPUT", 422),
        ("REVISION_CONFLICT", 409),
    ],
)
async def test_chat_view_route_maps_view_errors(
    asgi_app: FastAPI,
    asgi_client: httpx.AsyncClient,
    code: str,
    status_code: int,
) -> None:
    service = _chat_service({})
    service.get_chat_view = AsyncMock(side_effect=ViewError(code, "failed"))
    asgi_app.state.services.chat = service

    response = await asgi_client.get(
        "/api/v1/chat/views/view-1",
        headers=_jwt_headers(),
    )

    assert response.status_code == status_code
    assert response.json()["code"] == code
    assert response.json()["message"]


@pytest.mark.asyncio
async def test_run_chat_view_action_streams_and_reserves_once(
    asgi_app: FastAPI,
    asgi_client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = _store(tmp_path)
    record = _view_record(store, message_id="42")
    monkeypatch.setattr(chat_routes, "view_store", store)
    service = _chat_service(record)
    asgi_app.state.services.chat = service
    payload = {
        "action_id": "approve",
        "interaction_id": "interaction-1",
        "expected_revision": 1,
        "data": {"choice": "yes"},
    }

    response = await asgi_client.post(
        f"/api/v1/chat/views/{record['id']}/actions",
        json=payload,
        headers=_jwt_headers(),
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "ui_action_result" in response.text
    args = service.build_chat_stream.await_args
    interaction = args.kwargs["ui_interaction"]
    assert isinstance(interaction, UIInteraction)
    assert interaction.action_id == "approve"
    assert interaction.source_message_id == "42"
    assert interaction.view.id == record["id"]
    assert args.kwargs["ui_plugin_module"] == "tests.plugin"
    assert args.args[1]["_skip_user_history"] is True
    assert args.args[1]["_platform_history_id"] == "webchat"

    # The same interaction ID is accepted only once while it is still running.
    replay = await asgi_client.post(
        f"/api/v1/chat/views/{record['id']}/actions",
        json=payload,
        headers=_jwt_headers(),
    )
    assert replay.status_code == 409
    assert replay.json()["code"] == "ACTION_IN_PROGRESS"
    assert service.build_chat_stream.await_count == 1

    store.finish(record["id"], "interaction-1")
    conflict = await asgi_client.post(
        f"/api/v1/chat/views/{record['id']}/actions",
        json={**payload, "interaction_id": "interaction-2", "expected_revision": 9},
        headers=_jwt_headers(),
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "REVISION_CONFLICT"
    assert conflict.json()["snapshot"] == {
        "data": {"count": 1},
        "revision": 1,
    }


@pytest.mark.asyncio
async def test_run_chat_view_action_rejects_undeclared_action_and_marks_dispatch_failure(
    asgi_app: FastAPI,
    asgi_client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = _store(tmp_path)
    record = _view_record(store)
    monkeypatch.setattr(chat_routes, "view_store", store)
    service = _chat_service(record)
    asgi_app.state.services.chat = service

    denied = await asgi_client.post(
        f"/api/v1/chat/views/{record['id']}/actions",
        json={
            "action_id": "delete",
            "interaction_id": "interaction-1",
            "expected_revision": 1,
        },
        headers=_jwt_headers(),
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "ACTION_NOT_ALLOWED"

    async def fail(*_args, **_kwargs):
        raise RuntimeError("dispatch failed")

    service.build_chat_stream = AsyncMock(side_effect=fail)

    with pytest.raises(RuntimeError, match="dispatch failed"):
        await asgi_client.post(
            f"/api/v1/chat/views/{record['id']}/actions",
            json={
                "action_id": "approve",
                "interaction_id": "interaction-2",
                "expected_revision": 1,
            },
            headers=_jwt_headers(),
        )
    outcome = store.action_outcome(record["id"], "interaction-2")
    assert outcome["error"]["code"] == "ACTION_FAILED"


@pytest.mark.asyncio
async def test_get_chat_view_action_replays_or_reports_missing(
    asgi_app: FastAPI,
    asgi_client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = _store(tmp_path)
    record = _view_record(store)
    monkeypatch.setattr(chat_routes, "view_store", store)
    service = _chat_service(record)
    asgi_app.state.services.chat = service
    request = ViewActionRequest(
        action_id="approve",
        interaction_id="interaction-1",
        expected_revision=1,
    )
    store.begin(record["id"], request)
    store.finish(record["id"], "interaction-1", {"count": 2})

    response = await asgi_client.get(
        f"/api/v1/chat/views/{record['id']}/actions/interaction-1",
        headers=_jwt_headers(),
    )
    assert response.status_code == 200
    assert response.json()["snapshot"] == {"data": {"count": 2}, "revision": 2}

    missing = await asgi_client.get(
        f"/api/v1/chat/views/{record['id']}/actions/missing",
        headers=_jwt_headers(),
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "ACTION_NOT_FOUND"


@pytest.mark.asyncio
async def test_raw_chat_view_asset_routes_enforce_cookie_and_origin(
    asgi_app: FastAPI,
    asgi_client: httpx.AsyncClient,
    tmp_path: Path,
) -> None:
    sessions = ChatViewSessionService(_view_registry(tmp_path), "route-test-secret")
    asgi_app.state.services.chat_view_sessions = sessions

    sdk = await asgi_client.get(sessions.sdk_path)
    assert sdk.status_code == 200
    assert sdk.content == sessions.sdk_bytes
    assert sdk.headers["cache-control"].startswith("public")
    missing_sdk = await asgi_client.get("/api/chat-views/v1/sdk.bad.js")
    assert missing_sdk.status_code == 404

    created = await sessions.create_session(
        username="fastapi-v1-test",
        auth_session_id="sid-1",
        view_id="view-1",
        module="tests.plugin",
        name="card",
        version=1,
    )
    shell_path = str(created.data["iframe_url"])
    handle = shell_path.strip("/").split("/")[-1]
    shell_headers = {
        "Cookie": f"{CHAT_VIEW_SESSION_COOKIE_NAME}={created.cookie_secret}",
    }
    shell = await asgi_client.get(shell_path, headers=shell_headers)
    assert shell.status_code == 200
    assert shell.headers["content-security-policy"].startswith("sandbox allow-scripts")
    assert shell.headers["x-content-type-options"] == "nosniff"
    assert shell.headers["cache-control"] == "private, no-store"
    assert b"astrbot-chat-view-root" in shell.content

    no_cookie = await asgi_client.get(shell_path)
    assert no_cookie.status_code == 401
    wrong_cookie = await asgi_client.get(
        shell_path,
        headers={"Cookie": f"{CHAT_VIEW_SESSION_COOKIE_NAME}=wrong"},
    )
    assert wrong_cookie.status_code == 404
    with_query = await asgi_client.get(
        f"{shell_path}?token=1",
        headers=shell_headers,
    )
    assert with_query.status_code == 401

    bundle_id = await sessions.bundle_id_for_session(handle)
    bundle_path = f"/api/chat-views/v1/bundles/{bundle_id}/views/card/app.js"
    asset = await asgi_client.get(
        bundle_path,
        headers={"Origin": "http://testserver"},
    )
    assert asset.status_code == 200
    assert asset.headers["access-control-allow-origin"] == "http://testserver"
    assert asset.headers["cache-control"].startswith("public")

    with_cookie = await asgi_client.get(
        bundle_path,
        headers={
            "Origin": "http://testserver",
            "Cookie": "a=b",
        },
    )
    assert with_cookie.status_code == 403
    bad_origin = await asgi_client.get(
        bundle_path,
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403
    absent = await asgi_client.get(
        f"/api/chat-views/v1/bundles/{bundle_id}/views/card/missing.js"
    )
    assert absent.status_code == 404
    await sessions.shutdown()
