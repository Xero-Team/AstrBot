from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import astrbot.dashboard.services.chat_view_session_service as session_module
from astrbot.core.message.interactive_ui import ViewSpec
from astrbot.core.star.star import PluginRegistry, StarMetadata
from astrbot.dashboard.responses import ApiError
from astrbot.dashboard.services.chat_view_session_service import (
    CHAT_VIEW_SESSION_COOKIE_NAME,
    ChatViewSessionService,
    RawChatViewError,
    build_view_bundle_id,
)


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
        module="views/card/app.js",
        styles=["views/card/style.css"],
        assets_manifest="views/card/assets.v1.json",
        actions=["approve"],
    )


def _registry(tmp_path: Path, spec: ViewSpec | None = None):
    root = tmp_path / "plugin"
    root.mkdir()
    files = [
        _write_asset(root, "views/card/app.js", b"export default 1;\n"),
        _write_asset(root, "views/card/style.css", b"body { color: red; }\n"),
        _write_asset(root, "views/card/icon.png", b"\x89PNG\r\n\x1a\nfixture"),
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
        views=[spec or _spec()],
        dashboard_root=root.resolve(),
    )
    registry = PluginRegistry()
    registry.publish(metadata)
    return registry, metadata, root


def _service(tmp_path: Path) -> ChatViewSessionService:
    registry, _metadata, _root = _registry(tmp_path)
    return ChatViewSessionService(registry, "session-test-secret")


async def _create(service: ChatViewSessionService, **overrides):
    values = {
        "username": "alice",
        "auth_session_id": "sid-1",
        "view_id": "view-1",
        "module": "tests.plugin",
        "name": "card",
        "version": 1,
    }
    values.update(overrides)
    return await service.create_session(**values)


def _handle(created) -> str:
    return str(created.data["iframe_url"]).strip("/").split("/")[-1]


@pytest.mark.asyncio
async def test_chat_view_session_shell_and_assets(tmp_path: Path) -> None:
    registry, metadata, root = _registry(tmp_path)
    service = ChatViewSessionService(registry, "session-test-secret")
    created = await _create(service)

    assert created.data["protocol_version"] == 1
    assert created.data["iframe_url"].startswith("/api/chat-views/v1/sessions/")
    assert created.cookie_path == created.data["iframe_url"]
    assert created.cookie_max_age == int(
        session_module.CHAT_VIEW_SESSION_ABSOLUTE_TTL.total_seconds()
    )
    assert CHAT_VIEW_SESSION_COOKIE_NAME == "astrbot_chat_view"
    handle = _handle(created)
    record = service._sessions[handle]
    assert record.secret_hash != created.cookie_secret.encode()
    assert record.view_id == "view-1"

    with pytest.raises(RawChatViewError) as missing:
        await service.render_shell(handle, None, "https://dashboard.example")
    assert missing.value.status_code == 401
    with pytest.raises(RawChatViewError) as mismatch:
        await service.render_shell(handle, "wrong", "https://dashboard.example")
    assert mismatch.value.status_code == 404

    shell = await service.render_shell(
        handle,
        created.cookie_secret,
        "https://dashboard.example",
    )
    text = shell.decode()
    assert 'id="astrbot-chat-view-root"' in text
    assert service.sdk_path in text
    assert 'crossorigin="anonymous"' in text
    assert "/api/chat-views/v1/bundles/" in text
    assert created.cookie_secret not in text
    assert handle not in text

    bundle_id = await service.bundle_id_for_session(handle)
    assert len(bundle_id) == 64
    policy = service.content_security_policy("https://dashboard.example", bundle_id)
    assert "sandbox allow-scripts" in policy
    assert "connect-src 'none'" in policy
    assert "frame-ancestors 'self'" in policy
    assert (
        f"script-src https://dashboard.example{service.sdk_path} "
        f"https://dashboard.example/api/chat-views/v1/bundles/{bundle_id}/"
    ) in policy

    asset = await service.resolve_bundle_asset(bundle_id, "views/card/app.js")
    assert asset.content_type in {"text/javascript", "application/javascript"}
    assert asset.size == len(b"export default 1;\n")
    assert asset.path.resolve() == (root / "views/card/app.js").resolve()

    for bundle, path in (
        ("bad", "views/card/app.js"),
        (bundle_id, "../card/app.js"),
        (bundle_id, "views/card/missing.js"),
    ):
        with pytest.raises(RawChatViewError) as exc:
            await service.resolve_bundle_asset(bundle, path)
        assert exc.value.status_code == 404

    metadata.activated = False
    with pytest.raises(RawChatViewError):
        await service.resolve_bundle_asset(bundle_id, "views/card/app.js")
    with pytest.raises(RawChatViewError):
        await service.render_shell(
            handle,
            created.cookie_secret,
            "https://dashboard.example",
        )
    assert handle not in service._sessions
    await service.shutdown()


