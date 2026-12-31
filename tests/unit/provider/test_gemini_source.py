import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import httpx
import pytest
from google.genai import types as google_types
from google.genai.errors import APIError

import astrbot.core.message.components as Comp
import astrbot.core.provider.sources.gemini_source as gemini_source_module
import astrbot.core.provider.sources.request_retry as request_retry
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.llm_types import LLMResponse, ProviderRequest
from astrbot.core.agent.message import AudioURLPart, ImageURLPart, TextPart
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool_image_cache import ToolImageCache
from astrbot.core.conversation_models import Conversation
from astrbot.core.exceptions import EmptyModelOutputError
from astrbot.core.platform.current_event import current_message_event
from astrbot.core.provider.sources.gemini_source import ProviderGoogleGenAI


class FakeToolSet:
    def google_schema(self):
        return {
            "function_declarations": [
                {"name": "lookup", "description": "Lookup data", "parameters": {}}
            ]
        }


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_removes_leading_model_content():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    contents = await provider._prepare_conversation(
        {
            "messages": [
                {"role": "assistant", "content": "stale assistant turn"},
                {"role": "user", "content": "current user turn"},
            ]
        }
    )

    assert len(contents) == 1
    assert isinstance(contents[0], google_types.UserContent)
    assert contents[0].parts is not None
    assert contents[0].parts[-1].text == "current user turn"


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_keeps_normal_user_first_history():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    contents = await provider._prepare_conversation(
        {
            "messages": [
                {"role": "user", "content": "first user turn"},
                {"role": "assistant", "content": "assistant turn"},
                {"role": "user", "content": "current user turn"},
            ]
        }
    )

    assert [type(content) for content in contents] == [
        google_types.UserContent,
        google_types.ModelContent,
        google_types.UserContent,
    ]
    assert contents[-1].parts is not None
    assert contents[-1].parts[-1].text == "current user turn"


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_preserves_user_model_history():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    contents = await provider._prepare_conversation(
        {
            "messages": [
                {"role": "user", "content": "user turn"},
                {"role": "assistant", "content": "assistant turn"},
            ]
        }
    )

    assert [type(content) for content in contents] == [
        google_types.UserContent,
        google_types.ModelContent,
    ]
    assert contents[-1].parts is not None
    assert contents[-1].parts[-1].text == "assistant turn"


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_resolves_local_history_image(tmp_path):
    image_path = tmp_path / "history.webp"
    image_bytes = (
        b"RIFF\x16\x00\x00\x00WEBPVP8L\x0a\x00\x00\x00"
        b"/\x00\x00\x00\x10\x07\x10\x11\x11\x88\x88\xfe\x07"
    )
    image_path.write_bytes(image_bytes)
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    contents = await provider._prepare_conversation(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "historical image"},
                        {
                            "type": "image_url",
                            "image_url": {"url": str(image_path)},
                        },
                    ],
                }
            ]
        }
    )

    assert contents[0].parts is not None
    image_part = contents[0].parts[1]
    assert image_part.inline_data is not None
    assert image_part.inline_data.mime_type == "image/webp"
    assert image_part.inline_data.data == image_bytes


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_resolves_url_history_audio(monkeypatch):
    audio_url = "https://example.com/history.mp3"

    async def fake_resolve_media_ref(media_ref, *, media_type, strict):
        assert media_ref == audio_url
        assert media_type == "audio"
        assert strict is True
        return SimpleNamespace(base64_data="YXVkaW8=", mime_type="audio/mpeg")

    monkeypatch.setattr(
        gemini_source_module,
        "resolve_media_ref_to_base64_data",
        fake_resolve_media_ref,
    )
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    contents = await provider._prepare_conversation(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[Audio]"},
                        {"type": "audio_url", "audio_url": {"url": audio_url}},
                    ],
                },
                {"role": "assistant", "content": "Received."},
                {"role": "user", "content": "Reply in text."},
            ]
        }
    )

    assert contents[0].parts is not None
    audio_part = contents[0].parts[1]
    assert audio_part.inline_data is not None
    assert audio_part.inline_data.mime_type == "audio/mpeg"
    assert audio_part.inline_data.data == b"audio"
    assert contents[-1].parts is not None
    assert contents[-1].parts[-1].text == "Reply in text."


def test_gemini_empty_output_raises_empty_model_output_error():
    llm_response = LLMResponse(role="assistant")

    with pytest.raises(EmptyModelOutputError):
        ProviderGoogleGenAI._ensure_usable_response(
            llm_response,
            response_id="resp_empty",
            finish_reason="STOP",
        )


def test_gemini_reasoning_only_output_is_allowed():
    llm_response = LLMResponse(
        role="assistant",
        reasoning_content="chain of thought placeholder",
    )

    ProviderGoogleGenAI._ensure_usable_response(
        llm_response,
        response_id="resp_reasoning",
        finish_reason="STOP",
    )


def test_gemini_extract_reasoning_content_ignores_missing_parts():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    assert provider._extract_reasoning_content(SimpleNamespace(content=None)) == ""
    assert (
        provider._extract_reasoning_content(
            SimpleNamespace(content=SimpleNamespace(parts=[]))
        )
        == ""
    )


def test_gemini_extract_usage_defaults_missing_counts_to_zero():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    usage = provider._extract_usage(
        SimpleNamespace(
            prompt_token_count=None,
            cached_content_token_count=None,
            candidates_token_count=None,
        )
    )

    assert usage.input_other == 0
    assert usage.input_cached == 0
    assert usage.output == 0
    assert usage.total == 0


def test_gemini_extract_usage_counts_thoughts_and_tool_input_without_double_counting_cache():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    usage = provider._extract_usage(
        SimpleNamespace(
            prompt_token_count=100,
            cached_content_token_count=30,
            candidates_token_count=50,
            thoughts_token_count=8,
            tool_use_prompt_token_count=2,
        )
    )

    assert usage.input_other == 72
    assert usage.input_cached == 30
    assert usage.input == 102
    assert usage.output == 58


def test_gemini_extract_usage_without_cache_keeps_full_prompt_tokens():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    usage = provider._extract_usage(
        SimpleNamespace(
            prompt_token_count=100,
            cached_content_token_count=0,
            candidates_token_count=20,
        )
    )

    assert usage.input_other == 100
    assert usage.input_cached == 0
    assert usage.input == 100
    assert usage.output == 20


def test_gemini_extract_usage_clamps_when_cached_exceeds_prompt():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    usage = provider._extract_usage(
        SimpleNamespace(
            prompt_token_count=1,
            cached_content_token_count=2,
            candidates_token_count=3,
        )
    )

    assert usage.input_other == 0
    assert usage.input_cached == 2
    assert usage.output == 3


@pytest.mark.asyncio
async def test_gemini_get_models_retries_transient_request_error(monkeypatch):
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(request_retry, "REQUEST_RETRY_WAIT_MAX_S", 0)

    class FakeModels:
        def __init__(self):
            self.calls = 0

        async def list(self):
            self.calls += 1
            if self.calls == 1:
                raise httpx.ConnectError("temporary connection failure")
            return [
                SimpleNamespace(
                    name="models/gemini-a",
                    supported_actions=["generateContent"],
                ),
                SimpleNamespace(
                    name="models/gemini-b",
                    supported_actions=["embedContent"],
                ),
            ]

    models = FakeModels()
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.client = SimpleNamespace(models=models)

    assert await provider.get_models() == ["gemini-a"]
    assert models.calls == 2


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_handles_tool_calls_and_multimodal_content():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    origin = provider.get_replay_origin()
    thought_signature = base64.b64encode(b"sig-bytes").decode("utf-8")

    conversation = await provider._prepare_conversation(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "hello"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64,"
                                + base64.b64encode(b"img").decode("utf-8")
                            },
                        },
                    ],
                },
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "think",
                            "encrypted": thought_signature,
                            "replay_origin": origin,
                        }
                    ],
                    "tool_calls": [
                        {
                            "function": {
                                "name": "lookup",
                                "arguments": '{"x": 1}',
                            },
                            "extra_content": {
                                "google": {
                                    "thought_signature": thought_signature,
                                    "replay_origin": origin,
                                }
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "lookup",
                    "content": "done",
                },
            ]
        }
    )

    assert len(conversation) == 3
    assert isinstance(conversation[0], google_types.UserContent)
    assert conversation[0].parts[0].text == "hello"
    assert conversation[0].parts[1].inline_data.mime_type == "image/png"

    assert isinstance(conversation[1], google_types.ModelContent)
    assert len(conversation[1].parts) == 1
    assert conversation[1].parts[0].function_call.name == "lookup"
    assert conversation[1].parts[0].thought_signature == b"sig-bytes"

    assert isinstance(conversation[2], google_types.UserContent)
    assert conversation[2].parts[0].function_response.name == "lookup"


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_resolves_tool_name_from_call_id():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    conversation = await provider._prepare_conversation(
        {
            "messages": [
                {"role": "user", "content": "check"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "function": {"name": "lookup", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call-1", "content": "done"},
            ]
        }
    )

    assert conversation[2].parts[0].function_response.name == "lookup"


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_replays_server_side_parts():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    origin = provider.get_replay_origin()
    code_part = google_types.Part(
        executable_code=google_types.ExecutableCode(
            code="print(1)",
            language=google_types.Language.PYTHON,
        )
    )
    code_payload = code_part.model_dump(exclude_none=True, mode="json")

    conversation = await provider._prepare_conversation(
        {
            "messages": [
                {"role": "user", "content": "run"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "function": {"name": "lookup", "arguments": "{}"},
                            "extra_content": {
                                "google": {
                                    "replay_origin": origin,
                                    "server_parts": [code_payload],
                                }
                            },
                        }
                    ],
                },
            ]
        }
    )

    parts = conversation[1].parts
    assert [part.executable_code.code for part in parts if part.executable_code] == [
        "print(1)"
    ]
    assert parts[-1].function_call.name == "lookup"


