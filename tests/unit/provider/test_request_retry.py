import logging
from types import SimpleNamespace

import httpx
import openai
import pytest

import astrbot.core.provider.sources.request_retry as request_retry
from astrbot.core.exceptions import KnowledgeBaseUploadError
from astrbot.core.knowledge_base._kb_helper_cleaning import (
    RateLimiter,
    repair_and_translate_chunk_with_retry,
)
from astrbot.core.platform.current_event import current_message_event
from astrbot.core.provider.sources.openai_chat_completions_source import (
    ProviderOpenAIChatCompletions,
)
from astrbot.core.provider.sources.request_retry import retry_provider_request


def _make_503_error() -> openai.InternalServerError:
    request = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    response = httpx.Response(503, request=request)
    return openai.InternalServerError(
        "No available accounts",
        response=response,
        body={"error": {"message": "No available accounts", "type": "api_error"}},
    )


def _make_provider() -> ProviderOpenAIChatCompletions:
    provider = ProviderOpenAIChatCompletions(
        provider_config={
            "id": "test-openai",
            "type": "openai_chat_completions",
            "model": "gpt-4o-mini",
            "key": ["test-key"],
        },
        provider_settings={},
    )
    return provider


class _FakeConfigManager:
    def __init__(self, request_max_retries: int) -> None:
        self.default_conf = {
            "agent_runner": {
                "config": {"model": {"request_max_retries": request_max_retries}}
            }
        }
        self.session_conf = {
            "agent_runner": {
                "config": {"model": {"request_max_retries": request_max_retries}}
            }
        }

    def get_conf(self, umo: str | None):
        _ = umo
        return self.session_conf


def _patch_request_client(monkeypatch, provider, create) -> None:
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    monkeypatch.setattr(provider, "_request_client", lambda: client)


@pytest.mark.asyncio
async def test_retry_provider_request_uses_configured_max_retries(monkeypatch):
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 0)

    calls = 0

    async def request():
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("temporary connection failure")

    with pytest.raises(httpx.ConnectError):
        await retry_provider_request(
            "Test",
            request,
            max_attempts=2,
        )

    assert calls == 2


@pytest.mark.asyncio
async def test_retry_provider_request_does_not_retry_invalid_request_body(monkeypatch):
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 0)
    calls = 0

    class InvalidRequestError(Exception):
        status_code = 500
        body = {"error": {"code": "invalid_request"}}

    async def request():
        nonlocal calls
        calls += 1
        raise InvalidRequestError("proxy request validation failed")

    with pytest.raises(InvalidRequestError):
        await retry_provider_request("Test", request, max_attempts=5)

    assert calls == 1


@pytest.mark.asyncio
async def test_provider_test_does_not_retry_on_retryable_error(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="astrbot")
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 0)

    provider = _make_provider()
    calls = 0

    async def failing_create(**_kwargs):
        nonlocal calls
        calls += 1
        raise _make_503_error()

    _patch_request_client(monkeypatch, provider, failing_create)
    provider.astrbot_config_mgr = _FakeConfigManager(5)
    try:
        with pytest.raises(openai.InternalServerError):
            await provider.test()
    finally:
        await provider.terminate()

    assert calls == 1
    assert "retrying" not in caplog.text


@pytest.mark.asyncio
async def test_kb_chunk_repair_does_not_stack_transport_retries(monkeypatch):
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 0)

    provider = _make_provider()
    calls = 0

    async def failing_create(**_kwargs):
        nonlocal calls
        calls += 1
        raise _make_503_error()

    _patch_request_client(monkeypatch, provider, failing_create)
    try:
        with pytest.raises(KnowledgeBaseUploadError):
            await repair_and_translate_chunk_with_retry(
                "raw chunk",
                provider,
                RateLimiter(0),
                max_retries=2,
            )
    finally:
        await provider.terminate()

    assert calls == 3


@pytest.mark.asyncio
async def test_chat_request_uses_active_config_retry_limit(monkeypatch):
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 0)

    provider = _make_provider()
    provider.astrbot_config_mgr = _FakeConfigManager(2)
    calls = 0

    async def failing_create(**_kwargs):
        nonlocal calls
        calls += 1
        raise _make_503_error()

    _patch_request_client(monkeypatch, provider, failing_create)
    token = current_message_event.set(
        SimpleNamespace(unified_msg_origin="test:FriendMessage:1")
    )
    try:
        with pytest.raises(openai.InternalServerError):
            await provider.text_chat(prompt="hi")
        assert calls == 2

        with pytest.raises(openai.InternalServerError):
            await provider.text_chat(prompt="hi", request_max_retries=1)
        assert calls == 3
    finally:
        current_message_event.reset(token)
        await provider.terminate()


@pytest.mark.asyncio
async def test_retry_provider_request_never_retries_content_filtered_error(monkeypatch):
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 0)
    from astrbot.core.exceptions import LLMContentFilteredError

    calls = 0

    async def request():
        nonlocal calls
        calls += 1
        raise LLMContentFilteredError("provider moderation detail")

    with pytest.raises(LLMContentFilteredError):
        await retry_provider_request("Test", request, max_attempts=5)

    assert calls == 1


@pytest.mark.asyncio
async def test_retry_provider_request_retries_transient_error(monkeypatch):
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 0)
    from astrbot.core.exceptions import LLMTransientError

    calls = 0

    async def request():
        nonlocal calls
        calls += 1
        raise LLMTransientError("temporary upstream failure")

    with pytest.raises(LLMTransientError):
        await retry_provider_request("Test", request, max_attempts=3)

    assert calls == 3