@pytest.mark.asyncio
async def test_chat_view_session_rejects_missing_bundle_and_limits_sessions(
    tmp_path: Path,
    monkeypatch,
) -> None:
    registry, metadata, _root = _registry(tmp_path)
    service = ChatViewSessionService(registry, "session-test-secret")

    with pytest.raises(ApiError) as unavailable:
        await _create(service, name="missing")
    assert unavailable.value.status_code == 404

    (metadata.dashboard_root / "views/card/app.js").write_bytes(b"tampered")
    with pytest.raises(ApiError):
        await _create(service)

    (metadata.dashboard_root / "views/card/app.js").write_bytes(b"export default 1;\n")

    monkeypatch.setattr(session_module, "CHAT_VIEW_SESSION_MAX_PER_USER", 2)
    monkeypatch.setattr(session_module, "CHAT_VIEW_SESSION_MAX_GLOBAL", 3)
    base = datetime.now(UTC)
    first = await _create(service)
    service._sessions[_handle(first)].last_accessed_at = base
    second = await _create(service)
    service._sessions[_handle(second)].last_accessed_at = base + timedelta(seconds=1)
    third = await _create(service)
    service._sessions[_handle(third)].last_accessed_at = base + timedelta(seconds=2)
    assert len(service._sessions) == 2
    assert _handle(first) not in service._sessions
    assert _handle(second) in service._sessions
    assert _handle(third) in service._sessions

    bob = await _create(service, username="bob", auth_session_id="sid-2")
    service._sessions[_handle(bob)].last_accessed_at = base + timedelta(seconds=3)
    carol = await _create(service, username="carol", auth_session_id="sid-3")
    service._sessions[_handle(carol)].last_accessed_at = base + timedelta(seconds=4)
    assert len(service._sessions) == 3
    assert _handle(second) not in service._sessions
    assert {_handle(third), _handle(bob), _handle(carol)} == set(service._sessions)

    removed = _handle(third)
    await service.revoke_by_auth_session_id("sid-1")
    assert removed not in service._sessions
    assert _handle(bob) in service._sessions

    service._sessions[_handle(bob)].last_accessed_at = base - timedelta(hours=3)
    await service.create_session(
        username="dave",
        auth_session_id="sid-4",
        view_id="view-1",
        module="tests.plugin",
        name="card",
        version=1,
    )
    assert _handle(bob) not in service._sessions
    await service.shutdown()
    assert service._sessions == {}
    assert service._handle_by_instance == {}


@pytest.mark.asyncio
async def test_chat_view_session_bundle_id_is_content_addressed(
    tmp_path: Path,
) -> None:
    registry, _metadata, _root = _registry(tmp_path)
    service = ChatViewSessionService(registry, "session-test-secret")

    created = await _create(service)

    assert build_view_bundle_id({}) == hashlib.sha256(b"[]").hexdigest()
    assert service.sdk_path == f"/api/chat-views/v1/sdk.{service.sdk_digest}.js"
    assert service.sdk_bytes
    assert hashlib.sha256(service.sdk_bytes).hexdigest() == service.sdk_digest
    assert created.data["handshake_nonce"]
    assert created.data["instance_id"]
    assert created.data["expires_at"].endswith("Z")
    handle = _handle(created)
    assert await service.bundle_id_for_session(handle) == (
        await service.bundle_id_for_session(handle)
    )
    await service.shutdown()


@pytest.mark.asyncio
async def test_chat_view_session_expiry_purges_sessions(tmp_path: Path) -> None:
    registry, _metadata, _root = _registry(tmp_path)
    service = ChatViewSessionService(registry, "session-test-secret")
    created = await _create(service)
    handle = _handle(created)

    later = datetime.now(UTC) + session_module.CHAT_VIEW_SESSION_ABSOLUTE_TTL
    async with service._lock:
        service._purge_expired_locked(later + timedelta(seconds=1))
    assert handle not in service._sessions
    await service.shutdown()