@pytest.mark.asyncio
async def test_prepare_conversation_pairs_reused_ids_and_replays_tool_parts():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    origin = provider.get_replay_origin()
    messages = [{"role": "user", "content": "start"}]
    for name in ("first", "second"):
        messages.extend(
            [
                {
                    "role": "assistant",
                    "content": [],
                    "tool_calls": [
                        {
                            "id": "call_0",
                            "function": {"name": name, "arguments": "{}"},
                            "extra_content": {
                                "google": {
                                    "replay_origin": origin,
                                    "server_parts": [{"text": "server output"}],
                                    "thought_signature": "c2ln",
                                }
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_0", "content": "done"},
            ]
        )

    contents = await provider._prepare_conversation({"messages": messages})
    for i, name in ((1, "first"), (3, "second")):
        server, call = contents[i].parts
        assert server.text == "server output"
        assert call.thought_signature == b"sig"
        assert (call.function_call.name, call.function_call.id) == (name, "call_0")
        response = contents[i + 1].parts[0].function_response
        assert (response.name, response.id) == (name, "call_0")


def test_gemini_process_content_parts_stores_server_side_parts_for_replay():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    llm_response = LLMResponse(role="assistant")
    code_part = google_types.Part(
        executable_code=google_types.ExecutableCode(
            code="print(1)",
            language=google_types.Language.PYTHON,
        )
    )
    code_part.thought_signature = b"code-signature"
    function_part = google_types.Part.from_function_call(name="lookup", args={})
    function_part.thought_signature = b"tool-signature"
    candidate = SimpleNamespace(
        content=SimpleNamespace(parts=[code_part, function_part]),
        finish_reason=google_types.FinishReason.STOP,
    )

    provider._process_content_parts(candidate, llm_response)

    google_extra = llm_response.tools_call_extra_content["lookup"]["google"]
    assert google_extra["server_parts"][0]["executable_code"]["code"] == "print(1)"
    assert llm_response.reasoning_signature == base64.b64encode(
        b"tool-signature"
    ).decode("utf-8")


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_drops_leading_assistant_and_uses_placeholders(
    monkeypatch,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    origin = provider.get_replay_origin()
    logger_warning = MagicMock()
    monkeypatch.setattr(gemini_source_module.logger, "warning", logger_warning)

    conversation = await provider._prepare_conversation(
        {
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "think",
                            "encrypted": "not-base64",
                            "replay_origin": origin,
                        }
                    ],
                },
                {
                    "role": "assistant",
                    "content": [],
                },
                {
                    "role": "user",
                    "content": "",
                },
            ]
        }
    )

    assert len(conversation) == 1
    assert isinstance(conversation[0], google_types.UserContent)
    assert conversation[0].parts is not None
    assert [part.text for part in conversation[0].parts] == [" "]
    assert logger_warning.call_count == 2
    assert (
        "Failed to decode google gemini thinking signature"
        in logger_warning.call_args_list[0].args[0]
    )
    assert (
        "Text content is empty, added a space as placeholder."
        in logger_warning.call_args_list[1].args[0]
    )


@pytest.mark.asyncio
async def test_gemini_assemble_context_uses_placeholder_and_skips_failed_audio(
    monkeypatch,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    async def fake_resolve_media_ref_to_base64_data(
        ref: str, media_type: str, **kwargs
    ):
        if media_type == "audio":
            raise RuntimeError("bad audio")
        return SimpleNamespace(
            to_data_url=lambda: f"data:{media_type}/png;base64,resolved-{ref}"
        )

    monkeypatch.setattr(
        gemini_source_module,
        "resolve_media_ref_to_base64_data",
        fake_resolve_media_ref_to_base64_data,
    )

    assembled = await provider.assemble_context(
        "",
        extra_user_content_parts=[
            TextPart(text="extra text"),
            ImageURLPart(
                image_url=ImageURLPart.ImageURL(url="image-ref"),
            ),
            AudioURLPart(
                audio_url=AudioURLPart.AudioURL(url="audio-ref"),
            ),
        ],
    )

    assert assembled == {
        "role": "user",
        "content": [
            {"type": "text", "text": " "},
            {"type": "text", "text": "extra text"},
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,resolved-image-ref"},
            },
        ],
    }


@pytest.mark.asyncio
async def test_gemini_assemble_context_keeps_placeholder_when_all_media_resolution_returns_none(
    monkeypatch,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    async def fake_resolve_media_ref_to_base64_data(
        ref: str, media_type: str, **kwargs
    ):
        return None

    monkeypatch.setattr(
        gemini_source_module,
        "resolve_media_ref_to_base64_data",
        fake_resolve_media_ref_to_base64_data,
    )

    assembled = await provider.assemble_context(
        "",
        image_urls=["image-ref"],
        audio_urls=["audio-ref"],
    )

    assert assembled == {
        "role": "user",
        "content": [{"type": "text", "text": "[Image]"}],
    }


@pytest.mark.asyncio
async def test_gemini_assemble_context_rejects_unsupported_extra_part_type():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    with pytest.raises(ValueError, match="Unsupported extra content part type"):
        await provider.assemble_context(
            "",
            extra_user_content_parts=[object()],
        )


def test_gemini_process_content_parts_collects_reasoning_tool_calls_and_images():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    llm_response = LLMResponse(role="assistant")
    thought_signature = base64.b64encode(b"tool-signature").decode("utf-8")
    function_part = google_types.Part.from_function_call(
        name="lookup",
        args={"value": 1},
    )
    function_part.thought_signature = b"tool-signature"
    candidate = SimpleNamespace(
        content=SimpleNamespace(
            parts=[
                google_types.Part(text="think", thought=True),
                google_types.Part(text="visible"),
                function_part,
                google_types.Part.from_bytes(data=b"img", mime_type="image/png"),
            ]
        ),
        finish_reason=google_types.FinishReason.STOP,
    )

    chain = provider._process_content_parts(candidate, llm_response)

    assert chain.get_plain_text() == "visible"
    assert llm_response.reasoning_content == "think"
    assert llm_response.role == "tool"
    assert llm_response.tools_call_name == ["lookup"]
    assert llm_response.tools_call_args == [{"value": 1}]
    assert llm_response.tools_call_ids == ["lookup"]
    assert llm_response.tools_call_extra_content == {
        "lookup": {
            "google": {
                "thought_signature": thought_signature,
                "replay_origin": provider.get_replay_origin(),
            }
        }
    }
    assert llm_response.reasoning_signature == thought_signature
    assert llm_response.replay_origin == provider.get_replay_origin()
    assert any(
        getattr(component.type, "value", None) == "Image" for component in chain.chain
    )


def test_gemini_process_content_parts_coalesces_visible_text_across_thought_part():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    llm_response = LLMResponse(role="assistant")
    candidate = SimpleNamespace(
        content=SimpleNamespace(
            parts=[
                google_types.Part(text="Hel"),
                google_types.Part(text="think", thought=True),
                google_types.Part(text="lo"),
            ]
        ),
        finish_reason=google_types.FinishReason.STOP,
    )

    chain = provider._process_content_parts(candidate, llm_response)

    assert chain.get_plain_text() == "Hello"
    assert llm_response.reasoning_content == "think"


@pytest.mark.parametrize(
    ("finish_reason", "error_message"),
    [
        (google_types.FinishReason.SAFETY, "safety checks"),
        (google_types.FinishReason.PROHIBITED_CONTENT, "platform policy"),
    ],
)
def test_gemini_process_content_parts_rejects_safety_and_policy_blocks(
    finish_reason,
    error_message,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    llm_response = LLMResponse(role="assistant")
    candidate = SimpleNamespace(
        content=SimpleNamespace(parts=[google_types.Part(text="blocked")]),
        finish_reason=finish_reason,
    )

    with pytest.raises(Exception, match=error_message):
        provider._process_content_parts(candidate, llm_response)


def test_gemini_process_content_parts_allows_empty_candidate_when_validation_disabled():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    llm_response = LLMResponse(role="assistant")
    candidate = SimpleNamespace(
        content=None, finish_reason=google_types.FinishReason.STOP
    )

    chain = provider._process_content_parts(
        candidate,
        llm_response,
        validate_output=False,
    )

    assert chain.chain == []
    assert llm_response.result_chain.chain == []


def test_gemini_process_content_parts_allows_empty_parts_when_validation_disabled():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    llm_response = LLMResponse(role="assistant")
    candidate = SimpleNamespace(
        content=SimpleNamespace(parts=[]),
        finish_reason=google_types.FinishReason.STOP,
    )

    chain = provider._process_content_parts(
        candidate,
        llm_response,
        validate_output=False,
    )

    assert chain.chain == []
    assert llm_response.result_chain.chain == []


@pytest.mark.asyncio
async def test_gemini_query_stream_accumulates_text_and_reasoning(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")

    class FakeStream:
        def __init__(self, chunks):
            self._chunks = chunks

        def __aiter__(self):
            self._iterator = iter(self._chunks)
            return self

        async def __anext__(self):
            try:
                return next(self._iterator)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    chunks = [
        SimpleNamespace(
            candidates=[], text="", response_id="skip", usage_metadata=None
        ),
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[google_types.Part(text="ponder", thought=True)]
                    ),
                    finish_reason=None,
                )
            ],
            text="Hel",
            response_id="resp-1",
            usage_metadata=None,
        ),
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(parts=[google_types.Part(text="lo")]),
                    finish_reason=google_types.FinishReason.STOP,
                )
            ],
            text="lo",
            response_id="resp-2",
            usage_metadata=SimpleNamespace(
                prompt_token_count=5,
                cached_content_token_count=2,
                candidates_token_count=3,
            ),
        ),
    ]

    async def fake_generate_content_stream(**kwargs):
        return FakeStream(chunks)

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content_stream=fake_generate_content_stream)
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    responses = [
        response
        async for response in provider._query_stream(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "model": "gemini-test",
            },
            tools=None,
        )
    ]

    assert [response.is_chunk for response in responses] == [True, True, False]
    assert responses[0].reasoning_content == "ponder"
    assert responses[0].completion_text == "Hel"
    assert responses[1].completion_text == "lo"
    assert responses[2].completion_text == "Hello"
    assert responses[2].reasoning_content == "ponder"
    assert responses[2].usage.total == 8


@pytest.mark.asyncio
async def test_gemini_query_stream_merges_streamed_text_with_tool_call_chunk(
    monkeypatch,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")

    class FakeStream:
        def __init__(self, chunks):
            self._chunks = chunks

        def __aiter__(self):
            self._iterator = iter(self._chunks)
            return self

        async def __anext__(self):
            try:
                return next(self._iterator)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    chunks = [
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(parts=[google_types.Part(text="Hel")]),
                    finish_reason=None,
                )
            ],
            text="Hel",
            response_id="resp-1",
            usage_metadata=None,
        ),
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[
                            google_types.Part(text="lo"),
                            google_types.Part.from_function_call(
                                name="lookup",
                                args={"value": 1},
                            ),
                        ]
                    ),
                    finish_reason=google_types.FinishReason.STOP,
                )
            ],
            text="lo",
            response_id="resp-2",
            usage_metadata=SimpleNamespace(
                prompt_token_count=5,
                cached_content_token_count=2,
                candidates_token_count=3,
            ),
        ),
    ]

    async def fake_generate_content_stream(**kwargs):
        return FakeStream(chunks)

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content_stream=fake_generate_content_stream)
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    responses = [
        response
        async for response in provider._query_stream(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "model": "gemini-test",
            },
            tools=None,
        )
    ]

    assert [response.is_chunk for response in responses] == [True, False]
    assert responses[0].completion_text == "Hel"
    assert responses[1].completion_text == "Hello"
    assert responses[1].tools_call_name == ["lookup"]
    assert responses[1].tools_call_args == [{"value": 1}]


@pytest.mark.asyncio
async def test_gemini_query_stream_raises_when_all_chunks_are_empty(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")

    class FakeStream:
        def __init__(self, chunks):
            self._chunks = chunks

        def __aiter__(self):
            self._iterator = iter(self._chunks)
            return self

        async def __anext__(self):
            try:
                return next(self._iterator)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    chunks = [
        SimpleNamespace(
            candidates=[], text="", response_id="skip-1", usage_metadata=None
        ),
        SimpleNamespace(
            candidates=[SimpleNamespace(content=None, finish_reason=None)],
            text="",
            response_id="skip-2",
            usage_metadata=None,
        ),
    ]

    async def fake_generate_content_stream(**kwargs):
        return FakeStream(chunks)

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content_stream=fake_generate_content_stream)
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    with pytest.raises(EmptyModelOutputError, match="no usable output"):
        _ = [
            response
            async for response in provider._query_stream(
                {
                    "messages": [{"role": "user", "content": "hello"}],
                    "model": "gemini-test",
                },
                tools=None,
            )
        ]


