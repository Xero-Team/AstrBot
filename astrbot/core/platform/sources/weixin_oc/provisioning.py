"""Dashboard provisioning capability for the Weixin OC platform adapter."""

from __future__ import annotations

from time import monotonic
from typing import Any

from astrbot.core.platform.provisioning import (
    PlatformProvisioningValidationError,
    PlatformRuntimeLookup,
    random_platform_id_suffix,
)

from .login_registration import (
    WeixinOCLoginRegistration,
    poll_weixin_oc_login_once,
    request_weixin_oc_login_qr,
)

_WEIXIN_LOGINS: dict[str, WeixinOCLoginRegistration] = {}
_MAX_WEIXIN_LOGINS = 256


def _prune_weixin_logins(now: float) -> None:
    for key in [
        key for key, login in _WEIXIN_LOGINS.items() if login.expires_at <= now
    ]:
        _WEIXIN_LOGINS.pop(key, None)


async def provision_weixin_oc_registration(
    *,
    action: str,
    payload: dict[str, Any],
    platform_config: dict[str, Any],
    platform_manager: PlatformRuntimeLookup | None = None,
) -> dict[str, Any]:
    """Start, poll, or verify the Weixin OC QR login flow."""

    # WebUI QR login starts at the official origin. Only iLink can change
    # the polling host, and only for the ticket it redirected.
    platform_config = platform_config.copy()
    platform_config.pop("weixin_oc_base_url", None)

    if action == "start":
        registration = await request_weixin_oc_login_qr(platform_config)
        now = monotonic()
        _prune_weixin_logins(now)
        if len(_WEIXIN_LOGINS) >= _MAX_WEIXIN_LOGINS:
            _WEIXIN_LOGINS.pop(next(iter(_WEIXIN_LOGINS)))
        _WEIXIN_LOGINS[registration.qrcode] = registration
        return {
            "status": "pending",
            "registration_code": registration.qrcode,
            "qrcode": registration.qrcode,
            "qrcode_img_content": registration.qrcode_img_content,
            "interval": registration.interval,
        }

    verify_code = str(payload.get("verify_code") or "").strip()
    if verify_code and (not verify_code.isascii() or not verify_code.isdecimal()):
        raise PlatformProvisioningValidationError("Invalid WeChat verification code")

    if action == "verify":
        from .weixin_oc_adapter import WeixinOCAdapter

        session_key = str(payload.get("registration_code") or "")
        platform_id = platform_config.get("id")
        for adapter in (
            platform_manager.loaded_platforms() if platform_manager is not None else ()
        ):
            if adapter.meta().id != platform_id or not isinstance(
                adapter, WeixinOCAdapter
            ):
                continue
            if adapter.submit_login_code(session_key, verify_code):
                return {"status": "verifying"}
            break
        raise PlatformProvisioningValidationError(
            "WeChat QR challenge is no longer active", 409
        )

    if action != "poll":
        raise PlatformProvisioningValidationError(f"Unsupported action: {action}")

    qrcode = str(
        payload.get("qrcode") or payload.get("registration_code") or ""
    ).strip()
    if not qrcode:
        raise PlatformProvisioningValidationError("Missing qrcode")
    login = _WEIXIN_LOGINS.get(qrcode)
    if login is None or login.expires_at <= monotonic():
        _WEIXIN_LOGINS.pop(qrcode, None)
        return {"status": "expired", "qr_status": "expired"}
    result = await poll_weixin_oc_login_once(
        platform_config=platform_config,
        qrcode=qrcode,
        redirect_host=login.redirect_host,
        verify_code=verify_code,
    )
    if host := result.pop("redirect_host", None):
        login.redirect_host = host
    if result["status"] not in {"pending", "verification_required", "retry"}:
        _WEIXIN_LOGINS.pop(qrcode, None)
    if result.get("status") == "created":
        result["platform_id_suffix"] = random_platform_id_suffix()
    return result
