import pytest
from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

from astrbot.core.provider.sources.openrouter_source import ProviderOpenRouter


def _make_provider() -> ProviderOpenRouter:
    provider = ProviderOpenRouter.__new__(ProviderOpenRouter)
    provider.reasoning_key = "reasoning"
    return provider


def _make_configured_provider(**overrides: object) -> ProviderOpenRouter:
    config = {
        "id": "or-test",
        "type": "openrouter_chat_completion",
        "model": "anthropic/claude-sonnet-4",
        "key": ["sk-or"],
        "api_base": "https://openrouter.ai/api/v1",
    }
    config.update(overrides)
    return ProviderOpenRouter(provider_config=config, provider_settings={})


def _completion(message: dict) -> ChatCompletion:
    return ChatCompletion.model_validate(
        {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 0,
            "model": "openrouter/test",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "", **message},
                    "finish_reason": "stop",
                }
            ],
        }
    )


def test_openrouter_extracts_reasoning_details_summary_and_text():
    provider = _make_provider()
    completion = _completion(
        {
            "reasoning_details": [
                {"type": "reasoning.summary", "summary": "short summary"},
                {"type": "reasoning.text", "text": "detailed reasoning"},
            ]
        }
    )

    assert (
        provider._extract_reasoning_content(completion)
        == "short summary\n\ndetailed reasoning"
    )


def test_openrouter_existing_reasoning_takes_precedence_over_details():
    provider = _make_provider()
    completion = _completion(
        {
            "reasoning": "already extracted",
            "reasoning_details": [
                {"type": "reasoning.text", "text": "detailed reasoning"},
            ],
        }
    )

    assert provider._extract_reasoning_content(completion) == "already extracted"


def test_openrouter_reasoning_details_preserve_existing_whitespace():
    provider = _make_provider()
    completion = _completion(
        {
            "reasoning_details": [
                {"type": "reasoning.summary", "summary": "short summary "},
                {"type": "reasoning.text", "text": " detailed reasoning"},
            ]
        }
    )

    assert (
        provider._extract_reasoning_content(completion)
        == "short summary  detailed reasoning"
    )


def test_openrouter_reasoning_details_ignore_unknown_or_invalid_entries():
    provider = _make_provider()
    completion = _completion(
        {
            "reasoning_details": [
                "not a dict",
                {"type": "reasoning.encrypted", "data": "secret"},
                {"type": "reasoning.text", "text": ""},
                {"type": "reasoning.text", "text": "kept"},
            ]
        }
    )

    assert provider._extract_reasoning_content(completion) == "kept"


def test_openrouter_ignores_reasoning_details_on_stream_chunks():
    provider = _make_provider()
    chunk = ChatCompletionChunk.model_validate(
        {
            "id": "chatcmpl-stream",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "openrouter/test",
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": "ok"},
                    "finish_reason": None,
                }
            ],
        }
    )

    assert provider._extract_reasoning_content(chunk) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_model", "call_model", "custom_extra_body", "expected_cache"),
    [
        ("anthropic/claude-sonnet-4", None, None, {"type": "ephemeral"}),
        ("openai/gpt-4o", "anthropic/claude-sonnet-4", None, {"type": "ephemeral"}),
        ("openai/gpt-4o", None, None, None),
        (
            "anthropic/claude-sonnet-4",
            None,
            {"cache_control": {"type": "ephemeral", "ttl": "1h"}},
            {"type": "ephemeral", "ttl": "1h"},
        ),
        ("anthropic/claude-sonnet-4", None, {"cache_control": None}, None),
        (
            "anthropic/claude-sonnet-4",
            None,
            {"model": "openai/gpt-4o"},
            {"type": "ephemeral"},
        ),
        ("openai/gpt-4o", None, {"model": "anthropic/claude-sonnet-4"}, None),
    ],
)
async def test_openrouter_anthropic_cache_control_overrides(
    base_model,
    call_model,
    custom_extra_body,
    expected_cache,
):
    overrides = {"model": base_model}
    if custom_extra_body is not None:
        overrides["custom_extra_body"] = custom_extra_body
    provider = _make_configured_provider(**overrides)
    try:
        payloads = {
            "model": call_model or base_model,
            "messages": [{"role": "user", "content": "hi"}],
        }
        extra_body = provider._normalize_request_payload(payloads)
    finally:
        await provider.terminate()

    if expected_cache is None:
        assert "cache_control" not in extra_body
    else:
        assert extra_body["cache_control"] == expected_cache