@pytest.mark.asyncio
async def test_gemini_handle_api_error_rotates_key_and_retries(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.chosen_api_key = "bad-key"
    provider.provider_config = {}
    provider.set_key = lambda key: setattr(provider, "chosen_api_key", key)

    monkeypatch.setattr(gemini_source_module.random, "choice", lambda keys: keys[-1])
    monkeypatch.setattr(gemini_source_module.asyncio, "sleep", AsyncMock())

    should_retry = await provider._handle_api_error(
        APIError(429, {"message": "API key not valid"}),
        ["bad-key", "good-key"],
        "bad-key",
    )

    assert should_retry is True
    assert provider.chosen_api_key == "good-key"


def test_gemini_key_accessors_and_set_key_reinitialize_client(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.api_keys = ["key-a", "key-b"]
    provider.chosen_api_key = "key-a"
    init_client = []

    monkeypatch.setattr(
        provider,
        "_init_client",
        lambda: init_client.append(provider.chosen_api_key),
    )

    assert provider.get_current_key() == "key-a"
    assert provider.get_keys() == ["key-a", "key-b"]

    provider.set_key("key-b")

    assert provider.chosen_api_key == "key-b"
    assert init_client == ["key-b"]


def test_gemini_init_client_creates_configured_http_client(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.request_headers = {}
    provider.timeout = 30
    provider.api_base = "https://gemini.example"
    provider.chosen_api_key = "key-a"
    provider._http_client = None
    provider._stale_http_clients = []
    provider._close_tasks = set()

    created_http_clients = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            created_http_clients.append(self)

    class FakeHttpOptions:
        def __init__(self, **kwargs):
            self.base_url = kwargs["base_url"]
            self.timeout = kwargs["timeout"]
            self.httpx_async_client = None

    class FakeGenAIClient:
        def __init__(self, *, api_key, http_options):
            self.aio = SimpleNamespace(api_key=api_key, http_options=http_options)

    monkeypatch.setattr(gemini_source_module.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(gemini_source_module.types, "HttpOptions", FakeHttpOptions)
    monkeypatch.setattr(gemini_source_module.genai, "Client", FakeGenAIClient)

    provider._init_client()

    assert len(created_http_clients) == 1
    created_kwargs = created_http_clients[0].kwargs
    assert created_kwargs["event_hooks"] == {
        "request": [provider._enforce_astrbot_user_agent]
    }
    assert {
        key: value for key, value in created_kwargs.items() if key != "event_hooks"
    } == {
        "base_url": "https://gemini.example",
        "timeout": 30,
        "trust_env": False,
        "follow_redirects": False,
    }
    assert provider._stale_http_clients == []
    assert provider.client.api_key == "key-a"
    assert provider.client.http_options.httpx_async_client is provider._http_client


@pytest.mark.asyncio
async def test_gemini_set_key_reuses_transport_and_closes_previous_sdk_client(
    monkeypatch,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.request_headers = {}
    provider.timeout = 30
    provider.api_base = "https://gemini.example"
    provider.chosen_api_key = "key-a"

    old_http = SimpleNamespace(aclose=AsyncMock())
    old_genai = SimpleNamespace(aclose=AsyncMock())
    provider._http_client = old_http
    provider.client = old_genai
    provider._stale_http_clients = []
    provider._close_tasks = set()

    created_http_clients = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            created_http_clients.append(self)

    class FakeHttpOptions:
        def __init__(self, **kwargs):
            self.httpx_async_client = None
            self.base_url = kwargs["base_url"]
            self.timeout = kwargs["timeout"]

    class FakeGenAIClient:
        def __init__(self, *, api_key, http_options):
            self.aio = SimpleNamespace(api_key=api_key, http_options=http_options)

    monkeypatch.setattr(gemini_source_module.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(gemini_source_module.types, "HttpOptions", FakeHttpOptions)
    monkeypatch.setattr(gemini_source_module.genai, "Client", FakeGenAIClient)

    provider.set_key("key-b")
    await asyncio.gather(*list(provider._close_tasks), return_exceptions=True)

    assert created_http_clients == []
    old_http.aclose.assert_not_awaited()
    old_genai.aclose.assert_awaited_once()
    assert provider._http_client is old_http
    assert provider._stale_http_clients == []
    assert provider.client.api_key == "key-b"
    assert provider.client.http_options.httpx_async_client is old_http
    assert provider._close_tasks == set()


@pytest.mark.asyncio
async def test_gemini_handle_api_error_raises_when_no_keys_remain():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.chosen_api_key = "last-key"
    provider.provider_config = {}

    with pytest.raises(
        Exception,
        match="Gemini API rate limit reached or API key issue detected.",
    ):
        await provider._handle_api_error(
            APIError(429, {"message": "API key not valid"}),
            ["last-key"],
            "last-key",
        )


@pytest.mark.asyncio
async def test_gemini_handle_api_error_logs_connection_failure(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.chosen_api_key = "key-a"
    provider.provider_config = {
        "proxy_mode": "custom",
        "proxy_url": "http://proxy.test",
    }
    connection_log = []

    monkeypatch.setattr(gemini_source_module, "is_connection_error", lambda e: True)
    monkeypatch.setattr(
        gemini_source_module,
        "log_connection_failure",
        lambda provider_name, error, proxy: connection_log.append(
            (provider_name, error, proxy)
        ),
    )

    with pytest.raises(APIError):
        await provider._handle_api_error(
            APIError(500, {"message": "upstream reset"}),
            ["key-a", "key-b"],
            "key-a",
        )

    assert len(connection_log) == 1
    assert connection_log[0][0] == "Gemini"
    assert connection_log[0][2] == "http://proxy.test"
    assert isinstance(connection_log[0][1], APIError)


@pytest.mark.asyncio
async def test_gemini_handle_api_error_normalizes_none_message_before_reraising(
    monkeypatch,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.chosen_api_key = "key-a"
    provider.provider_config = {}
    error = APIError(500, {"message": None})

    monkeypatch.setattr(gemini_source_module, "is_connection_error", lambda e: False)

    with pytest.raises(APIError) as exc_info:
        await provider._handle_api_error(error, ["key-a", "key-b"], "key-a")

    assert exc_info.value is error
    assert error.message == ""


@pytest.mark.asyncio
async def test_gemini_handle_api_error_removes_only_the_failed_key(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.chosen_api_key = "rotated-key"
    provider.provider_config = {}
    provider.set_key = lambda key: setattr(provider, "chosen_api_key", key)

    monkeypatch.setattr(gemini_source_module.random, "choice", lambda keys: keys[0])
    monkeypatch.setattr(gemini_source_module.asyncio, "sleep", AsyncMock())

    should_retry = await provider._handle_api_error(
        APIError(429, {"message": "API key not valid"}),
        ["failed-key", "rotated-key"],
        "failed-key",
    )

    assert should_retry is True
    assert provider.chosen_api_key == "rotated-key"


@pytest.mark.asyncio
async def test_gemini_text_chat_pins_attempt_key_and_client(monkeypatch):
    provider = _gemini_stream_provider()
    provider.api_keys = ["key-a", "key-b"]
    provider.chosen_api_key = "key-a"
    provider.client = SimpleNamespace(api_key="key-a")
    provider.set_key = lambda key: setattr(
        provider,
        "client",
        SimpleNamespace(api_key=key),
    )
    expected = LLMResponse(role="assistant")
    seen: list[tuple[str, object]] = []

    async def fake_query(payloads, tools, **kwargs):
        seen.append((kwargs.get("client").api_key, kwargs.get("client")))
        if len(seen) == 1:
            raise APIError(429, {"message": "API key not valid"})
        return expected

    provider._query = fake_query
    monkeypatch.setattr(gemini_source_module.random, "choice", lambda keys: keys[-1])
    monkeypatch.setattr(gemini_source_module.asyncio, "sleep", AsyncMock())

    result = await provider.text_chat(prompt="hello")

    assert result is expected
    assert [entry[0] for entry in seen] == ["key-a", "key-b"]


def test_gemini_require_client_raises_when_not_initialized():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.client = None

    with pytest.raises(RuntimeError, match="Gemini client is not initialized"):
        provider._require_client()


@pytest.mark.asyncio
async def test_gemini_encode_image_bs64_raises_when_resolution_returns_none(
    monkeypatch,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)

    monkeypatch.setattr(
        gemini_source_module,
        "resolve_media_ref_to_base64_data",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        gemini_source_module,
        "describe_media_ref",
        lambda ref: f"desc:{ref}",
    )

    with pytest.raises(
        RuntimeError, match="Failed to encode image data: desc:image-ref"
    ):
        await provider.encode_image_bs64("image-ref")


@pytest.mark.asyncio
async def test_gemini_get_models_wraps_api_errors():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.client = SimpleNamespace(
        models=SimpleNamespace(
            list=AsyncMock(side_effect=APIError(500, {"message": "boom"}))
        )
    )

    with pytest.raises(Exception, match="Failed to fetch Gemini model list: boom"):
        await provider.get_models()


@pytest.mark.asyncio
async def test_gemini_text_chat_retries_after_api_error_and_strips_no_save_flag():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.api_keys = ["key-a", "key-b"]
    provider.chosen_api_key = provider.api_keys[0]
    provider.client = SimpleNamespace()
    provider.get_model = lambda: "gemini-test"
    provider.assemble_context = AsyncMock(
        return_value={"role": "user", "content": "prompt"}
    )
    provider._ensure_message_to_dicts = lambda contexts: list(contexts)
    provider._handle_api_error = AsyncMock(side_effect=[True])
    expected = LLMResponse(role="assistant")
    query_calls: list[tuple[dict, object]] = []

    async def fake_query(
        payloads,
        func_tool,
        *,
        request_max_retries=None,
        conversation_id=None,
        client=None,
    ):
        query_calls.append((payloads, func_tool))
        if len(query_calls) == 1:
            raise APIError(429, {"message": "retry"})
        return expected

    provider._query = fake_query

    result = await provider.text_chat(
        prompt="hello",
        contexts=[{"role": "assistant", "content": "keep", "_no_save": True}],
        system_prompt="system",
        request_max_retries=4,
    )

    assert result is expected
    assert len(query_calls) == 2
    assert query_calls[0][0]["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "assistant", "content": "keep"},
        {"role": "user", "content": "prompt"},
    ]
    provider._handle_api_error.assert_awaited_once()
    assert provider._handle_api_error.await_args.args[1] == ["key-a", "key-b"]
    assert provider._handle_api_error.await_args.args[2] == "key-a"


@pytest.mark.asyncio
async def test_gemini_text_chat_raises_when_error_handler_declines_retry():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.api_keys = ["key-a"]
    provider.chosen_api_key = provider.api_keys[0]
    provider.client = SimpleNamespace()
    provider.get_model = lambda: "gemini-test"
    provider.assemble_context = AsyncMock(
        return_value={"role": "user", "content": "prompt"}
    )
    provider._ensure_message_to_dicts = lambda contexts: list(contexts)
    provider._handle_api_error = AsyncMock(return_value=False)

    async def fake_query(
        payloads,
        func_tool,
        *,
        request_max_retries=None,
        conversation_id=None,
        client=None,
    ):
        raise APIError(500, {"message": "fatal"})

    provider._query = fake_query

    with pytest.raises(Exception, match="Gemini request failed."):
        await provider.text_chat(
            prompt="hello",
            contexts=[],
            request_max_retries=2,
        )

    provider._handle_api_error.assert_awaited_once()


@pytest.mark.asyncio
async def test_gemini_text_chat_expands_tool_call_result_lists():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.api_keys = ["key-a"]
    provider.chosen_api_key = provider.api_keys[0]
    provider.client = SimpleNamespace()
    provider.get_model = lambda: "gemini-test"
    provider.assemble_context = AsyncMock(
        return_value={"role": "user", "content": "prompt"}
    )
    provider._ensure_message_to_dicts = lambda contexts: list(contexts)
    provider._handle_api_error = AsyncMock()
    expected = LLMResponse(role="assistant")
    payloads_seen: list[dict] = []

    class FakeToolCallResult:
        def __init__(self, name: str):
            self.name = name

        def to_messages(self):
            return [{"role": "tool", "content": f"result-{self.name}"}]

    async def fake_query(
        payloads,
        func_tool,
        *,
        request_max_retries=None,
        conversation_id=None,
        client=None,
    ):
        payloads_seen.append(payloads)
        return expected

    provider._query = fake_query

    result = await provider.text_chat(
        prompt="hello",
        contexts=[{"role": "assistant", "content": "keep"}],
        tool_calls_result=[FakeToolCallResult("a"), FakeToolCallResult("b")],
    )

    assert result is expected
    assert payloads_seen == [
        {
            "messages": [
                {"role": "assistant", "content": "keep"},
                {"role": "user", "content": "prompt"},
                {"role": "tool", "content": "result-a"},
                {"role": "tool", "content": "result-b"},
            ],
            "model": "gemini-test",
        }
    ]


@pytest.mark.asyncio
async def test_gemini_text_chat_stream_retries_after_api_error():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.api_keys = ["key-a", "key-b"]
    provider.chosen_api_key = provider.api_keys[0]
    provider.client = SimpleNamespace()
    provider.get_model = lambda: "gemini-test"
    provider.assemble_context = AsyncMock(
        return_value={"role": "user", "content": "prompt"}
    )
    provider._ensure_message_to_dicts = lambda contexts: list(contexts)
    provider._handle_api_error = AsyncMock(side_effect=[True])
    yielded = [
        LLMResponse(role="assistant", is_chunk=True),
        LLMResponse(role="assistant", is_chunk=False),
    ]
    stream_calls: list[dict] = []

    async def fake_query_stream(
        payloads,
        func_tool,
        *,
        request_max_retries=None,
        conversation_id=None,
        client=None,
    ):
        stream_calls.append(payloads)
        if len(stream_calls) == 1:
            raise APIError(429, {"message": "retry"})
        for item in yielded:
            yield item

    provider._query_stream = fake_query_stream

    responses = [
        item
        async for item in provider.text_chat_stream(
            prompt="hello",
            contexts=[],
            system_prompt="system",
            request_max_retries=3,
        )
    ]

    assert responses == yielded
    assert len(stream_calls) == 2
    assert stream_calls[0]["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "prompt"},
    ]
    provider._handle_api_error.assert_awaited_once()
    assert provider._handle_api_error.await_args.args[1] == ["key-a", "key-b"]
    assert provider._handle_api_error.await_args.args[2] == "key-a"


@pytest.mark.asyncio
async def test_gemini_text_chat_stream_retries_with_tool_results_and_strips_no_save_flag():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.api_keys = ["key-a", "key-b"]
    provider.chosen_api_key = provider.api_keys[0]
    provider.client = SimpleNamespace()
    provider.get_model = lambda: "gemini-test"
    provider.assemble_context = AsyncMock(
        return_value={"role": "user", "content": "prompt"}
    )
    provider._ensure_message_to_dicts = lambda contexts: list(contexts)
    provider._handle_api_error = AsyncMock(side_effect=[True])
    yielded = [LLMResponse(role="assistant", is_chunk=False)]
    stream_calls: list[dict] = []

    class FakeToolCallResult:
        def __init__(self, name: str) -> None:
            self.name = name

        def to_messages(self):
            return [{"role": "tool", "content": f"result-{self.name}"}]

    async def fake_query_stream(
        payloads,
        func_tool,
        *,
        request_max_retries=None,
        conversation_id=None,
        client=None,
    ):
        stream_calls.append(payloads)
        if len(stream_calls) == 1:
            raise APIError(429, {"message": "retry"})
        for item in yielded:
            yield item

    provider._query_stream = fake_query_stream

    responses = [
        item
        async for item in provider.text_chat_stream(
            prompt="hello",
            contexts=[{"role": "assistant", "content": "keep", "_no_save": True}],
            system_prompt="system",
            tool_calls_result=[FakeToolCallResult("a"), FakeToolCallResult("b")],
            request_max_retries=3,
        )
    ]

    assert responses == yielded
    assert len(stream_calls) == 2
    assert stream_calls[0]["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "assistant", "content": "keep"},
        {"role": "user", "content": "prompt"},
        {"role": "tool", "content": "result-a"},
        {"role": "tool", "content": "result-b"},
    ]
    assert stream_calls[1]["messages"] == stream_calls[0]["messages"]


@pytest.mark.asyncio
async def test_gemini_prepare_query_config_keeps_image_modality_and_sets_tools():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "gm_native_coderunner": True,
        "gm_native_search": True,
        "gm_url_context": True,
        "gm_thinking_config": {"level": "HIGH"},
    }
    provider.provider_settings = {"streaming_response": True}
    provider.safety_settings = []
    provider.get_model = lambda: "gemini-3.8-flash"

    config = await provider._prepare_query_config(
        {"model": "gemini-3.8-flash", "max_tokens": 128, "temperature": 1.2},
        tools=FakeToolSet(),
        tool_choice="required",
        system_instruction="system",
        modalities=["TEXT", "IMAGE"],
        streaming=False,
    )

    assert config.system_instruction == "system"
    assert config.temperature == 1.2
    assert config.max_output_tokens == 128
    assert config.response_modalities == ["TEXT", "IMAGE"]
    assert config.tools is not None
    assert len(config.tools) == 4
    assert (
        config.tool_config.function_calling_config.mode
        is google_types.FunctionCallingConfigMode.ANY
    )
    assert config.thinking_config.thinking_level == google_types.ThinkingLevel.HIGH
    assert config.automatic_function_calling.disable is True

    with pytest.raises(ValueError, match="IMAGE"):
        await provider._prepare_query_config(
            {"model": "gemini-3.8-flash"},
            modalities=["TEXT", "IMAGE"],
            streaming=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "tool_choice", "expected_mode", "expected_flag"),
    [
        (
            "gemini-3",
            "auto",
            google_types.FunctionCallingConfigMode.VALIDATED,
            True,
        ),
        (
            "gemini-3.7-flash",
            "auto",
            google_types.FunctionCallingConfigMode.VALIDATED,
            True,
        ),
        (
            "gemini-3.7-flash",
            "required",
            google_types.FunctionCallingConfigMode.ANY,
            True,
        ),
        (
            "gemini-4-pro",
            "auto",
            google_types.FunctionCallingConfigMode.VALIDATED,
            True,
        ),
        (
            "gemini-2.5-flash",
            "auto",
            google_types.FunctionCallingConfigMode.AUTO,
            False,
        ),
    ],
)
async def test_gemini_prepare_query_config_combines_builtin_and_function_tools(
    model,
    tool_choice,
    expected_mode,
    expected_flag,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"gm_native_search": True}
    provider.provider_settings = {}
    provider.safety_settings = []
    provider.get_model = lambda: model

    config = await provider._prepare_query_config(
        {"model": model},
        tools=FakeToolSet(),
        tool_choice=tool_choice,
    )

    assert config.tools is not None
    assert len(config.tools) == 2
    assert config.tool_config.function_calling_config.mode is expected_mode
    assert (
        bool(getattr(config.tool_config, "include_server_side_tool_invocations", False))
        is expected_flag
    )


@pytest.mark.asyncio
async def test_gemini_prepare_query_config_reads_custom_extra_body_aliases():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "custom_extra_body": {
            "temperature": 0.3,
            "maxOutputTokens": 256,
            "topP": 0.9,
            "stop": ["END"],
        }
    }
    provider.provider_settings = {}
    provider.safety_settings = []
    provider.get_model = lambda: "gemini-test"

    config = await provider._prepare_query_config({"model": "gemini-test"})

    assert config.temperature == 0.3
    assert config.max_output_tokens == 256
    assert config.top_p == 0.9
    assert config.stop_sequences == ["END"]


@pytest.mark.asyncio
async def test_gemini_prepare_query_config_prefers_request_over_custom_extra_body():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"custom_extra_body": {"temperature": 0.3, "seed": 7}}
    provider.provider_settings = {}
    provider.safety_settings = []
    provider.get_model = lambda: "gemini-test"

    config = await provider._prepare_query_config(
        {"model": "gemini-test", "temperature": 1.1}
    )

    assert config.temperature == 1.1
    assert config.seed == 7


@pytest.mark.asyncio
async def test_gemini_prepare_query_config_rejects_unsupported_custom_extra_body():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"custom_extra_body": {"reasoning_effort": "high"}}
    provider.provider_settings = {}
    provider.safety_settings = []
    provider.get_model = lambda: "gemini-test"

    with pytest.raises(ValueError, match="Unsupported Gemini custom_extra_body"):
        await provider._prepare_query_config({"model": "gemini-test"})

    provider.provider_config = {"custom_extra_body": []}
    with pytest.raises(ValueError, match="must be a JSON object"):
        await provider._prepare_query_config({"model": "gemini-test"})


@pytest.mark.asyncio
async def test_gemini_prepare_query_config_no_longer_special_cases_gemini_2_lite():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "gm_native_coderunner": True,
        "gm_native_search": True,
        "gm_url_context": True,
    }
    provider.provider_settings = {"streaming_response": False}
    provider.safety_settings = []
    provider.get_model = lambda: "gemini-2.0-lite"

    config = await provider._prepare_query_config({"model": "gemini-2.0-lite"})

    assert config.tools is not None
    assert len(config.tools) == 3
    assert config.tool_config is None
    assert config.response_modalities == ["TEXT"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "gemini-3",
        "models/gemini-3.5-flash-lite",
        "gemini-3.7-flash",
        "gemini-3.8-flash",
        "gemini-3.1-pro-preview",
    ],
)
async def test_gemini_thinking_level_is_serialized_on_every_request(model):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"gm_thinking_config": {"level": "HIGH"}}
    provider.provider_settings = {"streaming_response": False}
    provider.safety_settings = []
    provider.get_model = lambda: model

    first_config = await provider._prepare_query_config({"model": model})
    second_config = await provider._prepare_query_config({"model": model})

    assert first_config.thinking_config is not None
    assert second_config.thinking_config is not None
    assert first_config.thinking_config.model_dump(exclude_none=True) == {
        "thinking_level": google_types.ThinkingLevel.HIGH,
    }
    assert second_config.thinking_config.model_dump(exclude_none=True) == {
        "thinking_level": google_types.ThinkingLevel.HIGH,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "gemini-helium",
        "models/gemini-helium",
        "gemini-4-helium",
        "[AN]gemini-helium",
        "【中转】gemini-helium",
    ],
)
async def test_gemini_helium_ids_accept_minimal_reasoning_effort(model):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "gm_thinking_config": {"level": "HIGH"},
        "custom_extra_body": {"reasoning_effort": "minimal"},
    }
    provider.provider_settings = {}
    provider.model_name = model
    provider.safety_settings = []

    config = await provider._prepare_query_config({"model": model})

    assert config.response_modalities == ["TEXT"]
    assert config.thinking_config is not None
    assert config.thinking_config.model_dump(exclude_none=True) == {
        "thinking_level": google_types.ThinkingLevel.MINIMAL,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "provider_config"),
    [
        ("gemini-4-argon", {}),
        ("gemini-4-argon", {"gm_thinking_config": {"level": "HIGH"}}),
        (
            "gemini-4-argon",
            {
                "gm_thinking_config": {"level": "HIGH"},
                "custom_extra_body": {"reasoning_effort": "auto"},
            },
        ),
        ("gemini-4-argon", {"custom_extra_body": {"reasoning_effort": "xhigh"}}),
        ("gemini-3.8-flash", {"gm_thinking_config": {"level": "MINIMAL"}}),
        (
            "gemini-2.5-flash",
            {"gm_thinking_config": {"budget": 128, "level": "HIGH"}},
        ),
    ],
)
async def test_gemini_omits_unset_or_unsupported_thinking_config(
    model, provider_config
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = provider_config
    provider.provider_settings = {}
    provider.model_name = "gemini-2.5-flash"
    provider.safety_settings = []

    config = await provider._prepare_query_config({"model": model})

    assert "thinking_config" not in config.model_dump(exclude_none=True)


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:XHIGH is not a valid ThinkingLevel:UserWarning")
async def test_gemini_4_neon_accepts_xhigh_reasoning_effort():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"custom_extra_body": {"reasoning_effort": "xhigh"}}
    provider.provider_settings = {}
    provider.model_name = "gemini-4-neon"
    provider.safety_settings = []

    config = await provider._prepare_query_config({})

    assert config.model_dump(exclude_none=True)["thinking_config"] == {
        "thinking_level": google_types.ThinkingLevel("XHIGH"),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "gemini-4-carbon",
        "models/gemini-4-carbon",
        "publishers/google/models/gemini-4-carbon",
        "projects/example/locations/global/publishers/google/models/Gemini-4-Carbon",
        "gemini-4-neon",
    ],
)
async def test_gemini_4_serializes_explicit_reasoning_effort(model):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "gm_thinking_config": {"level": "HIGH"},
        "custom_extra_body": {"reasoning_effort": "low"},
    }
    provider.provider_settings = {}
    provider.model_name = model
    provider.safety_settings = []

    config = await provider._prepare_query_config({})

    assert config.model_dump(exclude_none=True)["thinking_config"] == {
        "thinking_level": google_types.ThinkingLevel.LOW,
    }


