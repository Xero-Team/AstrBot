import asyncio
import base64
import hashlib
import json
import random
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, urlparse

import aiohttp

# PyCryptodome is required by the upstream AES protocol implementation here.
from Crypto.Cipher import AES  # noqa: S413  # nosec B413

from astrbot import logger

# Tencent's stable openclaw-weixin protocol version, encoded as 0x00MMNNPP.
ILINK_VERSION = (2, 4, 10)
ILINK_APP_HEADERS = {
    "iLink-App-Id": "bot",
    "iLink-App-ClientVersion": str(int.from_bytes(bytes(ILINK_VERSION), "big")),
}
ILINK_BASE_INFO = {
    "channel_version": ".".join(map(str, ILINK_VERSION)),
    "bot_agent": "AstrBot",
}
ILINK_APP_ID = ILINK_APP_HEADERS["iLink-App-Id"]
ILINK_FIXED_BASE_URL = "https://ilinkai.weixin.qq.com"
CDN_UPLOAD_MAX_RETRIES = 3
CDN_UPLOAD_RETRY_DELAY_S = 0.2
_WEIXIN_HOST = "weixin.qq.com"
_WEIXIN_HOST_SUFFIX = ".weixin.qq.com"


def is_allowed_weixin_https_url(url: str) -> bool:
    """Return whether ``url`` is https on a Weixin host without userinfo."""
    parsed = urlparse(str(url).strip())
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return False
    if parsed.port not in (None, 443):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return host == _WEIXIN_HOST or host.endswith(_WEIXIN_HOST_SUFFIX)


def resolve_weixin_https_base_url(host_or_url: str) -> str | None:
    """Normalize a Tencent redirect host or origin to an https Weixin base URL.

    Args:
        host_or_url: Hostname or absolute URL from the iLink protocol.

    Returns:
        Origin such as ``https://ilink-b.weixin.qq.com``, or ``None`` when the
        value is empty, uses a non-https scheme, or is not a Weixin host.
    """
    raw = str(host_or_url or "").strip()
    if not raw:
        return None
    lowered = raw.lower()
    if lowered.startswith("http://"):
        return None
    if not lowered.startswith("https://"):
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    host = parsed.netloc
    if not host:
        return None
    candidate = f"https://{host}"
    if not is_allowed_weixin_https_url(candidate):
        return None
    return candidate.rstrip("/")


class WeixinOCUnavailable(RuntimeError):
    """The iLink service temporarily cannot process a login request."""


