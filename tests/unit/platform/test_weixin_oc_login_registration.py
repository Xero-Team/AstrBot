import asyncio
import time
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from astrbot.core.platform.provisioning import PlatformProvisioningValidationError
from astrbot.core.platform.sources.weixin_oc import login_registration
from astrbot.core.platform.sources.weixin_oc import provisioning as weixin_provisioning
from astrbot.core.platform.sources.weixin_oc.login_registration import (
    DEFAULT_WEIXIN_OC_BASE_URL,
    WeixinOCLoginRegistration,
    normalize_weixin_oc_base_url,
    poll_weixin_oc_login_once,
    request_weixin_oc_login_qr,
    weixin_oc_login_result,
)
from astrbot.core.platform.sources.weixin_oc.provisioning import (
    provision_weixin_oc_registration,
)
from astrbot.core.platform.sources.weixin_oc.weixin_oc_adapter import (
    OpenClawLoginSession,
    WeixinOCAdapter,
)
from astrbot.core.platform.sources.weixin_oc.weixin_oc_client import (
    WeixinOCUnavailable,
)

pytestmark = pytest.mark.platform


@pytest.fixture(autouse=True)
def _clear_weixin_logins():
    weixin_provisioning._WEIXIN_LOGINS.clear()
    yield
    weixin_provisioning._WEIXIN_LOGINS.clear()


def _registration(
    qrcode: str = "qr-1",
    *,
    expires_at: float | None = None,
) -> WeixinOCLoginRegistration:
    registration = WeixinOCLoginRegistration(
        qrcode=qrcode,
        qrcode_img_content="img",
        interval=1,
    )
    if expires_at is not None:
        registration.expires_at = expires_at
    return registration


def _login_session(
    *,
    session_key: str = "session-1",
    login_status: str = "pending",
    verify_code: str = "",
    started_at: float | None = None,
) -> OpenClawLoginSession:
    return OpenClawLoginSession(
        session_key=session_key,
        qrcode="qr-1",
        qrcode_img_content="img",
        started_at=started_at if started_at is not None else time.time(),
        login_status=login_status,
        verify_code=verify_code,
    )


def test_normalize_weixin_oc_base_url_uses_default_and_strips_slash():
    assert normalize_weixin_oc_base_url("") == DEFAULT_WEIXIN_OC_BASE_URL
    assert (
        normalize_weixin_oc_base_url("https://ilinkai.weixin.qq.com/")
        == DEFAULT_WEIXIN_OC_BASE_URL
    )


def test_weixin_oc_login_result_maps_confirmed_payload():
    result = weixin_oc_login_result(
        {
            "status": "confirmed",
            "bot_token": "token",
            "ilink_bot_id": "bot-id",
            "baseurl": "https://ilink-c.weixin.qq.com/",
            "ilink_user_id": "user-id",
        },
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    )

    assert result == {
        "status": "created",
        "qr_status": "confirmed",
        "weixin_oc_token": "token",
        "weixin_oc_account_id": "bot-id",
        "weixin_oc_base_url": "https://ilink-c.weixin.qq.com",
        "weixin_oc_user_id": "user-id",
    }