@pytest.mark.asyncio
async def test_gemini_4_forces_text_modality_and_ignores_sampling_controls():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "custom_extra_body": {
            "reasoning_effort": "low",
            "temperature": 0.5,
        }
    }
    provider.provider_settings = {"streaming_response": False}
    provider.safety_settings = []
    provider.get_model = lambda: "gemini-4-hydrogen"

    config = await provider._prepare_query_config(
        {"model": "gemini-4-hydrogen", "temperature": 1.2, "topP": 0.8},
        modalities=["TEXT", "IMAGE"],
    )

    assert config.response_modalities == ["TEXT"]
    assert config.temperature is None
    assert config.top_p is None
    assert config.thinking_config is not None
    assert config.thinking_config.model_dump(exclude_none=True) == {
        "thinking_level": google_types.ThinkingLevel.LOW,
    }


@pytest.mark.asyncio
async def test_gemini_prepare_query_config_ignores_invalid_thinking_level(caplog):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "gm_thinking_config": {"level": "invalid"},
    }
    provider.provider_settings = {"streaming_response": False}
    provider.safety_settings = []
    provider.get_model = lambda: "gemini-3.1-pro"

    config = await provider._prepare_query_config({"model": "gemini-3.1-pro"})

    assert config.thinking_config is None
    assert (
        "Invalid thinking level INVALID for gemini-3.1-pro, using model default"
        in caplog.text
    )