class WeixinOCClient:
    def __init__(
        self,
        *,
        adapter_id: str,
        base_url: str,
        cdn_base_url: str,
        api_timeout_ms: int,
        token: str | None = None,
    ) -> None:
        self.adapter_id = adapter_id
        self.base_url = base_url
        self.cdn_base_url = cdn_base_url
        self.api_timeout_ms = api_timeout_ms
        self.token = token
        self._http_session: aiohttp.ClientSession | None = None

    async def ensure_http_session(self) -> None:
        if self._http_session is None or self._http_session.closed:
            timeout = aiohttp.ClientTimeout(total=self.api_timeout_ms / 1000)
            self._http_session = aiohttp.ClientSession(timeout=timeout)

    async def close(self) -> None:
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    def _build_app_headers(self) -> dict[str, str]:
        return ILINK_APP_HEADERS.copy()

    def _build_base_headers(
        self,
        token_required: bool = False,
        *,
        include_auth_headers: bool = True,
    ) -> dict[str, str]:
        headers = self._build_app_headers()
        if not include_auth_headers:
            return headers
        headers.update(
            {
                "Content-Type": "application/json",
                "AuthorizationType": "ilink_bot_token",
                "X-WECHAT-UIN": base64.b64encode(
                    str(random.getrandbits(32)).encode("utf-8")
                ).decode("utf-8"),
            }
        )
        if token_required and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _resolve_url(self, endpoint: str, *, base_url: str | None = None) -> str:
        resolved_base = (base_url or self.base_url).rstrip("/")
        return f"{resolved_base}/{endpoint.lstrip('/')}"

    def _build_cdn_upload_url(self, upload_param: str, file_key: str) -> str:
        return (
            f"{self.cdn_base_url}/upload?"
            f"encrypted_query_param={quote(upload_param)}&filekey={quote(file_key)}"
        )

    def _build_cdn_download_url(self, encrypted_query_param: str) -> str:
        return (
            f"{self.cdn_base_url}/download?"
            f"encrypted_query_param={quote(encrypted_query_param)}"
        )

    @staticmethod
    def aes_padded_size(size: int) -> int:
        return size + (16 - (size % 16) or 16)

    @staticmethod
    def pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
        pad_len = block_size - (len(data) % block_size)
        if pad_len == 0:
            pad_len = block_size
        return data + bytes([pad_len]) * pad_len

    @staticmethod
    def pkcs7_unpad(data: bytes, block_size: int = 16) -> bytes:
        if not data:
            return data
        pad_len = data[-1]
        if pad_len <= 0 or pad_len > block_size:
            return data
        if data[-pad_len:] != bytes([pad_len]) * pad_len:
            return data
        return data[:-pad_len]

    @staticmethod
    def parse_media_aes_key(aes_key_value: str) -> bytes:
        normalized = aes_key_value.strip()
        if not normalized:
            raise ValueError("empty media aes key")
        padded = normalized + "=" * (-len(normalized) % 4)
        decoded = base64.b64decode(padded)
        if len(decoded) == 16:
            return decoded
        decoded_text = decoded.decode("ascii", errors="ignore")
        if len(decoded) == 32 and all(
            c in "0123456789abcdefABCDEF" for c in decoded_text
        ):
            return bytes.fromhex(decoded_text)
        raise ValueError("unsupported media aes key format")

    async def upload_to_cdn(
        self,
        upload_full_url: str,
        upload_param: str,
        file_key: str,
        aes_key_hex: str,
        media_path: Path,
    ) -> str:
        if upload_full_url and is_allowed_weixin_https_url(upload_full_url):
            cdn_url = upload_full_url
        elif upload_param:
            cdn_url = self._build_cdn_upload_url(upload_param, file_key)
        else:
            raise ValueError(
                "CDN upload URL missing (need upload_full_url or upload_param)"
            )

        raw_data = media_path.read_bytes()
        logger.debug(
            "weixin_oc(%s): prepare CDN upload file=%s size=%s md5=%s filekey=%s",
            self.adapter_id,
            media_path.name,
            len(raw_data),
            hashlib.md5(raw_data, usedforsecurity=False).hexdigest(),
            file_key,
        )
        cipher = AES.new(bytes.fromhex(aes_key_hex), AES.MODE_ECB)
        encrypted = cipher.encrypt(self.pkcs7_pad(raw_data))
        logger.debug(
            "weixin_oc(%s): encrypt done aes_key_len=%s plain_size=%s cipher_size=%s",
            self.adapter_id,
            len(bytes.fromhex(aes_key_hex)),
            len(raw_data),
            len(encrypted),
        )

        await self.ensure_http_session()
        assert self._http_session is not None
        timeout = aiohttp.ClientTimeout(total=self.api_timeout_ms / 1000)

        last_error: Exception | None = None
        for attempt in range(1, CDN_UPLOAD_MAX_RETRIES + 1):
            retryable = False
            try:
                async with self._http_session.post(
                    cdn_url,
                    data=encrypted,
                    headers={"Content-Type": "application/octet-stream"},
                    timeout=timeout,
                    allow_redirects=False,
                ) as resp:
                    detail = await resp.text()
                    logger.debug(
                        "weixin_oc(%s): CDN upload response status=%s url=%s x-error-message=%s x-encrypted-param=%s body=%s attempt=%s",
                        self.adapter_id,
                        resp.status,
                        cdn_url,
                        resp.headers.get("x-error-message"),
                        resp.headers.get("x-encrypted-param"),
                        detail[:512],
                        attempt,
                    )
                    if 400 <= resp.status < 500:
                        raise RuntimeError(
                            f"upload media to cdn failed: {resp.status} {detail}"
                        )
                    if resp.status != 200:
                        retryable = True
                        raise RuntimeError(
                            f"upload media to cdn failed: {resp.status} {detail}"
                        )
                    download_param = resp.headers.get("x-encrypted-param")
                    if not download_param:
                        retryable = True
                        raise RuntimeError(
                            "upload media to cdn failed: missing x-encrypted-param"
                        )
                    return download_param
            except aiohttp.ClientError as exc:
                retryable = True
                last_error = exc
            except RuntimeError as exc:
                if not retryable:
                    raise
                last_error = exc
            if attempt >= CDN_UPLOAD_MAX_RETRIES:
                if last_error is not None:
                    raise last_error
                raise RuntimeError("upload media to cdn failed")
            logger.warning(
                "weixin_oc(%s): CDN upload attempt %s failed, retrying: %s",
                self.adapter_id,
                attempt,
                last_error,
            )
            await asyncio.sleep(CDN_UPLOAD_RETRY_DELAY_S * attempt)
        if last_error is not None:
            raise last_error
        raise RuntimeError("upload media to cdn failed")

    async def download_cdn_bytes(
        self,
        encrypted_query_param: str,
        full_url: str | None = None,
    ) -> bytes:
        candidate = str(full_url or "").strip()
        download_url = (
            candidate if candidate and is_allowed_weixin_https_url(candidate) else ""
        )
        if not download_url and encrypted_query_param:
            download_url = self._build_cdn_download_url(encrypted_query_param)
        if not download_url:
            raise ValueError(
                "CDN download URL missing (need full_url or encrypt_query_param)"
            )
        await self.ensure_http_session()
        assert self._http_session is not None
        timeout = aiohttp.ClientTimeout(total=self.api_timeout_ms / 1000)
        async with self._http_session.get(
            download_url,
            timeout=timeout,
            allow_redirects=False,
        ) as resp:
            if resp.status >= 400:
                detail = await resp.text()
                raise RuntimeError(
                    f"download media from cdn failed: {resp.status} {detail}"
                )
            return await resp.read()

    async def download_and_decrypt_media(
        self,
        encrypted_query_param: str,
        aes_key_value: str,
        full_url: str | None = None,
    ) -> bytes:
        encrypted = await self.download_cdn_bytes(
            encrypted_query_param,
            full_url=full_url,
        )
        key = self.parse_media_aes_key(aes_key_value)
        cipher = AES.new(key, AES.MODE_ECB)
        return self.pkcs7_unpad(cipher.decrypt(encrypted))

    async def request_json(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        token_required: bool = False,
        timeout_ms: int | None = None,
        headers: dict[str, str] | None = None,
        base_url: str | None = None,
        include_auth_headers: bool | None = None,
        attach_base_info: bool = False,
    ) -> dict[str, Any]:
        await self.ensure_http_session()
        assert self._http_session is not None
        req_timeout = timeout_ms if timeout_ms is not None else self.api_timeout_ms
        timeout = aiohttp.ClientTimeout(total=req_timeout / 1000)
        use_auth_headers = (
            include_auth_headers
            if include_auth_headers is not None
            else method.upper() != "GET"
        )
        merged_headers = self._build_base_headers(
            token_required=token_required,
            include_auth_headers=use_auth_headers,
        )
        if headers:
            merged_headers.update(headers)
        request_payload = payload
        if attach_base_info:
            request_payload = dict(payload or {})
            request_payload["base_info"] = ILINK_BASE_INFO.copy()

        is_login = endpoint in {
            "ilink/bot/get_qrcode_status",
            "ilink/bot/get_bot_qrcode",
        }
        async with self._http_session.request(
            method,
            self._resolve_url(endpoint, base_url=base_url),
            params=params,
            json=request_payload,
            headers=merged_headers,
            timeout=timeout,
            allow_redirects=False,
        ) as resp:
            text = await resp.text()
            if is_login and resp.status >= 300:
                # Only follow the protocol's validated redirect_host. Never echo login data.
                message = f"{method} {endpoint} failed: HTTP {resp.status}"
                if resp.status in {408, 429} or resp.status >= 500:
                    raise WeixinOCUnavailable(message)
                raise RuntimeError(message)
            if resp.status >= 400:
                raise RuntimeError(f"{method} {endpoint} failed: {resp.status} {text}")
            if not text:
                return {}
            return cast(dict[str, Any], json.loads(text))

    async def get_bot_qrcode(
        self,
        bot_type: str,
        local_token_list: list[str] | None = None,
        *,
        timeout_ms: int = 15_000,
        base_url: str | None = None,
    ) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            "ilink/bot/get_bot_qrcode",
            params={"bot_type": bot_type},
            payload={"local_token_list": list(local_token_list or [])},
            token_required=False,
            timeout_ms=timeout_ms,
            base_url=base_url or ILINK_FIXED_BASE_URL,
            include_auth_headers=True,
        )

    async def get_qrcode_status(
        self,
        qrcode: str,
        *,
        verify_code: str | None = None,
        timeout_ms: int,
        base_url: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"qrcode": qrcode}
        if verify_code:
            params["verify_code"] = verify_code
        return await self.request_json(
            "GET",
            "ilink/bot/get_qrcode_status",
            params=params,
            token_required=False,
            timeout_ms=timeout_ms,
            base_url=base_url or ILINK_FIXED_BASE_URL,
            include_auth_headers=False,
        )

    async def notify_start(self) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            "ilink/bot/msg/notifystart",
            payload={},
            token_required=True,
            attach_base_info=True,
        )

    async def notify_stop(self) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            "ilink/bot/msg/notifystop",
            payload={},
            token_required=True,
            attach_base_info=True,
        )

    async def get_typing_config(
        self,
        user_id: str,
        context_token: str,
    ) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            "ilink/bot/getconfig",
            payload={
                "ilink_user_id": user_id,
                "context_token": context_token,
            },
            token_required=True,
            timeout_ms=self.api_timeout_ms,
            attach_base_info=True,
        )

    async def send_typing_state(
        self,
        user_id: str,
        typing_ticket: str,
        *,
        cancel: bool,
    ) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            "ilink/bot/sendtyping",
            payload={
                "ilink_user_id": user_id,
                "typing_ticket": typing_ticket,
                "status": 2 if cancel else 1,
            },
            token_required=True,
            timeout_ms=self.api_timeout_ms,
            attach_base_info=True,
        )
