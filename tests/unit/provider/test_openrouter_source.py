from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

from astrbot.core.provider.sources.openrouter_source import ProviderOpenRouter


def _make_provider() -> ProviderOpenRouter:
    provider = ProviderOpenRouter.__new__(ProviderOpenRouter)
    provider.reasoning_key = "reasoning"
    return provider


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