@pytest.mark.parametrize(
    ("raw_model", "expected_model"),
    [
        ("gemini-2.5-flash", "gemini-2.5-flash"),
        ("models/gemini-2.5-flash", "gemini-2.5-flash"),
        ("[AN]gemini-4-hydrogen", "gemini-4-hydrogen"),
        ("【中转】gemini-4-hydrogen", "gemini-4-hydrogen"),
        ("[AN]gemini-helium", "gemini-helium"),
        ("【中转】gemini-helium", "gemini-helium"),
        ("projects/example/models/Gemini-4-Carbon", "gemini-4-carbon"),
        ("non-gemini-model", "non-gemini-model"),
        ("abcgemini-4-hydrogen", "abcgemini-4-hydrogen"),
    ],
)
def test_normalize_gemini_model_name(raw_model, expected_model):
    assert (
        gemini_source_module._normalize_gemini_model_name(raw_model) == expected_model
    )


@pytest.mark.asyncio
async def test_gemini_relay_alias_applies_gemini_4_rules():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "custom_extra_body": {
            "reasoning_effort": "low",
            "temperature": 0.5,
        }
    }
    provider.provider_settings = {"streaming_response": False}
    provider.safety_settings = []
    provider.model_name = "gemini-4-hydrogen"

    config = await provider._prepare_query_config(
        {"model": "[AN]gemini-4-hydrogen", "temperature": 1.2, "topP": 0.8},
        modalities=["TEXT", "IMAGE"],
    )

    assert config.response_modalities == ["TEXT"]
    assert config.temperature is None
    assert config.top_p is None
    assert config.thinking_config is not None
    assert config.thinking_config.model_dump(exclude_none=True) == {
        "thinking_level": google_types.ThinkingLevel.LOW,
    }


@pytest.mark.asyncio
async def test_gemini_relay_alias_applies_gemini_3_thinking_level():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"gm_thinking_config": {"level": "HIGH"}}
    provider.provider_settings = {}
    provider.safety_settings = []
    provider.model_name = "gemini-3.7-flash"

    config = await provider._prepare_query_config({"model": "【中转】gemini-3.7-flash"})

    assert config.thinking_config is not None
    assert config.thinking_config.model_dump(exclude_none=True) == {
        "thinking_level": google_types.ThinkingLevel.HIGH,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "gemini-2.5-pro",
        "gemini-2.5-flash-preview-09-2025",
        "[AN]gemini-2.5-flash-preview-09-2025",
        "gemini-2.5-flash-image",
        "gemini-2.5-pro-preview-tts",
    ],
)
async def test_gemini_2_5_models_ignore_legacy_thinking_budget(model):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {
        "gm_thinking_config": {"budget": 128, "level": "HIGH"},
    }
    provider.provider_settings = {}
    provider.safety_settings = []
    provider.model_name = model

    config = await provider._prepare_query_config({"model": model})

    assert config.thinking_config is None


@pytest.mark.parametrize(
    ("env_name", "env_value", "expected"),
    [
        (None, None, "v1beta"),
        ("GOOGLE_GENAI_API_VERSION", "v1", "v1"),
        ("GOOGLE_GENAI_USE_VERTEXAI", "true", None),
        ("GOOGLE_GENAI_USE_ENTERPRISE", "1", None),
    ],
)
def test_gemini_api_version(monkeypatch, env_name, env_value, expected):
    for name in (
        "GOOGLE_GENAI_API_VERSION",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_ENTERPRISE",
    ):
        monkeypatch.delenv(name, raising=False)
    if env_name is not None:
        monkeypatch.setenv(env_name, env_value)

    assert gemini_source_module.gemini_api_version() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_name", "env_value", "expected"),
    [
        (None, None, "v1beta"),
        ("GOOGLE_GENAI_API_VERSION", "v1", "v1"),
    ],
)
async def test_gemini_client_uses_effective_api_version(
    monkeypatch, env_name, env_value, expected
):
    for name in (
        "GOOGLE_GENAI_API_VERSION",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_ENTERPRISE",
    ):
        monkeypatch.delenv(name, raising=False)
    if env_name is not None:
        monkeypatch.setenv(env_name, env_value)

    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.request_headers = {}
    provider.timeout = 30
    provider.api_base = "https://gemini.example"
    provider.chosen_api_key = "key-a"
    provider._http_client = None
    provider._stale_http_clients = []
    provider._close_tasks = set()

    provider._init_client()
    try:
        assert provider.client._api_client._http_options.api_version == expected
    finally:
        if provider._http_client is not None:
            await provider._http_client.aclose()
        await provider.client.aclose()


@pytest.mark.asyncio
async def test_gemini_query_config_carries_conversation_header():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {"streaming_response": False}
    provider.safety_settings = []
    provider.get_model = lambda: "gemini-3.7-flash"

    config = await provider._prepare_query_config(
        {"model": "gemini-3.7-flash"},
        conversation_id="conversation-1",
    )
    plain_config = await provider._prepare_query_config({"model": "gemini-3.7-flash"})

    assert config.http_options is not None
    assert config.http_options.headers == {
        "x-astrbot-conversation-id": "conversation-1"
    }
    assert plain_config.http_options is None


def test_gemini_process_content_parts_rejects_empty_candidate_content():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    llm_response = LLMResponse(role="assistant")
    candidate = SimpleNamespace(
        content=None, finish_reason=google_types.FinishReason.STOP
    )

    with pytest.raises(
        EmptyModelOutputError,
        match="Gemini candidate content is empty",
    ):
        provider._process_content_parts(candidate, llm_response)


def test_gemini_process_content_parts_rejects_empty_candidate_parts():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    llm_response = LLMResponse(role="assistant")
    candidate = SimpleNamespace(
        content=SimpleNamespace(parts=[]),
        finish_reason=google_types.FinishReason.STOP,
    )

    with pytest.raises(
        EmptyModelOutputError,
        match="Gemini candidate content parts are empty",
    ):
        provider._process_content_parts(candidate, llm_response)


