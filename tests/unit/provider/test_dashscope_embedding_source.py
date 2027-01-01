"""Offline contracts for the DashScope embedding adapter."""

import logging

import pytest

import astrbot.core.provider.sources.dashscope_embedding_source as dashscope_module
from astrbot.core.provider.sources.dashscope_embedding_source import (
    DashScopeEmbeddingProvider,
)

_SENSITIVE_ERROR = (
    "api_key=sk-sensitive-key https://internal.example/v1 remote body secret-message"
)


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        output: object = None,
        code: str = "",
        message: str = "",
    ) -> None:
        self.status_code = status_code
        self.output = output
        self.code = code
        self.message = message


def _make_provider(config: dict | None = None) -> DashScopeEmbeddingProvider:
    config = dict(config or {})
    config.setdefault("embedding_api_key", "sk-test")
    return DashScopeEmbeddingProvider(config, {})


def _patch_sdk(monkeypatch, *, text=None, multimodal=None):
    if text is not None:
        monkeypatch.setattr(dashscope_module.TextEmbedding, "call", text)
    if multimodal is not None:
        monkeypatch.setattr(dashscope_module.MultiModalEmbedding, "call", multimodal)


def test_requires_api_key() -> None:
    with pytest.raises(ValueError, match="API Key"):
        DashScopeEmbeddingProvider({"embedding_api_key": ""}, {})


def test_env_var_fallback(monkeypatch) -> None:
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-from-env")
    provider = DashScopeEmbeddingProvider({"embedding_api_key": ""}, {})
    assert provider.api_key == "sk-from-env"


def test_defaults_and_custom_headers() -> None:
    provider = _make_provider(
        {
            "embedding_api_base": "https://dashscope-intl.aliyuncs.com/api/v1/",
            "embedding_model": "qwen3-vl-embedding",
            "custom_headers": {"X-Test": "yes"},
        }
    )
    assert provider.base_url == "https://dashscope-intl.aliyuncs.com/api/v1/"
    assert provider.model == "qwen3-vl-embedding"
    assert provider.request_headers["X-Test"] == "yes"
    assert provider.get_dim() == 0


@pytest.mark.asyncio
async def test_text_model_routes_to_text_embedding(monkeypatch) -> None:
    provider = _make_provider(
        {
            "embedding_api_base": "https://custom.example.com/api/v1",
            "embedding_dimensions": 1024,
        }
    )
    captured: dict = {}

    def fake_call(**kwargs):
        captured.update(kwargs)
        return _FakeResponse(
            output={
                "embeddings": [
                    {"embedding": [0.4, 0.5], "text_index": 1},
                    {"embedding": [0.1, 0.2], "text_index": 0},
                ]
            }
        )

    _patch_sdk(
        monkeypatch,
        text=fake_call,
        multimodal=lambda **_kw: pytest.fail("unexpected multimodal call"),
    )

    assert await provider.get_embeddings(["a", "b"]) == [[0.1, 0.2], [0.4, 0.5]]
    assert captured["model"] == "text-embedding-v4"
    assert captured["input"] == ["a", "b"]
    assert captured["api_key"] == "sk-test"
    assert captured["dimension"] == 1024
    assert captured["base_address"] == "https://custom.example.com/api/v1"
    session = captured["session"]
    assert getattr(session, "trust_env", True) is False
    session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    ["qwen3-vl-embedding", "multimodal-embedding-v1", "tongyi-embedding-vision-plus"],
)
async def test_multimodal_models_route_to_multimodal_embedding(
    monkeypatch, model: str
) -> None:
    provider = _make_provider({"embedding_model": model})
    captured: dict = {}

    def fake_call(**kwargs):
        captured.update(kwargs)
        return _FakeResponse(
            output={
                "embeddings": [
                    {"embedding": [0.7, 0.8], "index": 1},
                    {"embedding": [0.1, 0.2], "index": 0},
                ]
            }
        )

    _patch_sdk(
        monkeypatch,
        multimodal=fake_call,
        text=lambda **_kw: pytest.fail("unexpected text call"),
    )

    assert await provider.get_embeddings(["hello", "world"]) == [
        [0.1, 0.2],
        [0.7, 0.8],
    ]
    assert captured["input"] == [{"text": "hello"}, {"text": "world"}]
    assert "dimension" not in captured
    captured["session"].close()


@pytest.mark.asyncio
async def test_empty_input_skips_sdk(monkeypatch) -> None:
    provider = _make_provider()
    _patch_sdk(
        monkeypatch,
        text=lambda **_kw: pytest.fail("unexpected SDK call"),
        multimodal=lambda **_kw: pytest.fail("unexpected SDK call"),
    )
    assert await provider.get_embeddings([]) == []


@pytest.mark.asyncio
async def test_invalid_dimensions_are_omitted(monkeypatch, caplog) -> None:
    provider = _make_provider({"embedding_dimensions": "abc"})
    captured: dict = {}

    def fake_call(**kwargs):
        captured.update(kwargs)
        return _FakeResponse(
            output={"embeddings": [{"embedding": [0.1], "text_index": 0}]}
        )

    _patch_sdk(monkeypatch, text=fake_call)
    with caplog.at_level(logging.WARNING, logger="astrbot"):
        await provider.get_embeddings(["hi"])
    assert "dimension" not in captured
    captured["session"].close()


@pytest.mark.asyncio
async def test_response_errors_do_not_expose_remote_details(
    monkeypatch, caplog
) -> None:
    provider = _make_provider()

    def fake_call(**_kwargs):
        return _FakeResponse(
            status_code=400,
            code=_SENSITIVE_ERROR,
            message=_SENSITIVE_ERROR,
        )

    _patch_sdk(monkeypatch, text=fake_call)
    with caplog.at_level(logging.DEBUG, logger="astrbot"):
        with pytest.raises(RuntimeError, match=r"HTTP 400") as caught:
            await provider.get_embeddings(["hi"])
    assert "sk-sensitive-key" not in str(caught.value)
    assert "internal.example" not in caplog.text
    assert "secret-message" not in caplog.text


@pytest.mark.asyncio
async def test_sdk_exceptions_are_sanitized(monkeypatch, caplog) -> None:
    provider = _make_provider()

    def fake_call(**_kwargs):
        raise RuntimeError(_SENSITIVE_ERROR)

    _patch_sdk(monkeypatch, text=fake_call)
    with caplog.at_level(logging.DEBUG, logger="astrbot"):
        with pytest.raises(RuntimeError, match="DashScope Embedding request failed"):
            await provider.get_embeddings(["hi"])
    assert "sk-sensitive-key" not in caplog.text
    assert "secret-message" not in caplog.text


@pytest.mark.asyncio
async def test_invalid_embedding_count_is_rejected(monkeypatch) -> None:
    provider = _make_provider()
    _patch_sdk(
        monkeypatch,
        text=lambda **_kw: _FakeResponse(
            output={"embeddings": [{"embedding": [0.1], "text_index": 0}]}
        ),
    )
    with pytest.raises(RuntimeError, match="DashScope Embedding request failed"):
        await provider.get_embeddings(["one", "two"])
