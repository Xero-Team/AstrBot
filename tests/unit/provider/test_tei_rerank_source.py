"""Offline contracts for the HuggingFace TEI rerank adapter."""

import logging

import aiohttp
import pytest

from astrbot.core.provider.sources import tei_rerank_source
from astrbot.core.provider.sources.tei_rerank_source import TEIRerankProvider

_SENSITIVE_ERROR = (
    "api_key=sk-secret-key https://internal.example/rerank remote body secret-body"
)


class _FakeResponse:
    def __init__(self, status: int = 200, payload: object = None) -> None:
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:  # noqa: ANN001
        return None

    async def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, post_response: _FakeResponse, health_response: _FakeResponse):
        self.post_response = post_response
        self.health_response = health_response
        self.post_calls: list[tuple[str, dict]] = []
        self.get_calls: list[tuple[str, dict]] = []
        self.closed = False

    def post(self, url: str, **kwargs):
        self.post_calls.append((url, kwargs))
        if isinstance(self.post_response, Exception):
            raise self.post_response
        return self.post_response

    def get(self, url: str, **kwargs):
        self.get_calls.append((url, kwargs))
        if isinstance(self.health_response, Exception):
            raise self.health_response
        return self.health_response

    async def close(self) -> None:
        self.closed = True


def _make_provider(
    monkeypatch,
    *,
    config: dict | None = None,
    post_response: _FakeResponse | None = None,
    health_response: _FakeResponse | None = None,
) -> tuple[TEIRerankProvider, _FakeClient]:
    client = _FakeClient(
        post_response or _FakeResponse(payload=[]),
        health_response or _FakeResponse(payload={"status": "ok"}),
    )
    monkeypatch.setattr(
        tei_rerank_source,
        "create_aiohttp_session",
        lambda **_kwargs: client,
    )
    provider = TEIRerankProvider(dict(config or {}), {})
    return provider, client


@pytest.mark.asyncio
async def test_rerank_payload_and_top_n(monkeypatch) -> None:
    provider, client = _make_provider(
        monkeypatch,
        config={
            "rerank_api_base": "http://127.0.0.1:8080/",
            "tei_rerank_truncate": True,
            "tei_rerank_truncation_direction": "Left",
            "tei_rerank_raw_scores": True,
            "tei_rerank_return_text": True,
        },
        post_response=_FakeResponse(
            payload=[
                {"index": 1, "score": 0.9},
                {"index": 0, "score": 0.8},
            ]
        ),
    )

    results = await provider.rerank("query", ["a", "b"], top_n=1)

    assert [(item.index, item.relevance_score) for item in results] == [(1, 0.9)]
    url, kwargs = client.post_calls[0]
    assert url == "http://127.0.0.1:8080/rerank"
    assert kwargs["json"] == {
        "query": "query",
        "texts": ["a", "b"],
        "truncate": True,
        "truncation_direction": "left",
        "raw_scores": True,
        "return_text": True,
    }
    assert kwargs["allow_redirects"] is False


@pytest.mark.asyncio
async def test_empty_documents_or_query_skips_network(monkeypatch) -> None:
    provider, client = _make_provider(monkeypatch)
    assert await provider.rerank("query", []) == []
    assert await provider.rerank("   ", ["doc"]) == []
    assert client.post_calls == []


@pytest.mark.asyncio
async def test_http_failure_is_sanitized(monkeypatch, caplog) -> None:
    provider, _client = _make_provider(
        monkeypatch, post_response=_FakeResponse(status=500)
    )
    with caplog.at_level(logging.DEBUG, logger="astrbot"):
        with pytest.raises(RuntimeError, match="TEI rerank request failed") as caught:
            await provider.rerank("query", ["doc"])
    assert getattr(caught.value, "status_code", None) == 500
    assert "127.0.0.1:8080" not in str(caught.value)
    assert "127.0.0.1:8080" not in caplog.text


@pytest.mark.asyncio
async def test_network_error_is_sanitized(monkeypatch, caplog) -> None:
    provider, _client = _make_provider(
        monkeypatch,
        post_response=aiohttp.ClientConnectionError(_SENSITIVE_ERROR),
    )
    with caplog.at_level(logging.DEBUG, logger="astrbot"):
        with pytest.raises(RuntimeError, match="TEI rerank request failed"):
            await provider.rerank("query", ["doc"])
    assert "sk-secret-key" not in caplog.text
    assert "internal.example" not in caplog.text
    assert "secret-body" not in caplog.text


@pytest.mark.asyncio
async def test_health_check_then_reranks(monkeypatch) -> None:
    provider, client = _make_provider(
        monkeypatch,
        post_response=_FakeResponse(payload=[{"index": 0, "score": 1.0}]),
        health_response=_FakeResponse(status=200, payload={"ok": True}),
    )
    await provider.test()
    assert client.get_calls[0][0] == "http://127.0.0.1:8080/health"
    assert client.post_calls[0][0] == "http://127.0.0.1:8080/rerank"


@pytest.mark.asyncio
async def test_health_check_failure_is_sanitized(monkeypatch, caplog) -> None:
    provider, _client = _make_provider(
        monkeypatch, health_response=_FakeResponse(status=503)
    )
    with caplog.at_level(logging.DEBUG, logger="astrbot"):
        with pytest.raises(RuntimeError, match="health check failed"):
            await provider.test()
    assert "127.0.0.1:8080" not in caplog.text


@pytest.mark.asyncio
async def test_terminate_closes_client(monkeypatch) -> None:
    provider, client = _make_provider(monkeypatch)
    assert client.closed is False
    await provider.terminate()
    assert client.closed is True
    assert provider.client is None
