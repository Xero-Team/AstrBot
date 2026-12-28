import pytest

from astrbot.core.utils import io


class _FakeContent:
    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def read(self, _size: int) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        return b""


class _FakeResponse:
    def __init__(self, *, status: int, chunks: list[bytes]):
        self.status = status
        self.headers = {"content-length": str(sum(len(chunk) for chunk in chunks))}
        self.content = _FakeContent(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, response: _FakeResponse | Exception):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, *_args, **_kwargs):
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


def _patch_download_session(monkeypatch, response: _FakeResponse):
    _patch_download_sessions(monkeypatch, [response])


def _patch_download_sessions(monkeypatch, responses: list[_FakeResponse | Exception]):
    monkeypatch.setattr(io.aiohttp, "TCPConnector", lambda **_kwargs: object())
    monkeypatch.setattr(
        io.aiohttp,
        "ClientSession",
        lambda **_kwargs: _FakeSession(responses.pop(0)),
    )


@pytest.mark.asyncio
async def test_download_file_rejects_non_200_response(monkeypatch, tmp_path):
    target_path = tmp_path / "missing.bin"
    _patch_download_session(
        monkeypatch,
        _FakeResponse(status=404, chunks=[b"not found"]),
    )

    with pytest.raises(io.DownloadFileHTTPError, match="HTTP status code: 404"):
        await io.download_file("https://example.test/missing", str(target_path))

    assert not target_path.exists()


@pytest.mark.asyncio
async def test_download_file_raises_ssl_error_without_insecure_fallback(
    monkeypatch,
    tmp_path,
):
    class FakeSSLError(Exception):
        pass

    target_path = tmp_path / "missing.bin"
    _patch_download_sessions(monkeypatch, [FakeSSLError()])
    monkeypatch.setattr(io.aiohttp, "ClientConnectorSSLError", FakeSSLError)
    monkeypatch.setattr(io.aiohttp, "ClientConnectorCertificateError", FakeSSLError)

    with pytest.raises(FakeSSLError):
        await io.download_file("https://example.test/missing", str(target_path))

    assert not target_path.exists()


@pytest.mark.asyncio
async def test_download_file_has_no_insecure_tls_fallback_option(
    monkeypatch,
    tmp_path,
):
    target_path = tmp_path / "missing.bin"
    with pytest.raises(TypeError, match="allow_insecure_ssl_fallback"):
        await io.download_file(
            "https://example.test/missing",
            str(target_path),
            allow_insecure_ssl_fallback=True,
        )

    assert not target_path.exists()


@pytest.mark.asyncio
async def test_download_image_does_not_retry_without_tls_verification(monkeypatch):
    class FakeSSLError(Exception):
        pass

    calls = 0

    class _FailingImageSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, *_args, **_kwargs):
            nonlocal calls
            calls += 1
            raise FakeSSLError()

    monkeypatch.setattr(io.aiohttp, "TCPConnector", lambda **_kwargs: object())
    monkeypatch.setattr(
        io.aiohttp,
        "ClientSession",
        lambda **_kwargs: _FailingImageSession(),
    )

    with pytest.raises(FakeSSLError):
        await io.download_image_by_url("https://example.test/image.png")

    assert calls == 1


class _ImageResponse:
    def __init__(self, *, status: int, content_type: str, body: bytes):
        self.status = status
        self.content_type = content_type
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def read(self) -> bytes:
        return self._body


class _ImageSession:
    def __init__(self, response: _ImageResponse):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, *_args, **_kwargs):
        return self._response

    def post(self, *_args, **_kwargs):
        return self._response


def _patch_image_session(monkeypatch, response: _ImageResponse):
    monkeypatch.setattr(io.aiohttp, "TCPConnector", lambda **_kwargs: object())
    monkeypatch.setattr(
        io.aiohttp,
        "ClientSession",
        lambda **_kwargs: _ImageSession(response),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    [
        "text/html",
        "application/json",
        "application/problem+json",
        "application/xml",
        "application/atom+xml",
    ],
)
async def test_download_image_rejects_non_image_response(
    monkeypatch,
    tmp_path,
    content_type,
):
    target_path = tmp_path / "out.jpg"
    _patch_image_session(
        monkeypatch,
        _ImageResponse(status=200, content_type=content_type, body=b"not an image"),
    )

    with pytest.raises(io.DownloadFileHTTPError, match="Invalid image response"):
        await io.download_image_by_url(
            "https://t2i.example/generate",
            path=str(target_path),
        )

    assert not target_path.exists()


@pytest.mark.asyncio
async def test_download_image_rejects_empty_body(monkeypatch, tmp_path):
    target_path = tmp_path / "out.jpg"
    _patch_image_session(
        monkeypatch,
        _ImageResponse(status=200, content_type="image/jpeg", body=b""),
    )

    with pytest.raises(io.DownloadFileHTTPError, match="Invalid image response"):
        await io.download_image_by_url(
            "https://t2i.example/generate",
            path=str(target_path),
        )

    assert not target_path.exists()


@pytest.mark.asyncio
async def test_download_image_writes_valid_image_response(monkeypatch, tmp_path):
    target_path = tmp_path / "out.jpg"
    _patch_image_session(
        monkeypatch,
        _ImageResponse(status=200, content_type="image/jpeg", body=b"\xff\xd8\xff"),
    )

    saved = await io.download_image_by_url(
        "https://t2i.example/generate",
        path=str(target_path),
    )

    assert saved == str(target_path)
    assert target_path.read_bytes() == b"\xff\xd8\xff"


@pytest.mark.asyncio
async def test_download_file_writes_successful_response(monkeypatch, tmp_path):
    target_path = tmp_path / "ok.bin"
    _patch_download_session(
        monkeypatch,
        _FakeResponse(status=200, chunks=[b"hello", b" world"]),
    )

    await io.download_file("https://example.test/ok.bin", str(target_path))

    assert target_path.read_bytes() == b"hello world"