def test_weixin_oc_login_result_maps_wait_expired_and_cancel_payloads():
    assert weixin_oc_login_result(
        {"status": "wait"},
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {"status": "pending", "qr_status": "wait"}
    assert weixin_oc_login_result(
        {"status": "scaned"},
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {"status": "pending", "qr_status": "scaned"}

    assert weixin_oc_login_result(
        {"status": "expired"},
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {"status": "expired", "qr_status": "expired", "message": "二维码已过期"}

    assert weixin_oc_login_result(
        {"status": "canceled"},
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {"status": "denied", "qr_status": "canceled", "message": "用户取消登录"}


def test_weixin_oc_login_result_maps_verification_and_terminal_states():
    assert weixin_oc_login_result(
        {"status": "need_verifycode"},
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {"status": "verification_required", "qr_status": "need_verifycode"}
    assert weixin_oc_login_result(
        {"status": "confirmed_but_need_verifycode"},
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {
        "status": "verification_required",
        "qr_status": "confirmed_but_need_verifycode",
    }
    assert weixin_oc_login_result(
        {"status": "verify_code_blocked"},
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {
        "status": "verification_blocked",
        "qr_status": "verify_code_blocked",
    }
    assert weixin_oc_login_result(
        {"status": "binded_redirect"},
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {"status": "already_bound", "qr_status": "binded_redirect"}
    assert weixin_oc_login_result(
        {"ret": 1, "status": "wait"},
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {"status": "retry", "qr_status": "wait"}
    assert weixin_oc_login_result(
        {"status": "confirmed"},
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {
        "status": "error",
        "qr_status": "confirmed",
        "message": "登录成功但未返回 token",
    }
    assert weixin_oc_login_result(
        {"status": "unexpected"},
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {
        "status": "error",
        "qr_status": "unexpected",
        "message": "Unexpected WeChat QR login status.",
    }


def test_weixin_oc_login_result_validates_redirect_host():
    assert weixin_oc_login_result(
        {
            "status": "scaned_but_redirect",
            "redirect_host": "ilink-b.weixin.qq.com",
        },
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {
        "status": "pending",
        "qr_status": "scaned_but_redirect",
        "redirect_host": "ilink-b.weixin.qq.com",
    }
    assert weixin_oc_login_result(
        {
            "status": "scaned_but_redirect",
            "redirect_host": "ilink-b.wechat.com",
        },
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    ) == {
        "status": "error",
        "qr_status": "scaned_but_redirect",
        "message": "Invalid WeChat redirect host",
    }
    assert (
        weixin_oc_login_result(
            {
                "status": "scaned_but_redirect",
                "redirect_host": "https://ilink-b.weixin.qq.com/path",
            },
            default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
        )["status"]
        == "error"
    )


def test_weixin_oc_login_result_falls_back_from_non_weixin_base_url():
    result = weixin_oc_login_result(
        {
            "status": "confirmed",
            "bot_token": "token",
            "baseurl": "https://evil.example/",
        },
        default_base_url=DEFAULT_WEIXIN_OC_BASE_URL,
    )
    assert result["weixin_oc_base_url"] == DEFAULT_WEIXIN_OC_BASE_URL


@pytest.mark.asyncio
async def test_request_weixin_oc_login_qr_sends_local_tokens(monkeypatch):
    client = AsyncMock()
    client.get_bot_qrcode.return_value = {
        "qrcode": "qr-1",
        "qrcode_img_content": "img",
    }
    client.close = AsyncMock()
    monkeypatch.setattr(login_registration, "_client", lambda **kwargs: client)

    registration = await request_weixin_oc_login_qr(
        {"id": "weixin-main", "weixin_oc_bot_type": "3"},
        local_token_list=["token-a"],
    )

    assert registration.qrcode == "qr-1"
    assert registration.qrcode_img_content == "img"
    assert registration.interval == 1
    client.get_bot_qrcode.assert_awaited_once_with("3", ["token-a"])
    client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_request_weixin_oc_login_qr_reads_saved_token(monkeypatch):
    client = AsyncMock()
    client.get_bot_qrcode.return_value = {
        "qrcode": "qr-1",
        "qrcode_img_content": "img",
    }
    client.close = AsyncMock()
    monkeypatch.setattr(login_registration, "_client", lambda **kwargs: client)

    await request_weixin_oc_login_qr({"weixin_oc_token": " saved-token "})

    client.get_bot_qrcode.assert_awaited_once_with("3", ["saved-token"])


@pytest.mark.asyncio
async def test_request_weixin_oc_login_qr_rejects_incomplete_payload(monkeypatch):
    client = AsyncMock()
    client.get_bot_qrcode.return_value = {"qrcode": "qr-1"}
    client.close = AsyncMock()
    monkeypatch.setattr(login_registration, "_client", lambda **kwargs: client)

    with pytest.raises(RuntimeError, match="个人微信二维码响应格式异常"):
        await request_weixin_oc_login_qr({})


@pytest.mark.asyncio
async def test_poll_weixin_oc_login_once_uses_default_origin(monkeypatch):
    client = AsyncMock()
    client.get_qrcode_status.return_value = {"status": "wait"}
    client.close = AsyncMock()
    factory = {}
    monkeypatch.setattr(
        login_registration,
        "_client",
        lambda **kwargs: factory.update(kwargs) or client,
    )

    result = await poll_weixin_oc_login_once(
        platform_config={
            "id": "weixin-main",
            "weixin_oc_base_url": "https://evil.example",
        },
        qrcode="qr-1",
        verify_code="0123",
    )

    assert result == {"status": "pending", "qr_status": "wait"}
    assert factory["base_url"] == DEFAULT_WEIXIN_OC_BASE_URL
    status_call = client.get_qrcode_status.await_args.kwargs
    assert status_call["base_url"] == DEFAULT_WEIXIN_OC_BASE_URL
    assert status_call["verify_code"] == "0123"
    assert status_call["timeout_ms"] == 35_000


@pytest.mark.asyncio
async def test_poll_weixin_oc_login_once_uses_validated_redirect_host(monkeypatch):
    client = AsyncMock()
    client.get_qrcode_status.return_value = {
        "status": "scaned_but_redirect",
        "redirect_host": "ilink-b.weixin.qq.com",
    }
    client.close = AsyncMock()
    factory = {}
    monkeypatch.setattr(
        login_registration,
        "_client",
        lambda **kwargs: factory.update(kwargs) or client,
    )

    result = await poll_weixin_oc_login_once(
        platform_config={"id": "weixin-main"},
        qrcode="qr-1",
        redirect_host="ilink-b.weixin.qq.com",
    )

    assert result == {
        "status": "pending",
        "qr_status": "scaned_but_redirect",
        "redirect_host": "ilink-b.weixin.qq.com",
    }
    assert factory["base_url"] == "https://ilink-b.weixin.qq.com"
    status_call = client.get_qrcode_status.await_args.kwargs
    assert status_call["base_url"] == "https://ilink-b.weixin.qq.com"


@pytest.mark.asyncio
async def test_poll_weixin_oc_login_once_rejects_invalid_inputs():
    with pytest.raises(ValueError, match="Missing qrcode"):
        await poll_weixin_oc_login_once(platform_config={}, qrcode="")
    with pytest.raises(ValueError, match="Invalid WeChat redirect host"):
        await poll_weixin_oc_login_once(
            platform_config={},
            qrcode="qr-1",
            redirect_host="evil.example",
        )
    with pytest.raises(ValueError, match="Invalid WeChat redirect host"):
        await poll_weixin_oc_login_once(
            platform_config={},
            qrcode="qr-1",
            redirect_host="ilink.wechat.com",
        )
    with pytest.raises(ValueError, match="Invalid WeChat verification code"):
        await poll_weixin_oc_login_once(
            platform_config={},
            qrcode="qr-1",
            verify_code="12a",
        )


@pytest.mark.asyncio
async def test_poll_weixin_oc_login_once_recovers_from_transport_failures(monkeypatch):
    cases: list[tuple[Exception, str, dict[str, str]]] = [
        (TimeoutError(), "", {"status": "pending", "qr_status": "wait"}),
        (TimeoutError(), "1234", {"status": "retry", "qr_status": "wait"}),
        (
            aiohttp.ClientConnectionError("down"),
            "",
            {"status": "retry", "qr_status": "wait"},
        ),
        (WeixinOCUnavailable("busy"), "", {"status": "retry", "qr_status": "wait"}),
    ]
    for error, verify_code, expected in cases:
        client = AsyncMock()
        client.get_qrcode_status.side_effect = error
        client.close = AsyncMock()
        monkeypatch.setattr(
            login_registration,
            "_client",
            lambda _bound_client=client, **kwargs: _bound_client,
        )

        result = await poll_weixin_oc_login_once(
            platform_config={},
            qrcode="qr-1",
            verify_code=verify_code,
        )

        assert result == expected


@pytest.mark.asyncio
async def test_provision_start_tracks_registration_and_strips_saved_base_url(
    monkeypatch,
):
    captured = {}

    async def fake_request(config, **kwargs):
        captured.update(config)
        return _registration()

    monkeypatch.setattr(
        weixin_provisioning,
        "request_weixin_oc_login_qr",
        fake_request,
    )

    result = await provision_weixin_oc_registration(
        action="start",
        payload={},
        platform_config={
            "id": "weixin-main",
            "weixin_oc_base_url": "https://evail.example",
        },
    )

    assert result == {
        "status": "pending",
        "registration_code": "qr-1",
        "qrcode": "qr-1",
        "qrcode_img_content": "img",
        "interval": 1,
    }
    assert "weixin_oc_base_url" not in captured
    assert weixin_provisioning._WEIXIN_LOGINS["qr-1"].qrcode_img_content == "img"


def test_prune_weixin_logins_drops_expired_entries():
    weixin_provisioning._WEIXIN_LOGINS["expired"] = _registration(
        "expired",
        expires_at=0,
    )
    weixin_provisioning._WEIXIN_LOGINS["live"] = _registration("live")

    weixin_provisioning._prune_weixin_logins(monotonic())

    assert set(weixin_provisioning._WEIXIN_LOGINS) == {"live"}


@pytest.mark.asyncio
async def test_provision_start_caps_tracked_sessions(monkeypatch):
    monkeypatch.setattr(weixin_provisioning, "_MAX_WEIXIN_LOGINS", 1)
    next_qr = {"value": "qr-1"}

    async def fake_request(config, **kwargs):
        return _registration(next_qr["value"])

    monkeypatch.setattr(
        weixin_provisioning,
        "request_weixin_oc_login_qr",
        fake_request,
    )

    await provision_weixin_oc_registration(
        action="start",
        payload={},
        platform_config={"id": "weixin-main"},
    )
    next_qr["value"] = "qr-2"
    await provision_weixin_oc_registration(
        action="start",
        payload={},
        platform_config={"id": "weixin-main"},
    )

    assert set(weixin_provisioning._WEIXIN_LOGINS) == {"qr-2"}


@pytest.mark.asyncio
async def test_provision_poll_unknown_or_expired_session_returns_expired(monkeypatch):
    called = False

    async def fail_poll(**kwargs):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(
        weixin_provisioning,
        "poll_weixin_oc_login_once",
        fail_poll,
    )

    result = await provision_weixin_oc_registration(
        action="poll",
        payload={"registration_code": "missing"},
        platform_config={"id": "weixin-main"},
    )
    assert result == {"status": "expired", "qr_status": "expired"}
    assert not called

    weixin_provisioning._WEIXIN_LOGINS["old"] = _registration(
        "old",
        expires_at=0,
    )
    result = await provision_weixin_oc_registration(
        action="poll",
        payload={"registration_code": "old"},
        platform_config={"id": "weixin-main"},
    )
    assert result == {"status": "expired", "qr_status": "expired"}
    assert "old" not in weixin_provisioning._WEIXIN_LOGINS


@pytest.mark.asyncio
async def test_provision_poll_forwards_session_state_and_tracks_redirect(monkeypatch):
    calls = []

    async def fake_poll(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {
                "status": "pending",
                "qr_status": "scaned_but_redirect",
                "redirect_host": "ilink-b.weixin.qq.com",
            }
        return {"status": "created", "qr_status": "confirmed"}

    monkeypatch.setattr(
        weixin_provisioning,
        "poll_weixin_oc_login_once",
        fake_poll,
    )
    weixin_provisioning._WEIXIN_LOGINS["qr-1"] = _registration("qr-1")

    first = await provision_weixin_oc_registration(
        action="poll",
        payload={"registration_code": "qr-1", "verify_code": "1234"},
        platform_config={"id": "weixin-main"},
    )

    assert first == {"status": "pending", "qr_status": "scaned_but_redirect"}
    assert calls[0]["qrcode"] == "qr-1"
    assert calls[0]["verify_code"] == "1234"
    assert calls[0]["redirect_host"] == ""
    assert (
        weixin_provisioning._WEIXIN_LOGINS["qr-1"].redirect_host
        == "ilink-b.weixin.qq.com"
    )

    second = await provision_weixin_oc_registration(
        action="poll",
        payload={"registration_code": "qr-1"},
        platform_config={"id": "weixin-main"},
    )

    assert calls[1]["redirect_host"] == "ilink-b.weixin.qq.com"
    assert second["status"] == "created"
    assert second["platform_id_suffix"].startswith("_")
    assert len(second["platform_id_suffix"]) == 5
    assert "qr-1" not in weixin_provisioning._WEIXIN_LOGINS


@pytest.mark.asyncio
async def test_provision_poll_keeps_session_for_recoverable_states(monkeypatch):
    for status in ("retry", "verification_required", "pending"):
        weixin_provisioning._WEIXIN_LOGINS["qr-1"] = _registration("qr-1")

        async def fake_poll(status=status, **kwargs):
            return {"status": status, "qr_status": "wait"}

        monkeypatch.setattr(
            weixin_provisioning,
            "poll_weixin_oc_login_once",
            fake_poll,
        )

        result = await provision_weixin_oc_registration(
            action="poll",
            payload={"registration_code": "qr-1"},
            platform_config={"id": "weixin-main"},
        )

        assert result == {"status": status, "qr_status": "wait"}
        assert "qr-1" in weixin_provisioning._WEIXIN_LOGINS


@pytest.mark.asyncio
async def test_provision_rejects_invalid_verification_code():
    with pytest.raises(
        PlatformProvisioningValidationError,
        match="Invalid WeChat verification code",
    ):
        await provision_weixin_oc_registration(
            action="poll",
            payload={"registration_code": "qr-1", "verify_code": "12a"},
            platform_config={"id": "weixin-main"},
        )
    with pytest.raises(
        PlatformProvisioningValidationError,
        match="Invalid WeChat verification code",
    ):
        await provision_weixin_oc_registration(
            action="verify",
            payload={"registration_code": "session-1", "verify_code": "１２３"},
            platform_config={"id": "weixin-main"},
        )


@pytest.mark.asyncio
async def test_provision_rejects_unsupported_action():
    with pytest.raises(
        PlatformProvisioningValidationError,
        match="Unsupported action: reset",
    ):
        await provision_weixin_oc_registration(
            action="reset",
            payload={},
            platform_config={"id": "weixin-main"},
        )


@pytest.mark.asyncio
async def test_provision_verify_submits_code_to_active_adapter():
    adapter = WeixinOCAdapter({"id": "weixin-main"}, {}, asyncio.Queue())
    adapter._login_session = _login_session(login_status="verification_required")
    manager = SimpleNamespace(loaded_platforms=lambda: (adapter,))

    result = await provision_weixin_oc_registration(
        action="verify",
        payload={
            "registration_code": "session-1",
            "verify_code": "0123",
        },
        platform_config={"id": "weixin-main"},
        platform_manager=manager,
    )

    assert result == {"status": "verifying"}
    assert adapter._login_session.login_status == "verifying"
    assert adapter._login_session.verify_code == "0123"
    assert adapter._login_session.error is None
    assert adapter._login_session.code_rejected is False


@pytest.mark.asyncio
async def test_provision_verify_rejects_inactive_challenge():
    adapter = WeixinOCAdapter({"id": "weixin-main"}, {}, asyncio.Queue())
    adapter._login_session = _login_session(
        session_key="other-session",
        login_status="verification_required",
    )
    manager = SimpleNamespace(loaded_platforms=lambda: (adapter,))

    with pytest.raises(
        PlatformProvisioningValidationError,
        match="WeChat QR challenge is no longer active",
    ) as exc_info:
        await provision_weixin_oc_registration(
            action="verify",
            payload={"registration_code": "session-1", "verify_code": "0123"},
            platform_config={"id": "weixin-main"},
            platform_manager=manager,
        )
    assert exc_info.value.status_code == 409

    with pytest.raises(PlatformProvisioningValidationError) as exc_info:
        await provision_weixin_oc_registration(
            action="verify",
            payload={"registration_code": "session-1", "verify_code": "0123"},
            platform_config={"id": "weixin-main"},
        )
    assert exc_info.value.status_code == 409