@pytest.mark.asyncio
async def test_gemini_query_stream_returns_function_call_response_immediately(
    monkeypatch,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")

    class FakeStream:
        def __init__(self, chunks):
            self._chunks = chunks

        def __aiter__(self):
            self._iterator = iter(self._chunks)
            return self

        async def __anext__(self):
            try:
                return next(self._iterator)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    function_part = google_types.Part.from_function_call(
        name="lookup",
        args={"value": 1},
    )
    chunks = [
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(parts=[function_part]),
                    finish_reason=None,
                )
            ],
            text="",
            response_id="resp-tool",
            usage_metadata=SimpleNamespace(
                prompt_token_count=4,
                cached_content_token_count=0,
                candidates_token_count=2,
            ),
        )
    ]

    async def fake_generate_content_stream(**kwargs):
        return FakeStream(chunks)

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content_stream=fake_generate_content_stream)
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    responses = [
        response
        async for response in provider._query_stream(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "model": "gemini-test",
            },
            tools=None,
        )
    ]

    assert len(responses) == 1
    assert responses[0].is_chunk is False
    assert responses[0].role == "tool"
    assert responses[0].tools_call_name == ["lookup"]
    assert responses[0].tools_call_args == [{"value": 1}]
    assert responses[0].tools_call_ids == ["lookup"]
    assert responses[0].usage.total == 6


@pytest.mark.asyncio
async def test_gemini_query_retries_capability_fallbacks_before_success(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"gm_resp_image_modal": True}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")

    result = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(parts=[google_types.Part(text="final answer")]),
                finish_reason=google_types.FinishReason.STOP,
            )
        ],
        response_id="resp-final",
        usage_metadata=SimpleNamespace(
            prompt_token_count=5,
            cached_content_token_count=2,
            candidates_token_count=3,
        ),
    )
    outcomes = [
        APIError(400, {"message": "Developer instruction is not enabled"}),
        APIError(400, {"message": "Function calling is not enabled"}),
        APIError(400, {"message": "Multi-modal output is not supported"}),
        result,
    ]

    async def fake_generate_content(**kwargs):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content=fake_generate_content)
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    response = await provider._query(
        {
            "messages": [
                {"role": "system", "content": "system prompt"},
                {"role": "user", "content": "hello"},
            ],
            "model": "gemini-test",
            "tool_choice": "required",
        },
        tools=FakeToolSet(),
    )

    assert response.id == "resp-final"
    assert response.completion_text == "final answer"
    assert response.usage.total == 8
    assert provider._prepare_query_config.await_count == 4
    first_call, second_call, third_call, fourth_call = (
        provider._prepare_query_config.await_args_list
    )
    assert first_call.args[3] == "system prompt"
    assert first_call.args[4] == ["TEXT", "IMAGE"]
    assert second_call.args[3] is None
    assert second_call.args[1] is not None
    assert third_call.args[1] is None
    assert third_call.args[4] == ["TEXT", "IMAGE"]
    assert fourth_call.args[1] is None
    assert fourth_call.args[4] == ["TEXT"]


@pytest.mark.asyncio
async def test_gemini_query_raises_when_candidates_are_empty(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")
    provider.client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=AsyncMock(
                return_value=SimpleNamespace(
                    candidates=[],
                    response_id="resp-empty",
                    usage_metadata=None,
                )
            )
        )
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    with pytest.raises(Exception, match="Gemini request failed: candidates is empty."):
        await provider._query(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "model": "gemini-test",
            },
            tools=None,
        )


@pytest.mark.asyncio
async def test_gemini_query_reraises_unrecognized_api_error(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")
    provider.client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=AsyncMock(
                side_effect=APIError(500, {"message": "unhandled provider failure"})
            )
        )
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    with pytest.raises(APIError, match="unhandled provider failure"):
        await provider._query(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "model": "gemini-test",
            },
            tools=None,
        )

    provider._prepare_query_config.assert_awaited_once()


@pytest.mark.asyncio
async def test_gemini_query_recitation_retries_with_unchanged_parameters(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")

    recitation = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(parts=[google_types.Part(text="retry")]),
                finish_reason=google_types.FinishReason.RECITATION,
            )
        ],
        response_id="resp-retry",
        usage_metadata=None,
    )
    success = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(parts=[google_types.Part(text="done")]),
                finish_reason=google_types.FinishReason.STOP,
            )
        ],
        response_id="resp-ok",
        usage_metadata=None,
    )
    outcomes = [recitation, success]

    async def fake_generate_content(**kwargs):
        return outcomes.pop(0)

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content=fake_generate_content)
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    response = await provider._query(
        {"messages": [{"role": "user", "content": "hello"}], "model": "gemini-test"},
        tools=None,
    )

    assert response.id == "resp-ok"
    assert response.completion_text == "done"
    assert provider._prepare_query_config.await_count == 2
    first_payloads = provider._prepare_query_config.await_args_list[0].args[0]
    second_payloads = provider._prepare_query_config.await_args_list[1].args[0]
    assert first_payloads is second_payloads
    assert "temperature" not in first_payloads


@pytest.mark.asyncio
async def test_gemini_query_recitation_raises_after_two_retries(
    monkeypatch,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")

    recitation = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(parts=[google_types.Part(text="retry")]),
                finish_reason=google_types.FinishReason.RECITATION,
            )
        ],
        response_id="resp-retry",
        usage_metadata=None,
    )
    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content=AsyncMock(return_value=recitation))
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    with pytest.raises(
        Exception,
        match="Gemini recitation still occurred after 2 retries",
    ):
        await provider._query(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "model": "gemini-test",
            },
            tools=None,
        )


@pytest.mark.asyncio
async def test_gemini_query_stream_retries_after_capability_fallbacks(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")

    class FakeStream:
        def __init__(self, chunks):
            self._chunks = chunks

        def __aiter__(self):
            self._iterator = iter(self._chunks)
            return self

        async def __anext__(self):
            try:
                return next(self._iterator)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    outcomes = [
        APIError(400, {"message": "Developer instruction is not enabled"}),
        APIError(400, {"message": "Function calling is not enabled"}),
        FakeStream(
            [
                SimpleNamespace(
                    candidates=[
                        SimpleNamespace(
                            content=SimpleNamespace(
                                parts=[google_types.Part(text="ok")]
                            ),
                            finish_reason=google_types.FinishReason.STOP,
                        )
                    ],
                    text="ok",
                    response_id="resp-stream",
                    usage_metadata=None,
                )
            ]
        ),
    ]

    async def fake_generate_content_stream(**kwargs):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content_stream=fake_generate_content_stream)
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    responses = [
        response
        async for response in provider._query_stream(
            {
                "messages": [
                    {"role": "system", "content": "system prompt"},
                    {"role": "user", "content": "hello"},
                ],
                "model": "gemini-test",
                "tool_choice": "required",
            },
            tools=FakeToolSet(),
        )
    ]

    assert [response.is_chunk for response in responses] == [True, False]
    assert responses[-1].completion_text == "ok"
    assert provider._prepare_query_config.await_count == 3
    first_call, second_call, third_call = provider._prepare_query_config.await_args_list
    assert first_call.args[3] == "system prompt"
    assert second_call.args[3] is None
    assert second_call.args[1] is not None
    assert third_call.args[1] is None


@pytest.mark.asyncio
async def test_gemini_query_stream_final_tool_only_response_is_usable(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")

    class FakeStream:
        def __init__(self, chunks):
            self._chunks = chunks

        def __aiter__(self):
            self._iterator = iter(self._chunks)
            return self

        async def __anext__(self):
            try:
                return next(self._iterator)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    function_part = google_types.Part.from_function_call(
        name="lookup",
        args={"value": 1},
    )
    chunks = [
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[google_types.Part(text="ponder", thought=True)]
                    ),
                    finish_reason=None,
                )
            ],
            text="",
            response_id="resp-think",
            usage_metadata=None,
        ),
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(parts=[function_part]),
                    finish_reason=google_types.FinishReason.STOP,
                )
            ],
            text="",
            response_id="resp-final-tool",
            usage_metadata=SimpleNamespace(
                prompt_token_count=2,
                cached_content_token_count=0,
                candidates_token_count=1,
            ),
        ),
    ]

    async def fake_generate_content_stream(**kwargs):
        return FakeStream(chunks)

    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content_stream=fake_generate_content_stream)
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    responses = [
        response
        async for response in provider._query_stream(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "model": "gemini-test",
            },
            tools=None,
        )
    ]

    assert [response.is_chunk for response in responses] == [True, False]
    assert responses[0].reasoning_content == "ponder"
    assert responses[1].role == "tool"
    assert responses[1].tools_call_name == ["lookup"]
    assert responses[1].tools_call_args == [{"value": 1}]
    assert responses[1].usage.total == 3


@pytest.mark.asyncio
async def test_gemini_query_stream_reraises_unrecognized_api_error(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.get_model = lambda: "gemini-test"
    provider._prepare_conversation = AsyncMock(return_value=["conversation"])
    provider._prepare_query_config = AsyncMock(return_value="config")
    provider.client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content_stream=AsyncMock(
                side_effect=APIError(500, {"message": "unhandled stream failure"})
            )
        )
    )

    async def fake_retry_provider_request(name, factory, max_attempts=None):
        return await factory()

    monkeypatch.setattr(
        gemini_source_module,
        "retry_provider_request",
        fake_retry_provider_request,
    )

    with pytest.raises(APIError, match="unhandled stream failure"):
        _ = [
            response
            async for response in provider._query_stream(
                {
                    "messages": [{"role": "user", "content": "hello"}],
                    "model": "gemini-test",
                },
                tools=None,
            )
        ]

    provider._prepare_query_config.assert_awaited_once()


@pytest.mark.asyncio
async def test_gemini_text_chat_stream_stops_when_error_handler_declines_retry():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.api_keys = ["key-a", "key-b"]
    provider.chosen_api_key = provider.api_keys[0]
    provider.client = SimpleNamespace()
    provider.get_model = lambda: "gemini-test"
    provider.assemble_context = AsyncMock(
        return_value={"role": "user", "content": "prompt"}
    )
    provider._ensure_message_to_dicts = lambda contexts: list(contexts)
    provider._handle_api_error = AsyncMock(return_value=False)
    stream_calls: list[dict] = []

    async def fake_query_stream(
        payloads,
        func_tool,
        *,
        request_max_retries=None,
        conversation_id=None,
        client=None,
    ):
        stream_calls.append(payloads)
        raise APIError(500, {"message": "fatal"})
        yield

    provider._query_stream = fake_query_stream

    responses = [
        item
        async for item in provider.text_chat_stream(
            prompt="hello",
            contexts=[{"role": "assistant", "content": "keep", "_no_save": True}],
            system_prompt="system",
            request_max_retries=2,
        )
    ]

    assert responses == []
    assert stream_calls == [
        {
            "messages": [
                {"role": "system", "content": "system"},
                {"role": "assistant", "content": "keep"},
                {"role": "user", "content": "prompt"},
            ],
            "model": "gemini-test",
        }
    ]
    provider._handle_api_error.assert_awaited_once()
    assert provider._handle_api_error.await_args.args[1] == ["key-a", "key-b"]
    assert provider._handle_api_error.await_args.args[2] == "key-a"


@pytest.mark.asyncio
async def test_gemini_terminate_closes_clients_and_clears_references():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.client = AsyncMock()
    current_client = SimpleNamespace(name="current")
    stale_clients = [
        SimpleNamespace(name="stale-1"),
        SimpleNamespace(name="stale-2"),
    ]
    provider._http_client = current_client
    provider._stale_http_clients = list(stale_clients)
    provider._close_httpx_client = AsyncMock()

    await provider.terminate()

    provider._close_httpx_client.assert_has_awaits(
        [call(stale_clients[0]), call(stale_clients[1]), call(current_client)]
    )
    assert provider._close_httpx_client.await_count == 3
    assert provider.client is None
    assert provider._stale_http_clients == []
    assert provider._http_client is None


