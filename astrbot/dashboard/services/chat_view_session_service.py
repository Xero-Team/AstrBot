"""Chat view host resources: cookie-scoped Shell sessions, SDK, and bundles."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from astrbot.core.message.interactive_ui import (
    ViewError,
    resolve_view_spec,
)
from astrbot.core.star.dashboard_extension import (
    DashboardPageAsset,
    build_bundle_assets,
)
from astrbot.dashboard.responses import ApiError
from astrbot.dashboard.services.auth_service import derive_dashboard_secret

if TYPE_CHECKING:
    from astrbot.core.message.interactive_ui_types import ViewSpec
    from astrbot.core.star.star import PluginRegistry, StarMetadata

CHAT_VIEW_SESSION_COOKIE_NAME = "astrbot_chat_view"
CHAT_VIEW_SESSION_IDLE_TTL = timedelta(hours=2)
CHAT_VIEW_SESSION_ABSOLUTE_TTL = timedelta(hours=12)
CHAT_VIEW_SESSION_MAX_PER_USER = 32
CHAT_VIEW_SESSION_MAX_GLOBAL = 512
CHAT_VIEW_SESSION_SECRET_PURPOSE = b"dashboard-chat-view-session-secret-v1"


class RawChatViewError(Exception):
    """Minimal raw Chat view protocol failure."""

    def __init__(self, status_code: int) -> None:
        super().__init__("Chat view resource unavailable")
        self.status_code = status_code


@dataclass(frozen=True)
class CreatedChatViewSession:
    data: dict[str, object]
    cookie_secret: str
    cookie_path: str
    cookie_max_age: int


@dataclass(frozen=True)
class ChatViewBundleAsset:
    path: Path
    content_type: str
    size: int


@dataclass
class _ChatViewSessionRecord:
    handle: str
    secret_hash: bytes
    instance_id: str
    auth_session_id: str | None
    username: str
    view_id: str
    module: str
    name: str
    version: int
    created_at: datetime
    last_accessed_at: datetime
    expires_at: datetime


def build_view_bundle_id(assets: Mapping[str, DashboardPageAsset]) -> str:
    """Build the content address for one chat view frontend bundle."""
    canonical = [
        {"path": asset.path, "sha256": asset.sha256, "size": asset.size}
        for asset in sorted(assets.values(), key=lambda item: item.path)
    ]
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _hash_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(128 * 1024):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


class ChatViewSessionService:
    """Own short-lived authenticated Shell sessions and public view bundles."""

    def __init__(
        self,
        plugins: PluginRegistry,
        jwt_secret: str,
    ) -> None:
        self.plugins = plugins
        self._secret_key = derive_dashboard_secret(
            jwt_secret,
            CHAT_VIEW_SESSION_SECRET_PURPOSE,
        )
        self._sessions: dict[str, _ChatViewSessionRecord] = {}
        self._handle_by_instance: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._sdk = (
            Path(__file__).resolve().parents[1] / "chat_view_sdk.js"
        ).read_bytes()
        self.sdk_digest = hashlib.sha256(self._sdk).hexdigest()
        self.sdk_path = f"/api/chat-views/v1/sdk.{self.sdk_digest}.js"

    @property
    def sdk_bytes(self) -> bytes:
        return self._sdk

    def _digest_secret(self, secret: str) -> bytes:
        return hmac.new(self._secret_key, secret.encode(), hashlib.sha256).digest()

    @staticmethod
    def _bundle_assets(
        plugin: StarMetadata,
        spec: ViewSpec,
    ) -> Mapping[str, DashboardPageAsset] | None:
        root = plugin.dashboard_root
        if root is None:
            return None
        try:
            return build_bundle_assets(
                root,
                module=spec.module,
                styles=spec.styles,
                assets_manifest=spec.assets_manifest,
            )
        except Exception:
            return None

    def _resolve(
        self,
        module: str,
        name: str,
        version: int,
    ) -> tuple[StarMetadata, ViewSpec, Mapping[str, DashboardPageAsset]]:
        plugin, spec = resolve_view_spec(
            module,
            name,
            version,
            plugins=self.plugins,
        )
        assets = self._bundle_assets(plugin, spec)
        if assets is None:
            raise ViewError("VIEW_UNAVAILABLE", "View resources are unavailable.")
        return plugin, spec, assets

    async def create_session(
        self,
        *,
        username: str,
        auth_session_id: str | None,
        view_id: str,
        module: str,
        name: str,
        version: int,
    ) -> CreatedChatViewSession:
        """Create one cookie-scoped Shell session for an authorized view."""
        try:
            self._resolve(module, name, version)
        except ViewError as exc:
            raise ApiError("View resources are unavailable.", status_code=404) from exc
        now = datetime.now(UTC)
        handle = secrets.token_urlsafe(48)
        secret = secrets.token_urlsafe(48)
        instance_id = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        expires_at = now + CHAT_VIEW_SESSION_ABSOLUTE_TTL
        record = _ChatViewSessionRecord(
            handle=handle,
            secret_hash=self._digest_secret(secret),
            instance_id=instance_id,
            auth_session_id=auth_session_id,
            username=username,
            view_id=view_id,
            module=module,
            name=name,
            version=version,
            created_at=now,
            last_accessed_at=now,
            expires_at=expires_at,
        )
        async with self._lock:
            self._purge_expired_locked(now)
            owned = sorted(
                (item for item in self._sessions.values() if item.username == username),
                key=lambda item: item.last_accessed_at,
            )
            while len(owned) >= CHAT_VIEW_SESSION_MAX_PER_USER:
                self._remove_locked(owned.pop(0).handle)
            while len(self._sessions) >= CHAT_VIEW_SESSION_MAX_GLOBAL:
                oldest = min(
                    self._sessions.values(),
                    key=lambda item: item.last_accessed_at,
                )
                self._remove_locked(oldest.handle)
            self._sessions[handle] = record
            self._handle_by_instance[instance_id] = handle
        path = f"/api/chat-views/v1/sessions/{handle}/"
        return CreatedChatViewSession(
            data={
                "protocol_version": 1,
                "instance_id": instance_id,
                "iframe_url": path,
                "handshake_nonce": nonce,
                "expires_at": expires_at.isoformat().replace("+00:00", "Z"),
            },
            cookie_secret=secret,
            cookie_path=path,
            cookie_max_age=int(CHAT_VIEW_SESSION_ABSOLUTE_TTL.total_seconds()),
        )

    async def render_shell(
        self,
        handle: str,
        cookie_secret: str | None,
        dashboard_origin: str,
    ) -> bytes:
        """Render the sandboxed Shell for one authenticated session."""
        if not cookie_secret:
            raise RawChatViewError(401)
        now = datetime.now(UTC)
        async with self._lock:
            self._purge_expired_locked(now)
            record = self._sessions.get(handle)
            if record is None or not hmac.compare_digest(
                record.secret_hash,
                self._digest_secret(cookie_secret),
            ):
                raise RawChatViewError(404)
            record.last_accessed_at = now
            module, name, version = record.module, record.name, record.version
        try:
            _, spec, assets = self._resolve(module, name, version)
        except ViewError:
            async with self._lock:
                self._remove_locked(handle)
            raise RawChatViewError(404) from None
        bundle_id = build_view_bundle_id(assets)
        bundle_prefix = f"/api/chat-views/v1/bundles/{bundle_id}/"
        styles = "\n".join(
            '    <link rel="stylesheet" '
            f'href="{html.escape(bundle_prefix + quote(style, safe="/"))}" '
            'crossorigin="anonymous" />'
            for style in spec.styles
        )
        module_url = html.escape(bundle_prefix + quote(spec.module, safe="/"))
        return (
            "<!doctype html>\n"
            '<html lang="en" data-theme="dark">\n'
            "  <head>\n"
            '    <meta charset="utf-8" />\n'
            '    <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
            '    <meta name="color-scheme" content="dark" />\n'
            f"{styles}\n"
            "  </head>\n"
            "  <body>\n"
            '    <div id="astrbot-chat-view-root"></div>\n'
            f'    <script src="{html.escape(self.sdk_path)}"></script>\n'
            f'    <script type="module" src="{module_url}" '
            'crossorigin="anonymous"></script>\n'
            "  </body>\n"
            "</html>\n"
        ).encode()

    def content_security_policy(self, dashboard_origin: str, bundle_id: str) -> str:
        sdk_source = f"{dashboard_origin}{self.sdk_path}"
        asset_source = f"{dashboard_origin}/api/chat-views/v1/bundles/{bundle_id}/"
        return "; ".join(
            (
                "sandbox allow-scripts",
                "default-src 'none'",
                f"script-src {sdk_source} {asset_source}",
                f"style-src {asset_source}",
                f"img-src {asset_source} data: blob:",
                f"font-src {asset_source} data:",
                f"media-src {asset_source} blob:",
                "connect-src 'none'",
                "object-src 'none'",
                "base-uri 'none'",
                "frame-src 'none'",
                "form-action 'none'",
                "navigate-to 'none'",
                "frame-ancestors 'self'",
                "worker-src 'none'",
            )
        )

    async def bundle_id_for_session(self, handle: str) -> str:
        async with self._lock:
            record = self._sessions.get(handle)
            if record is None:
                raise RawChatViewError(404)
            module, name, version = record.module, record.name, record.version
        try:
            _, _, assets = self._resolve(module, name, version)
        except ViewError:
            raise RawChatViewError(404) from None
        return build_view_bundle_id(assets)

    async def resolve_bundle_asset(
        self,
        bundle_id: str,
        asset_path: str,
    ) -> ChatViewBundleAsset:
        if len(bundle_id) != 64 or any(
            ch not in "0123456789abcdef" for ch in bundle_id
        ):
            raise RawChatViewError(404)
        if (
            not asset_path
            or "\\" in asset_path
            or "\x00" in asset_path
            or any(part in {"", ".", ".."} for part in asset_path.split("/"))
        ):
            raise RawChatViewError(404)
        selected: tuple[StarMetadata, DashboardPageAsset] | None = None
        for plugin in self.plugins.all():
            if not plugin.activated or plugin.star_cls is None:
                continue
            for spec in plugin.views:
                assets = self._bundle_assets(plugin, spec)
                if assets is None or build_view_bundle_id(assets) != bundle_id:
                    continue
                asset = assets.get(asset_path)
                if asset is not None:
                    selected = plugin, asset
                    break
            if selected is not None:
                break
        if selected is None:
            raise RawChatViewError(404)
        plugin, asset = selected
        root = plugin.dashboard_root
        if root is None:
            raise RawChatViewError(404)
        try:
            resolved_root = root.resolve(strict=True)
            resolved = asset.resolved_path.resolve(strict=True)
            if not resolved.is_relative_to(resolved_root) or not resolved.is_file():
                raise OSError
            size, digest = await asyncio.to_thread(_hash_file, resolved)
        except OSError as exc:
            raise RawChatViewError(404) from exc
        if size != asset.size or digest != asset.sha256:
            raise RawChatViewError(404)
        return ChatViewBundleAsset(
            path=resolved,
            content_type=asset.content_type,
            size=size,
        )

    async def revoke_by_auth_session_id(self, auth_session_id: str) -> None:
        async with self._lock:
            for handle, record in tuple(self._sessions.items()):
                if record.auth_session_id == auth_session_id:
                    self._remove_locked(handle)

    def _purge_expired_locked(self, now: datetime) -> None:
        for handle, record in tuple(self._sessions.items()):
            if (
                record.expires_at <= now
                or record.last_accessed_at + CHAT_VIEW_SESSION_IDLE_TTL <= now
            ):
                self._remove_locked(handle)

    def _remove_locked(self, handle: str) -> None:
        record = self._sessions.pop(handle, None)
        if record is not None:
            self._handle_by_instance.pop(record.instance_id, None)

    async def shutdown(self) -> None:
        async with self._lock:
            self._sessions.clear()
            self._handle_by_instance.clear()
