"""Native structured-output capability and request mapping tests."""

import copy
from collections.abc import Mapping
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.llm_types import LLMResponse
from astrbot.core.exceptions import UnsupportedStructuredOutputError
from astrbot.core.provider.entities import StructuredOutputSpec
from astrbot.core.provider.provider import Provider
from astrbot.core.provider.sources.anthropic_source import ProviderAnthropic
from astrbot.core.provider.sources.gemini_source import ProviderGoogleGenAI
from astrbot.core.provider.sources.openai_chat_completions_source import (
    ProviderOpenAIChatCompletions,
)
from astrbot.core.provider.sources.openai_responses_source import (
    ProviderOpenAIResponses,
)
from astrbot.core.provider.structured_output import (
    ensure_native_structured_output,
    gemini_response_schema_fields,
    openai_chat_response_format,
    openai_responses_text_format,
)

_SPEC = StructuredOutputSpec(
    name="answer",
    schema={
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
    },
    strict=True,
)


def test_structured_output_spec_is_immutable() -> None:
    with pytest.raises(AttributeError):
        _SPEC.name = "other"  # type: ignore[misc]


def test_openai_chat_response_format_maps_spec() -> None:
    assert openai_chat_response_format(_SPEC) == {
        "type": "json_schema",
        "json_schema": {
            "name": "answer",
            "schema": dict(_SPEC.schema),
            "strict": True,
        },
    }


def test_openai_responses_text_format_maps_spec() -> None:
    assert openai_responses_text_format(_SPEC) == {
        "format": {
            "type": "json_schema",
            "name": "answer",
            "schema": dict(_SPEC.schema),
            "strict": True,
        }
    }


def test_gemini_response_schema_fields_map_spec() -> None:
    assert gemini_response_schema_fields(_SPEC) == {
        "response_mime_type": "application/json",
        "response_json_schema": dict(_SPEC.schema),
    }


def test_structured_output_mapping_returns_copies() -> None:
    schema = _SPEC.schema
    assert isinstance(schema, Mapping)
    mapped = openai_chat_response_format(_SPEC)
    mapped["json_schema"]["schema"]["type"] = "array"
    assert _SPEC.schema["type"] == "object"


def test_ensure_native_structured_output_noop_without_spec() -> None:
    ensure_native_structured_output(SimpleNamespace(), None)


def test_ensure_native_structured_output_accepts_declared_capability() -> None:
    ensure_native_structured_output(
        SimpleNamespace(supports_native_structured_output=lambda: True), _SPEC
    )


def test_ensure_native_structured_output_rejects_unsupported_provider() -> None:
    with pytest.raises(UnsupportedStructuredOutputError, match="does not support"):
        ensure_native_structured_output(
            SimpleNamespace(supports_native_structured_output=lambda: False), _SPEC
        )


def test_provider_capability_defaults_and_declarations() -> None:
    class _MinimalProvider(Provider):
        async def text_chat(self, **kwargs):  # pragma: no cover - capability only
            raise NotImplementedError

        def get_current_key(self) -> str:  # pragma: no cover - capability only
            return ""

        def set_key(self, key: str) -> None:  # pragma: no cover - capability only
            pass

        async def get_models(self) -> list[str]:  # pragma: no cover - capability only
            return []

    assert _MinimalProvider({}, {}).supports_native_structured_output() is False
    assert (
        ProviderAnthropic.supports_native_structured_output
        is Provider.supports_native_structured_output
    )
    for cls in (
        ProviderOpenAIChatCompletions,
        ProviderOpenAIResponses,
        ProviderGoogleGenAI,
    ):
        assert cls.supports_native_structured_output(SimpleNamespace()) is True


@pytest.mark.asyncio
async def test_openai_chat_text_chat_maps_response_format() -> None:
    provider = ProviderOpenAIChatCompletions.__new__(ProviderOpenAIChatCompletions)
    provider.provider_config = {"id": "chat", "model": "gpt-4o-mini"}
    provider.api_keys = ["k"]
    provider.chosen_api_key = "k"
    provider._prepare_chat_payload = AsyncMock(
        return_value=({"model": "gpt-4o-mini", "messages": []}, [])
    )
    seen_payloads: list[dict] = []

    async def fake_query(payloads, func_tool, **kwargs):
        seen_payloads.append(copy.deepcopy(payloads))
        return LLMResponse(role="assistant", completion_text="ok")

    provider._query = fake_query

    response = await provider.text_chat(prompt="hi", response_format=_SPEC)

    assert response.role == "assistant"
    assert seen_payloads == [
        {
            "model": "gpt-4o-mini",
            "messages": [],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "answer",
                    "schema": dict(_SPEC.schema),
                    "strict": True,
                },
            },
        }
    ]


@pytest.mark.asyncio
async def test_openai_chat_text_chat_without_spec_keeps_payload() -> None:
    provider = ProviderOpenAIChatCompletions.__new__(ProviderOpenAIChatCompletions)
    provider.provider_config = {"id": "chat", "model": "gpt-4o-mini"}
    provider.api_keys = ["k"]
    provider.chosen_api_key = "k"
    provider._prepare_chat_payload = AsyncMock(
        return_value=({"model": "gpt-4o-mini", "messages": []}, [])
    )
    seen_payloads: list[dict] = []

    async def fake_query(payloads, func_tool, **kwargs):
        seen_payloads.append(copy.deepcopy(payloads))
        return LLMResponse(role="assistant", completion_text="ok")

    provider._query = fake_query

    await provider.text_chat(prompt="hi")

    assert "response_format" not in seen_payloads[0]


@pytest.mark.asyncio
async def test_anthropic_text_chat_rejects_structured_output() -> None:
    provider = ProviderAnthropic.__new__(ProviderAnthropic)
    with pytest.raises(UnsupportedStructuredOutputError, match="does not support"):
        await provider.text_chat(prompt="hi", response_format=_SPEC)


@pytest.mark.asyncio
async def test_gemini_prepare_query_config_maps_structured_output() -> None:
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    provider.provider_config = {}
    provider.provider_settings = {}
    provider.safety_settings = []
    provider.get_model = lambda: "gemini-test"

    config = await provider._prepare_query_config(
        {
            "model": "gemini-test",
            "structured_output": gemini_response_schema_fields(_SPEC),
        }
    )

    assert config.response_mime_type == "application/json"
    assert config.response_json_schema == dict(_SPEC.schema)


@pytest.mark.asyncio
async def test_gemini_text_chat_rejects_unsupported_when_flag_false(
    monkeypatch,
) -> None:
    provider = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    monkeypatch.setattr(
        ProviderGoogleGenAI, "supports_native_structured_output", lambda self: False
    )
    with pytest.raises(UnsupportedStructuredOutputError):
        await provider.text_chat(prompt="hi", response_format=_SPEC)