@pytest.mark.asyncio
async def test_gemini_terminate_swallows_client_aclose_errors():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    client = AsyncMock()
    client.aclose.side_effect = RuntimeError("close failed")
    provider.client = client
    provider._http_client = None
    provider._stale_http_clients = []
    provider._close_httpx_client = AsyncMock()

    await provider.terminate()

    client.aclose.assert_awaited_once()
    provider._close_httpx_client.assert_awaited_once_with(None)
    assert provider.client is None


@pytest.mark.asyncio
async def test_gemini_close_httpx_client_swallows_aclose_errors():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    client = AsyncMock()
    client.aclose.side_effect = RuntimeError("close failed")

    await provider._close_httpx_client(client)

    client.aclose.assert_awaited_once()


def _gemini_part(*, text=None, thought=None, function_call=None):
    return SimpleNamespace(
        text=text,
        thought=thought,
        function_call=function_call,
        inline_data=None,
        thought_signature=None,
    )


def _gemini_stream_chunk(
    *,
    text=None,
    thought=None,
    function_call=None,
    finish_reason=None,
    response_id="resp-1",
    parts=None,
):
    parts = list(parts) if parts is not None else []
    if text is not None:
        parts.append(_gemini_part(text=text))
    if thought is not None:
        parts.append(_gemini_part(text=thought, thought=True))
    if function_call is not None:
        parts.append(_gemini_part(function_call=function_call))
    return SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(parts=parts),
                finish_reason=finish_reason,
            )
        ],
        text=text,
        response_id=response_id,
        usage_metadata=None,
    )


def _gemini_stream_provider():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.model_name = "gemini-3.7-flash"
    provider.safety_settings = []
    provider.chosen_api_key = "unused"
    provider.client = SimpleNamespace(
        models=SimpleNamespace(generate_content_stream=lambda **kwargs: None)
    )
    return provider


async def _drain_gemini_stream(provider, monkeypatch, chunks):
    async def fake_stream():
        for chunk in chunks:
            yield chunk

    async def generate_content_stream(**kwargs):
        return fake_stream()

    monkeypatch.setattr(
        provider.client.models, "generate_content_stream", generate_content_stream
    )

    async def fake_prepare_conversation(_payloads):
        return []

    async def fake_prepare_query_config(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(provider, "_prepare_conversation", fake_prepare_conversation)
    monkeypatch.setattr(provider, "_prepare_query_config", fake_prepare_query_config)
    monkeypatch.setattr(provider, "_require_client", lambda: provider.client)
    monkeypatch.setattr(provider, "get_model", lambda: "gemini-3.7-flash")
    return [
        response
        async for response in provider._query_stream(
            payloads={
                "messages": [{"role": "user", "content": "what's the weather?"}],
                "model": "gemini-3.7-flash",
            },
            tools=None,
        )
    ]


@pytest.mark.asyncio
async def test_gemini_stream_keeps_narration_emitted_before_tool_call(monkeypatch):
    provider = _gemini_stream_provider()
    tool_call = SimpleNamespace(
        name="get_weather",
        args={"city": "Shenyang"},
        id="call-1",
        thought_signature=None,
    )

    responses = await _drain_gemini_stream(
        provider,
        monkeypatch,
        [
            _gemini_stream_chunk(text="Sure, let me check that for you."),
            _gemini_stream_chunk(function_call=tool_call),
        ],
    )

    final = responses[-1]
    assert final.is_chunk is False
    assert final.tools_call_name == ["get_weather"]
    plain_text = "".join(
        part.text
        for part in (final.result_chain.chain or [])
        if isinstance(part, Comp.Plain)
    )
    assert "Sure, let me check that for you." in plain_text


@pytest.mark.asyncio
async def test_gemini_stream_attaches_pending_server_side_parts_to_tool_call(
    monkeypatch,
):
    provider = _gemini_stream_provider()
    code_part = google_types.Part(
        executable_code=google_types.ExecutableCode(
            code="print(1)",
            language=google_types.Language.PYTHON,
        )
    )
    tool_call = SimpleNamespace(
        name="get_weather",
        args={"city": "Shenyang"},
        id="call-1",
        thought_signature=None,
    )

    responses = await _drain_gemini_stream(
        provider,
        monkeypatch,
        [
            _gemini_stream_chunk(parts=[code_part]),
            _gemini_stream_chunk(function_call=tool_call),
        ],
    )

    final = responses[-1]
    assert final.tools_call_ids == ["call-1"]
    assert final.tools_call_extra_content["call-1"]["google"]["server_parts"] == [
        code_part.model_dump(exclude_none=True, mode="json")
    ]


@pytest.mark.asyncio
async def test_gemini_stream_keeps_reasoning_from_tool_call_chunk(monkeypatch):
    provider = _gemini_stream_provider()
    tool_call = SimpleNamespace(
        name="get_weather",
        args={"city": "Shenyang"},
        id="call-1",
        thought_signature=None,
    )

    responses = await _drain_gemini_stream(
        provider,
        monkeypatch,
        [
            _gemini_stream_chunk(thought="weighing options"),
            _gemini_stream_chunk(function_call=tool_call, thought="deciding to call"),
        ],
    )

    final = responses[-1]
    assert final.reasoning_content == "weighing optionsdeciding to call"


@pytest.mark.asyncio
async def test_gemini_stream_sends_conversation_header_per_request(monkeypatch):
    """Each streaming request carries its own conversation header."""
    provider = _gemini_stream_provider()
    configs: list[object] = []

    async def fake_stream():
        yield _gemini_stream_chunk(text="ok")

    async def generate_content_stream(**kwargs):
        return fake_stream()

    monkeypatch.setattr(
        provider.client.models, "generate_content_stream", generate_content_stream
    )

    async def fake_prepare_conversation(_payloads):
        return []

    async def fake_prepare_query_config(*args, **kwargs):
        configs.append((args, kwargs))
        return {}

    monkeypatch.setattr(provider, "_prepare_conversation", fake_prepare_conversation)
    monkeypatch.setattr(provider, "_prepare_query_config", fake_prepare_query_config)
    monkeypatch.setattr(provider, "_require_client", lambda: provider.client)
    monkeypatch.setattr(provider, "get_model", lambda: "gemini-3.7-flash")

    responses = [
        response
        async for response in provider._query_stream(
            payloads={
                "messages": [{"role": "user", "content": "hello"}],
                "model": "gemini-3.7-flash",
            },
            tools=None,
            conversation_id="conversation-1",
        )
    ]

    assert responses[-1].completion_text == "ok"
    assert configs[-1][1]["conversation_id"] == "conversation-1"


@pytest.mark.asyncio
async def test_gemini_handle_api_error_tolerates_key_outside_key_list(monkeypatch):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.chosen_api_key = "rotated-elsewhere"
    provider.provider_config = {}
    provider.set_key = lambda key: setattr(provider, "chosen_api_key", key)

    monkeypatch.setattr(gemini_source_module.random, "choice", lambda keys: keys[-1])
    monkeypatch.setattr(gemini_source_module.asyncio, "sleep", AsyncMock())

    should_retry = await provider._handle_api_error(
        APIError(429, {"message": "API key not valid"}),
        ["good-key"],
        "rotated-elsewhere",
    )

    assert should_retry is True
    assert provider.chosen_api_key == "good-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_gemini_thinking_usage_preserves_context_estimate(streaming, tmp_path):
    provider = _gemini_stream_provider()
    provider.provider_config = {"id": "test", "max_context_tokens": 100_000}
    provider.model_name = "gemini-2.5-flash"
    provider.api_keys = ["unused"]
    provider.chosen_api_key = provider.api_keys[0]
    response = google_types.GenerateContentResponse(
        candidates=[
            google_types.Candidate(
                content=google_types.ModelContent(
                    parts=[google_types.Part(text="Answer")]
                ),
                finish_reason="STOP",
            )
        ],
        usage_metadata=google_types.GenerateContentResponseUsageMetadata(
            prompt_token_count=78_000,
            candidates_token_count=2_000,
            thoughts_token_count=12_000,
        ),
    )

    async def stream():
        yield response.model_copy(update={"usage_metadata": None})
        yield google_types.GenerateContentResponse(
            usage_metadata=response.usage_metadata
        )

    query = AsyncMock(return_value=response)
    stream_query = AsyncMock(side_effect=lambda **kwargs: stream())
    provider.client.models.generate_content = query
    provider.client.models.generate_content_stream = stream_query
    provider._prepare_query_config = AsyncMock(return_value=None)
    conversation = Conversation(platform_id="test", user_id="test", cid="test")
    contexts = [
        {"role": "user", "content": "Previous question"},
        {"role": "assistant", "content": "Previous answer"},
    ]
    request = ProviderRequest(
        prompt="Question",
        contexts=contexts,
        conversation=conversation,
    )
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))
    options = {
        "provider": provider,
        "run_context": ContextWrapper(context=None),
        "tool_executor": SimpleNamespace(),
        "agent_hooks": BaseAgentRunHooks(),
        "streaming": streaming,
    }
    await runner.reset(request=request, **options)
    async for _ in runner.step_until_done(3):
        pass

    assert runner.stats.token_usage.total == 92_000
    assert conversation.token_usage == 80_000

    await runner.reset(
        request=ProviderRequest(
            prompt="Continue",
            contexts=contexts,
            conversation=conversation,
        ),
        **options,
    )
    async for _ in runner.step_until_done(3):
        pass
    # Requests are always streamed upstream, even for non-streaming output.
    last_call = stream_query.call_args
    sent_contents = last_call.kwargs["contents"]
    assert any(
        part.text == "Previous question"
        for content in sent_contents
        for part in content.parts
    )


@pytest.mark.asyncio
async def test_gemini_prepare_conversation_skips_undownloadable_images(monkeypatch):
    from astrbot.core.utils.io import DownloadFileHTTPError

    err = DownloadFileHTTPError("HTTP 400")
    resolver = AsyncMock(side_effect=[err, None, RuntimeError("boom")])
    monkeypatch.setattr(
        gemini_source_module, "resolve_media_ref_to_base64_data", resolver
    )
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    img = {"type": "image_url", "image_url": {"url": "https://example.com/a.jpg"}}
    contents = await provider._prepare_conversation(
        {
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "keep"}, img]},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": [img]},
            ]
        }
    )
    assert [p.text for p in contents[0].parts or []] == ["keep"]
    assert [p.text for p in contents[2].parts or []] == [" "]
    with pytest.raises(RuntimeError, match="boom"):
        await provider._prepare_conversation(
            {"messages": [{"role": "user", "content": [img]}]}
        )


@pytest.mark.parametrize(
    ("locale", "expected"),
    [("zh-CN", "这是图片"), ("en-US", "Here is the image.")],
)
def test_gemini_image_fallback_uses_configured_locale(locale, expected):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.astrbot_config_mgr = SimpleNamespace(
        default_conf={"platform_settings": {"locale": locale}},
        get_conf=lambda _umo: {"platform_settings": {"locale": locale}},
    )
    candidate = SimpleNamespace(
        content=SimpleNamespace(
            parts=[google_types.Part.from_bytes(data=b"img", mime_type="image/png")]
        ),
        finish_reason=google_types.FinishReason.STOP,
    )

    chain = provider._process_content_parts(
        candidate,
        LLMResponse(role="assistant"),
    )

    assert chain.chain[0].text == expected


