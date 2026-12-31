"""Native structured-output capability checks and protocol mappings."""

from __future__ import annotations

from typing import Any

from astrbot.core.exceptions import UnsupportedStructuredOutputError
from astrbot.core.provider.entities import StructuredOutputSpec


def ensure_native_structured_output(
    provider: Any,
    response_format: StructuredOutputSpec | None,
) -> None:
    """Reject a structured-output request the provider cannot map natively.

    Args:
        provider: Provider instance handling the chat request.
        response_format: Requested structured-output contract, if any.

    Raises:
        UnsupportedStructuredOutputError: The provider does not declare native
            structured-output support.
    """
    if response_format is None:
        return
    supports = getattr(provider, "supports_native_structured_output", None)
    if callable(supports) and supports() is True:
        return
    raise UnsupportedStructuredOutputError(
        f"{type(provider).__name__} does not support native structured output; "
        "omit response_format and enforce the schema through the prompt instead."
    )


def openai_chat_response_format(spec: StructuredOutputSpec) -> dict[str, Any]:
    """Map a spec to the OpenAI Chat Completions ``response_format`` field."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": spec.name,
            "schema": dict(spec.schema),
            "strict": spec.strict,
        },
    }


def openai_responses_text_format(spec: StructuredOutputSpec) -> dict[str, Any]:
    """Map a spec to the OpenAI Responses ``text.format`` field."""
    return {
        "format": {
            "type": "json_schema",
            "name": spec.name,
            "schema": dict(spec.schema),
            "strict": spec.strict,
        }
    }


def gemini_response_schema_fields(spec: StructuredOutputSpec) -> dict[str, Any]:
    """Map a spec to Gemini generation config fields for JSON schema output."""
    return {
        "response_mime_type": "application/json",
        "response_json_schema": dict(spec.schema),
    }