def test_gemini_image_fallback_uses_active_session_locale():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.astrbot_config_mgr = SimpleNamespace(
        default_conf={"platform_settings": {"locale": "zh-CN"}},
        get_conf=lambda umo: {
            "platform_settings": {"locale": "en-US" if umo else "zh-CN"}
        },
    )
    candidate = SimpleNamespace(
        content=SimpleNamespace(
            parts=[google_types.Part.from_bytes(data=b"img", mime_type="image/png")]
        ),
        finish_reason=google_types.FinishReason.STOP,
    )
    event = SimpleNamespace(
        _execution_active=True,
        unified_msg_origin="napcat:FriendMessage:1",
    )
    token = current_message_event.set(event)
    try:
        chain = provider._process_content_parts(
            candidate,
            LLMResponse(role="assistant"),
        )
    finally:
        current_message_event.reset(token)

    assert chain.chain[0].text == "Here is the image."


@pytest.mark.asyncio
async def test_gemini_isolates_foreign_legacy_and_malformed_signatures():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    origin = provider.get_replay_origin()
    other_origin = provider.get_replay_origin(model="gemini-3.5-pro")
    contents = await provider._prepare_conversation(
        {
            "messages": [
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "think",
                            "think": "foreign",
                            "encrypted": "c2ln",
                            "replay_origin": other_origin,
                        },
                        {"type": "text", "text": "one"},
                    ],
                    "tool_calls": [
                        {
                            "id": "call_bad_b64",
                            "function": {"name": "lookup", "arguments": "{}"},
                            "extra_content": {
                                "google": {
                                    "replay_origin": origin,
                                    "thought_signature": "not-valid-base64!!!",
                                }
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_bad_b64", "content": "ok"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "think",
                            "think": "legacy",
                            "encrypted": "c2ln",
                        },
                        {"type": "text", "text": "two"},
                    ],
                    "tool_calls": [
                        {
                            "id": "call_foreign_server",
                            "function": {"name": "lookup", "arguments": "{}"},
                            "extra_content": {
                                "google": {
                                    "replay_origin": other_origin,
                                    "server_parts": [{"text": "foreign server"}],
                                    "thought_signature": "c2ln",
                                }
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_foreign_server",
                    "content": "ok",
                },
                {"role": "user", "content": "follow-up"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "think",
                            "think": "own",
                            "encrypted": "c2ln",
                            "replay_origin": origin,
                        },
                        {"type": "text", "text": "three"},
                    ],
                },
            ]
        }
    )

    first_parts = contents[1].parts
    assert first_parts is not None
    assert first_parts[0].text == "one"
    assert first_parts[0].thought_signature is None
    assert first_parts[1].function_call is not None
    assert first_parts[1].thought_signature is None

    second_parts = contents[3].parts
    assert second_parts is not None
    assert [p.text for p in second_parts if p.text] == ["two"]
    assert all(p.thought_signature is None for p in second_parts)

    third_parts = contents[5].parts
    assert third_parts is not None
    assert third_parts[0].thought_signature == b"sig"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "expect_bypass"),
    [
        ("gemini-3.8-flash", True),
        ("gemini-2.5-pro", False),
    ],
)
async def test_gemini_bypass_sentinel_applies_only_to_active_gemini_3_first_call(
    model, expect_bypass
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.model_name = model
    contents = await provider._prepare_conversation(
        {
            "model": model,
            "messages": [
                {"role": "user", "content": "turn 1"},
                {
                    "role": "assistant",
                    "content": [],
                    "tool_calls": [
                        {"id": "old_call", "function": {"name": "a", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "old_call", "content": "r0"},
                {"role": "user", "content": "turn 2"},
                {
                    "role": "assistant",
                    "content": [],
                    "tool_calls": [
                        {"id": "c1", "function": {"name": "a", "arguments": "{}"}},
                        {"id": "c2", "function": {"name": "b", "arguments": "{}"}},
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "r1"},
                {"role": "tool", "tool_call_id": "c2", "content": "r2"},
            ],
        }
    )

    assert contents[1].parts[0].thought_signature is None
    active_parts = contents[3].parts
    assert active_parts is not None
    expected_first = b"skip_thought_signature_validator" if expect_bypass else None
    assert active_parts[0].function_call is not None
    assert active_parts[0].thought_signature == expected_first
    assert active_parts[1].function_call is not None
    assert active_parts[1].thought_signature is None


@pytest.mark.asyncio
async def test_gemini_stream_server_parts_only_stamps_replay_origin(monkeypatch):
    provider = _gemini_stream_provider()
    server_part = google_types.Part(
        executable_code=google_types.ExecutableCode(
            language=google_types.Language.PYTHON, code="print(1)"
        )
    )
    fc_part = google_types.Part(
        function_call=google_types.FunctionCall(id="fc_1", name="run", args={})
    )
    responses = await _drain_gemini_stream(
        provider,
        monkeypatch,
        [
            _gemini_stream_chunk(parts=[server_part]),
            _gemini_stream_chunk(parts=[fc_part]),
        ],
    )

    final = responses[-1]
    google_extra = final.tools_call_extra_content["fc_1"]["google"]
    assert google_extra["replay_origin"] == provider.get_replay_origin(
        model="gemini-3.7-flash"
    )
    assert google_extra["server_parts"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "continuation_content",
    [
        [
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/png;base64,AAAA",
                    "tool_result_index": 0,
                },
            }
        ],
        [
            {"type": "text", "text": "[Image from tool 'capture', path='a.png']"},
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/png;base64,AAAA",
                    "tool_result_index": 0,
                },
            },
        ],
    ],
)
async def test_gemini_tool_image_continuation_keeps_bypass_sentinel_on_active_call(
    continuation_content,
):
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.model_name = "gemini-3.5-flash"
    contents = await provider._prepare_conversation(
        {
            "model": "gemini-3.5-flash",
            "messages": [
                {"role": "user", "content": "capture screen"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_img",
                            "function": {"name": "capture_screen", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_img", "content": "captured"},
                {
                    "role": "user",
                    "content": continuation_content,
                },
            ],
        }
    )

    active_parts = contents[1].parts
    assert active_parts is not None
    assert active_parts[0].function_call is not None
    assert active_parts[0].thought_signature == b"skip_thought_signature_validator"


@pytest.mark.asyncio
async def test_gemini_image_modal_disables_streaming_request_and_routes_via_runner(
    tmp_path,
):
    provider = _gemini_stream_provider()
    provider.provider_config = {}
    assert provider.supports_streaming_request() is True
    provider.provider_config = {"gm_resp_image_modal": True}
    assert provider.supports_streaming_request() is False

    with pytest.raises(NotImplementedError):
        async for _ in provider.text_chat_stream(prompt="draw"):
            pass

    expected = LLMResponse(role="assistant", completion_text="image answer")
    provider.text_chat = AsyncMock(return_value=expected)
    provider.assemble_context = AsyncMock(
        return_value={"role": "user", "content": "draw"}
    )
    provider._ensure_message_to_dicts = lambda contexts: list(contexts)
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))
    await runner.reset(
        provider=provider,
        request=ProviderRequest(prompt="draw"),
        run_context=ContextWrapper(context=None),
        tool_executor=SimpleNamespace(),
        agent_hooks=BaseAgentRunHooks(),
        streaming=True,
    )
    async for _ in runner.step_until_done(2):
        pass

    provider.text_chat.assert_awaited_once()
    assert runner.final_llm_resp is expected


@pytest.mark.asyncio
async def test_gemini_image_modal_ignores_downstream_streaming_response():
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {"gm_resp_image_modal": True}
    provider.provider_settings = {"streaming_response": True}
    provider.safety_settings = []
    provider.get_model = lambda: "gemini-3.8-flash"

    non_stream_config = await provider._prepare_query_config(
        {"model": "gemini-3.8-flash"},
        modalities=["TEXT", "IMAGE"],
        streaming=False,
    )

    assert non_stream_config.response_modalities == ["TEXT", "IMAGE"]
    with pytest.raises(ValueError, match="IMAGE"):
        await provider._prepare_query_config(
            {"model": "gemini-3.8-flash"},
            modalities=["TEXT", "IMAGE"],
            streaming=True,
        )


@pytest.mark.asyncio
async def test_gemini_content_filter_error_is_terminal_and_not_retried():
    from astrbot.core.exceptions import LLMContentFilteredError

    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.api_keys = ["key-a"]
    provider.chosen_api_key = provider.api_keys[0]
    provider.client = SimpleNamespace()
    provider.get_model = lambda: "gemini-test"
    provider.assemble_context = AsyncMock(
        return_value={"role": "user", "content": "prompt"}
    )
    provider._ensure_message_to_dicts = lambda contexts: list(contexts)
    provider._handle_api_error = AsyncMock(return_value=True)
    query_calls = 0

    async def fake_query(
        payloads,
        func_tool,
        *,
        request_max_retries=None,
        conversation_id=None,
        client=None,
    ):
        nonlocal query_calls
        query_calls += 1
        raise LLMContentFilteredError("Gemini blocked the prompt under policy.")

    provider._query = fake_query

    with pytest.raises(LLMContentFilteredError):
        await provider.text_chat(prompt="hello", contexts=[])

    assert query_calls == 1
    provider._handle_api_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_gemini_empty_candidates_without_block_reason_is_transient():
    from astrbot.core.exceptions import LLMTransientError

    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.model_name = "gemini-test"
    provider.provider_config = {}
    provider.provider_settings = {}
    provider._prepare_query_config = AsyncMock(return_value="config")
    provider._prepare_conversation = AsyncMock(return_value=[])

    class _EmptyModels:
        async def generate_content(self, **kwargs):
            return SimpleNamespace(
                candidates=[], prompt_feedback=None, usage_metadata=None
            )

    client = SimpleNamespace(models=_EmptyModels())
    provider.get_replay_origin = lambda **_kwargs: None

    with pytest.raises(LLMTransientError):
        await provider._query(
            {"model": "gemini-test", "messages": []},
            None,
            client=client,
            request_max_retries=1,
        )


@pytest.mark.asyncio
async def test_gemini_candidates_with_prompt_feedback_block_is_content_filtered():
    from astrbot.core.exceptions import LLMContentFilteredError

    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.model_name = "gemini-test"
    provider.provider_config = {}
    provider.provider_settings = {}
    provider._prepare_query_config = AsyncMock(return_value="config")
    provider._prepare_conversation = AsyncMock(return_value=[])
    provider.get_replay_origin = lambda **_kwargs: None

    class _BlockedModels:
        async def generate_content(self, **kwargs):
            return SimpleNamespace(
                candidates=[],
                prompt_feedback=SimpleNamespace(block_reason="PROHIBITED_CONTENT"),
                usage_metadata=None,
            )

    client = SimpleNamespace(models=_BlockedModels())

    with pytest.raises(LLMContentFilteredError):
        await provider._query(
            {"model": "gemini-test", "messages": []},
            None,
            client=client,
            request_max_retries=1,
        )
