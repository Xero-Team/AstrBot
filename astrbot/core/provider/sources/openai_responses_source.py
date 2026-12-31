"""OpenAI Responses API provider.

The Responses and Chat Completions protocols deliberately remain separate in
this module.  In particular, Responses uses input/output items rather than
Chat Completions messages and has a distinct streaming event protocol.
"""

import asyncio
import copy
import hashlib
import json
import random
import re
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from openai import AsyncAzureOpenAI, AsyncOpenAI
from openai.types.responses.response import Response

from astrbot import logger
from astrbot.core.agent.history_sanitizer import IMAGE_HISTORY_PLACEHOLDER
from astrbot.core.agent.llm_types import (
    LLMCitation,
    LLMResponse,
    LLMSource,
    TokenUsage,
    ToolCallsResult,
    parse_tool_call_arguments,
)
from astrbot.core.agent.message import ContentPart, Message, ProviderMessageState
from astrbot.core.agent.tool import ToolSet
from astrbot.core.exceptions import (
    LLMContentFilteredError,
    ProviderResponseError,
    ToolCallArgumentError,
)
from astrbot.core.platform.current_event import current_message_event
from astrbot.core.provider.entities import StructuredOutputSpec
from astrbot.core.provider.provider import Provider
from astrbot.core.provider.structured_output import (
    ensure_native_structured_output,
    openai_responses_text_format,
)
from astrbot.core.utils.media_utils import resolve_media_ref_to_base64_data
from astrbot.core.utils.network_utils import create_proxy_client

from ..register import register_provider_adapter
from .chat_request import ChatAttempt, chat_request
from .openai_chat_completions_source import ProviderOpenAIChatCompletions
from .request_extra_headers import extra_headers_kwargs
from .request_retry import retry_provider_request


def _value(item: Any, name: str, default: Any = None) -> Any:
    return (
        item.get(name, default)
        if isinstance(item, dict)
        else getattr(item, name, default)
    )


@dataclass(slots=True)
class _ResponsesStreamState:
    """Mutable state accumulated while consuming a Responses stream."""

    final: Response | None = None
    response_id: str | None = None
    last_sequence_number: int | None = None
    function_deltas: dict[str, dict[str, str]] = field(default_factory=dict)
    function_item_ids: dict[str, str] = field(default_factory=dict)


def _merge_responses_stream_event(
    state: _ResponsesStreamState,
    event: Any,
) -> list[LLMResponse]:
    """Merge one Responses event and return its visible streaming deltas."""
    sequence_number = _value(event, "sequence_number")
    if isinstance(sequence_number, int):
        state.last_sequence_number = sequence_number
    event_type = _value(event, "type", "")
    event_response = _value(event, "response")
    if event_response is not None:
        state.response_id = _value(event_response, "id", state.response_id)
    if event_response_id := _value(event, "response_id"):
        if isinstance(event_response_id, str):
            state.response_id = event_response_id

    if event_type == "response.output_item.added":
        item = _value(event, "item", {})
        if _value(item, "type") == "function_call":
            item_id = _value(item, "id")
            call_id = _value(item, "call_id") or item_id
            if isinstance(call_id, str):
                state.function_deltas.setdefault(
                    call_id,
                    {"name": _value(item, "name", ""), "arguments": ""},
                )
                if isinstance(item_id, str):
                    state.function_item_ids[item_id] = call_id
        return []
    if event_type == "response.output_text.delta":
        return [
            LLMResponse(
                "assistant",
                completion_text=_value(event, "delta", ""),
                is_chunk=True,
            )
        ]
    if event_type == "response.refusal.delta":
        delta = _value(event, "delta", "")
        return [
            LLMResponse(
                "assistant", completion_text=delta, is_chunk=True, refusal=delta
            )
        ]
    if event_type == "response.function_call_arguments.delta":
        item_id = _value(event, "item_id")
        call_id = (
            state.function_item_ids.get(item_id) if isinstance(item_id, str) else None
        ) or _value(event, "call_id")
        if not isinstance(call_id, str):
            call_id = str(_value(event, "output_index", "0"))
        delta = _value(event, "delta", "")
        state.function_deltas.setdefault(call_id, {"name": "", "arguments": ""})[
            "arguments"
        ] += delta
        return [
            LLMResponse(
                "tool",
                is_chunk=True,
                tools_call_ids=[call_id],
                tools_call_name=[state.function_deltas[call_id]["name"]],
                tools_call_extra_content={call_id: {"arguments_delta": delta}},
            )
        ]
    if event_type == "response.function_call_arguments.done":
        item_id = _value(event, "item_id")
        call_id = (
            state.function_item_ids.get(item_id) if isinstance(item_id, str) else None
        )
        if not isinstance(call_id, str):
            call_id = str(_value(event, "output_index", "0"))
        state.function_deltas[call_id] = {
            "name": _value(event, "name", ""),
            "arguments": _value(event, "arguments", ""),
        }
        return []
    if event_type == "response.output_item.done":
        item = _value(event, "item", {})
        if _value(item, "type") == "function_call":
            item_id = _value(item, "id")
            call_id = _value(item, "call_id") or item_id
            if isinstance(call_id, str):
                if isinstance(item_id, str):
                    state.function_item_ids[item_id] = call_id
                state.function_deltas[call_id] = {
                    "name": _value(item, "name", ""),
                    "arguments": _value(item, "arguments", ""),
                }
        return []
    if "reasoning" in event_type and event_type.endswith(".delta"):
        return [
            LLMResponse(
                "assistant",
                reasoning_content=_value(event, "delta", ""),
                is_chunk=True,
            )
        ]
    if event_type in {"response.completed", "response.incomplete", "response.failed"}:
        state.final = event_response
        return []
    if event_type == "error":
        raise ProviderResponseError(
            f"OpenAI Responses stream event {event_type}: "
            f"{_value(event, 'error') or _value(event, 'response')}"
        )
    return []


@register_provider_adapter("openai_responses", "OpenAI Responses API Provider Adapter")
class ProviderOpenAIResponses(Provider):
    """Provider for the public OpenAI Responses API."""

    _REJECTION = re.compile(
        r"unsupported|not\s+supported|does\s+not\s+support|unknown|unrecognized|"
        r"unexpected|extra|disallowed|forbidden|not\s+allowed|not\s+permitted",
        re.IGNORECASE,
    )
    # Match the parameter name in prose, excluding fields in echoed request bodies.
    _KEY_NAME = r"['\"`]?prompt_cache_key['\"`]?(?![a-z0-9_]|['\"`]?\s*:)"
    _UNSUPPORTED_CACHE_KEY = re.compile(
        rf"(?:{_REJECTION.pattern})(?:[:\s]+[a-z_]+){{0,4}}[:\s]+{_KEY_NAME}"
        rf"|(?<![a-z0-9_]){_KEY_NAME}(?:[:\s]+[a-z_]+){{0,4}}\s+(?:{_REJECTION.pattern})",
        re.IGNORECASE,
    )

    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        super().__init__(provider_config, provider_settings)
        self.api_keys = list(self.get_keys())
        self.chosen_api_key = self.api_keys[0] if self.api_keys else ""
        self.timeout = int(provider_config.get("timeout", 120))
        self.custom_headers = self.request_headers
        client_options = {
            "api_key": self.chosen_api_key,
            "default_headers": self.custom_headers,
            "timeout": self.timeout,
            "max_retries": 0,
            "http_client": create_proxy_client(
                "OpenAI Responses",
                provider_config,
            ),
        }
        api_base = provider_config.get("api_base")
        if provider_config.get("api_version"):
            if isinstance(api_base, str) and api_base:
                self.client = AsyncAzureOpenAI(
                    api_version=provider_config["api_version"],
                    base_url=api_base,
                    **client_options,
                )
            else:
                self.client = AsyncAzureOpenAI(
                    api_version=provider_config["api_version"],
                    **client_options,
                )
        else:
            self.client = AsyncOpenAI(
                base_url=api_base if isinstance(api_base, str) and api_base else None,
                **client_options,
            )
        self.set_model(provider_config.get("model", "unknown"))
        self._unsupported_cache_key_models: set[str] = set()
        self._validate_config()

    def _request_extra_headers(self) -> dict[str, str] | None:
        return None

    def _request_extra_headers_kwargs(
        self, conversation_id: str | None = None
    ) -> dict[str, Any]:
        return extra_headers_kwargs(self._request_extra_headers(), conversation_id)

    def _validate_config(self) -> None:
        mode = self.provider_config.get("responses_state_mode", "stateless")
        if mode not in {"stateless", "previous_response_id", "conversation"}:
            raise ValueError(
                "responses_state_mode must be stateless, previous_response_id, or conversation"
            )
        if mode != "stateless" and not self.provider_config.get("store", False):
            raise ValueError("Stored Responses state modes require store=true")
        if self.provider_config.get("responses_background") and mode == "stateless":
            raise ValueError("Responses background mode requires a stored state mode")
        if self.provider_config.get(
            "responses_background"
        ) and not self.provider_config.get("store", False):
            raise ValueError("Responses background mode requires store=true")
        for name, default in (
            ("responses_background_poll_interval", 1),
            ("responses_background_timeout", 600),
        ):
            try:
                value = float(self.provider_config.get(name, default))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{name} must be a positive number") from exc
            if value <= 0:
                raise ValueError(f"{name} must be greater than zero")
        web = self.provider_config.get("web_search", {})
        if isinstance(web, dict):
            allowed = web.get("allowed_domains", []) or []
            if not isinstance(allowed, list):
                raise ValueError("web search allowed_domains must be a list")
            if len(allowed) > 100:
                raise ValueError("web search supports at most 100 allowed domains")
            for domain in allowed:
                if not isinstance(domain, str) or "://" in domain or "/" in domain:
                    raise ValueError("web search domains must be bare domains")
            if web.get("search_context_size") not in {None, "low", "medium", "high"}:
                raise ValueError(
                    "web_search.search_context_size must be low, medium, or high"
                )

    def _client_for(self, key: str):
        return self.client.with_options(api_key=key)

    def get_current_key(self) -> str:
        return self.chosen_api_key

    def set_key(self, key: str) -> None:
        self.chosen_api_key = str(key)

    async def get_models(self) -> list[str]:
        models = await retry_provider_request(
            "OpenAI Responses",
            lambda: self._client_for(self.chosen_api_key).models.list(
                **self._request_extra_headers_kwargs(),
            ),
        )
        return sorted(model.id for model in models.data)

    async def terminate(self) -> None:
        await self.client.close()

    def _get_replay_endpoint(self) -> str:
        """Return the effective Responses endpoint URL for replay origin scoping."""
        client = getattr(self, "client", None)
        base_url = getattr(client, "base_url", None) if client is not None else None
        if base_url:
            return str(base_url)
        return str(
            (getattr(self, "provider_config", None) or {}).get("api_base")
            or "https://api.openai.com/v1"
        )

    def _matching_state(
        self,
        message: dict,
        model: str,
        *,
        replay_origin: str | None = None,
    ) -> ProviderMessageState | None:
        state = message.get("provider_state")
        if isinstance(state, dict):
            state = ProviderMessageState.model_validate(state)
        if not isinstance(state, ProviderMessageState):
            return None
        expected_origin = replay_origin or self.get_replay_origin(model=model)
        if (
            state.provider_type != "openai_responses"
            or state.provider_id != str(self.provider_config.get("id", ""))
            or state.model != model
            or state.data.get("replay_origin") != expected_origin
        ):
            return None
        return state

    @staticmethod
    def _fingerprint(messages: list[dict]) -> str:
        public_messages = [
            {key: value for key, value in message.items() if key != "provider_state"}
            for message in messages
        ]
        return hashlib.sha256(
            json.dumps(public_messages, sort_keys=True, default=str).encode()
        ).hexdigest()

    @staticmethod
    def _output_item_for_input(item: Any) -> dict[str, Any]:
        """Convert a returned Responses item into an item safe to send as input."""

        def to_plain_value(value: Any) -> Any:
            if hasattr(value, "model_dump"):
                value = value.model_dump(exclude_none=True)
            elif not isinstance(value, (dict, list, tuple)) and hasattr(
                value, "__dict__"
            ):
                value = vars(value)
            if isinstance(value, dict):
                return {key: to_plain_value(item) for key, item in value.items()}
            if isinstance(value, (list, tuple)):
                return [to_plain_value(item) for item in value]
            return copy.deepcopy(value)

        item = to_plain_value(item)
        if not isinstance(item, dict):
            raise ProviderResponseError(
                "OpenAI Responses returned a non-object output item"
            )
        # `status` is populated by the API on output items. It is not part of
        # the portable input contract and several OpenAI-compatible endpoints
        # reject it when manual context is replayed.
        item.pop("status", None)
        return item

    async def _content(self, content: Any, role: str) -> list[dict]:
        text_type = "output_text" if role == "assistant" else "input_text"
        if isinstance(content, str):
            return [{"type": text_type, "text": content}]
        parts: list[dict] = []
        for part in content or []:
            if not isinstance(part, dict):
                part = part.model_dump_for_context()
            kind = part.get("type")
            if kind == "text":
                parts.append({"type": text_type, "text": part.get("text", "")})
            elif kind == "image_url":
                url = _value(part.get("image_url"), "url")
                if not isinstance(url, str):
                    raise ProviderResponseError("Responses image part is missing a URL")
                if url == IMAGE_HISTORY_PLACEHOLDER:
                    parts.append({"type": text_type, "text": url})
                    continue
                if not url.startswith(("http://", "https://", "data:")):
                    data = await resolve_media_ref_to_base64_data(
                        url, media_type="image", strict=True
                    )
                    if data is None:
                        raise ProviderResponseError(
                            "Unable to resolve image for Responses API"
                        )
                    url = data.to_data_url()
                image = {"type": "input_image", "image_url": url}
                detail = _value(part.get("image_url"), "detail")
                if detail:
                    image["detail"] = detail
                parts.append(image)
            elif kind == "audio_url":
                raise ProviderResponseError(
                    "OpenAI Responses audio input is not supported by this provider"
                )
            elif kind == "think":
                continue
            else:
                raise ProviderResponseError(
                    f"Unsupported Responses input content type: {kind}"
                )
        return parts

    def _build_history(
        self,
        contexts: list[Message] | list[dict] | None,
        prompt: str | None,
        image_urls: list[str] | None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None,
        extra_user_content_parts: list[ContentPart] | None = None,
    ) -> list[dict]:
        messages = [
            message.model_dump() if isinstance(message, Message) else dict(message)
            for message in contexts or []
        ]
        if (
            prompt is not None
            or image_urls
            or (extra_user_content_parts and not messages)
        ):
            content: list[dict] = [{"type": "text", "text": prompt or "[Image]"}]
            if not prompt and not image_urls:
                content[0]["text"] = " "
            for part in extra_user_content_parts or []:
                if isinstance(part, dict):
                    content.append(copy.deepcopy(part))
                else:
                    content.append(part.model_dump_for_context())
            content.extend(
                {"type": "image_url", "image_url": {"url": url}}
                for url in image_urls or []
            )
            messages.append({"role": "user", "content": content})
        if tool_calls_result:
            results = (
                [tool_calls_result]
                if isinstance(tool_calls_result, ToolCallsResult)
                else tool_calls_result
            )
            for result in results:
                messages.extend(result.to_messages())

        return messages

    async def _input_items(
        self,
        contexts: list[Message] | list[dict] | None,
        prompt: str | None,
        image_urls: list[str] | None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None,
        model: str,
        extra_user_content_parts: list[ContentPart] | None = None,
        *,
        replay_origin: str | None = None,
    ) -> tuple[list[dict], str]:
        return await self._input_items_from_history(
            self._build_history(
                contexts,
                prompt,
                image_urls,
                tool_calls_result,
                extra_user_content_parts,
            ),
            model,
            replay_origin=replay_origin,
        )

    @staticmethod
    def _sanitize_history(
        messages: list[dict],
    ) -> tuple[list[dict], dict[int, int]]:
        """Sanitize a copy of chat history and map original message indexes.

        Args:
            messages: Chat-format messages to sanitize.

        Returns:
            A tuple of sanitized messages and a mapping from each surviving
            message's original index to its index in the sanitized list.
        """
        sanitized_messages: list[dict] = []
        original_index_by_id: dict[int, int] = {}
        for index, message in enumerate(messages):
            copied = dict(message)
            original_index_by_id[id(copied)] = index
            sanitized_messages.append(copied)
        payload: dict[str, Any] = {"messages": sanitized_messages}
        ProviderOpenAIChatCompletions._sanitize_assistant_messages(payload)
        sanitized: list[dict] = payload["messages"]
        sanitized_index_by_original: dict[int, int] = {}
        for sanitized_index, message in enumerate(sanitized):
            original_index = original_index_by_id.get(id(message))
            if original_index is not None:
                sanitized_index_by_original[original_index] = sanitized_index
        return sanitized, sanitized_index_by_original

    @staticmethod
    def _state_output_items(
        output_items: list[dict],
        tool_calls: list[Any],
    ) -> list[dict]:
        """Align replayed state function calls with sanitized assistant calls.

        Args:
            output_items: Converted items stored in provider state.
            tool_calls: Sanitized assistant tool calls for the same message.

        Returns:
            Output items whose function_call entries match the sanitized calls.
        """
        normalized_calls: list[dict[str, Any]] = []
        for call in tool_calls:
            if hasattr(call, "model_dump"):
                call = call.model_dump()
            if not isinstance(call, dict):
                continue
            function = call.get("function")
            if not isinstance(function, dict):
                function = {}
            normalized_calls.append(
                {
                    "call_id": call.get("id"),
                    "name": function.get("name"),
                    "arguments": function.get("arguments", "{}"),
                }
            )
        original_call_indexes = [
            index
            for index, item in enumerate(output_items)
            if item.get("type") == "function_call"
        ]
        used_indexes: set[int] = set()
        reconciled_calls: list[dict[str, Any]] = []
        for call in normalized_calls:
            matched_index: int | None = None
            for index in original_call_indexes:
                if index in used_indexes:
                    continue
                if (
                    call["call_id"]
                    and output_items[index].get("call_id") == call["call_id"]
                ):
                    matched_index = index
                    break
            if matched_index is None:
                for index in original_call_indexes:
                    if index in used_indexes:
                        continue
                    item = output_items[index]
                    if item.get("name") == call["name"] and (
                        item.get("arguments") or "{}"
                    ) == (call["arguments"] or "{}"):
                        matched_index = index
                        break
            if matched_index is None:
                reconciled_calls.append(
                    {
                        "type": "function_call",
                        "call_id": call["call_id"],
                        "name": call["name"],
                        "arguments": call["arguments"] or "{}",
                    }
                )
                continue
            used_indexes.add(matched_index)
            matched_item = copy.deepcopy(output_items[matched_index])
            matched_item["call_id"] = call["call_id"]
            reconciled_calls.append(matched_item)
        result: list[dict] = []
        call_cursor = 0
        for item in output_items:
            if item.get("type") != "function_call":
                result.append(item)
                continue
            if call_cursor < len(reconciled_calls):
                result.append(reconciled_calls[call_cursor])
                call_cursor += 1
        result.extend(reconciled_calls[call_cursor:])
        return result

    @staticmethod
    def _matching_state_call_ids(
        original_message: dict,
        sanitized_message: dict,
        state: ProviderMessageState,
    ) -> dict[str, str] | None:
        """Map sanitized matching-message call IDs back to stored state IDs.

        Args:
            original_message: Matching history message before sanitization.
            sanitized_message: Matching history message after sanitization.
            state: Provider state attached to the matching message.

        Returns:
            A mapping from sanitized call ID to stored state call ID, or
            ``None`` when the sanitized message no longer matches the state.
        """

        def normalized_calls(message: dict) -> list[dict[str, Any]] | None:
            calls: list[dict[str, Any]] = []
            for call in message.get("tool_calls") or []:
                if hasattr(call, "model_dump"):
                    call = call.model_dump()
                if not isinstance(call, dict):
                    return None
                function = call.get("function")
                if not isinstance(function, dict):
                    function = {}
                call_id = call.get("id")
                if not isinstance(call_id, str) or not call_id:
                    return None
                calls.append(
                    {
                        "id": call_id,
                        "name": function.get("name"),
                        "arguments": function.get("arguments") or "{}",
                    }
                )
            return calls

        original_calls = normalized_calls(original_message)
        sanitized_calls = normalized_calls(sanitized_message)
        if original_calls is None or sanitized_calls is None:
            return None
        original_counts = Counter(call["id"] for call in original_calls)
        if any(count > 1 for count in original_counts.values()):
            return None
        if len(original_calls) != len(sanitized_calls):
            return None
        output_items = state.data.get("output_items")
        if isinstance(output_items, list):
            stored_calls: dict[str, dict[str, Any]] = {}
            for item in output_items:
                if not isinstance(item, dict) or item.get("type") != "function_call":
                    continue
                call_id = item.get("call_id")
                if not isinstance(call_id, str) or not call_id:
                    return None
                if call_id in stored_calls:
                    return None
                stored_calls[call_id] = item
            if stored_calls:
                if len(stored_calls) != len(original_calls):
                    return None
                if set(stored_calls) != {call["id"] for call in original_calls}:
                    return None
                for call in original_calls:
                    stored = stored_calls[call["id"]]
                    if (
                        stored.get("name") != call["name"]
                        or (stored.get("arguments") or "{}") != call["arguments"]
                    ):
                        return None
        call_id_map: dict[str, str] = {}
        for original, sanitized in zip(original_calls, sanitized_calls, strict=True):
            if (
                original["name"] != sanitized["name"]
                or original["arguments"] != sanitized["arguments"]
            ):
                return None
            call_id_map[sanitized["id"]] = original["id"]
        return call_id_map

    async def _input_items_from_history(
        self,
        messages: list[dict],
        model: str,
        *,
        sanitize: bool = True,
        replay_origin: str | None = None,
    ) -> tuple[list[dict], str]:
        if sanitize:
            messages, _ = self._sanitize_history(messages)
        instructions: list[str] = []
        items: list[dict] = []
        for message in messages:
            if message.get("_no_save") or message.get("role") == "_checkpoint":
                continue
            role = message.get("role")
            if role in {"system", "developer"}:
                content = message.get("content")
                if isinstance(content, str):
                    instructions.append(content)
                continue
            state = self._matching_state(
                message,
                model,
                replay_origin=replay_origin,
            )
            if (
                state
                and self.provider_config.get("responses_state_mode", "stateless")
                == "stateless"
            ):
                output = state.data.get("output_items")
                if isinstance(output, list):
                    replayed_items = [
                        self._output_item_for_input(item) for item in output
                    ]
                    items.extend(
                        self._state_output_items(
                            replayed_items,
                            message.get("tool_calls") or [],
                        )
                    )
                    continue
            if role == "tool":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": message.get("tool_call_id"),
                        "output": message.get("content", ""),
                    }
                )
            elif role == "assistant" and message.get("tool_calls"):
                for call in message["tool_calls"]:
                    call = call.model_dump() if hasattr(call, "model_dump") else call
                    function = call.get("function", {})
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": call.get("id"),
                            "name": function.get("name"),
                            "arguments": function.get("arguments", "{}"),
                        }
                    )
            elif role in {"user", "assistant"}:
                items.append(
                    {
                        "role": role,
                        "content": await self._content(message.get("content"), role),
                    }
                )
        return items, "\n\n".join(instructions)

    def _tools(self, func_tool: ToolSet | None) -> list[dict]:
        tools = (
            func_tool.openai_responses_schema()
            if func_tool and not func_tool.empty()
            else []
        )
        web = self.provider_config.get("web_search", {})
        if isinstance(web, dict) and web.get("enable"):
            tool: dict[str, Any] = {"type": "web_search"}
            for key in ("search_context_size",):
                if key in web:
                    tool[key] = copy.deepcopy(web[key])
            filters = {
                key: copy.deepcopy(web[key])
                for key in ("allowed_domains",)
                if web.get(key)
            }
            if filters:
                tool["filters"] = filters
            for key in ("user_location",):
                if key in web:
                    tool[key] = copy.deepcopy(web[key])
            tools.append(tool)
        return tools

    def _request_options(
        self,
        *,
        model: str,
        items: list[dict],
        instructions: str,
        func_tool: ToolSet | None,
        tool_choice: Any,
        extra: dict,
    ) -> dict:
        mode = self.provider_config.get("responses_state_mode", "stateless")
        config = self.provider_config
        options: dict[str, Any] = {
            "model": model,
            "input": items,
            "store": bool(config.get("store", mode != "stateless")),
        }
        if instructions:
            options["instructions"] = instructions
        tools = self._tools(func_tool)
        if tools:
            options["tools"] = tools
            if tool_choice == "none":
                options["tool_choice"] = "none"
            elif isinstance(tool_choice, str) and tool_choice in {"auto", "required"}:
                options["tool_choice"] = tool_choice
            elif isinstance(tool_choice, dict):
                if tool_choice.get("type") == "function" and isinstance(
                    tool_choice.get("function"), dict
                ):
                    options["tool_choice"] = {
                        "type": "function",
                        "name": tool_choice["function"].get("name"),
                    }
                else:
                    options["tool_choice"] = copy.deepcopy(tool_choice)
        for key in (
            "parallel_tool_calls",
            "max_output_tokens",
            "reasoning",
            "temperature",
            "top_p",
            "truncation",
            "include",
            "metadata",
            "safety_identifier",
            "service_tier",
            "prompt_cache_key",
            "prompt_cache_retention",
            "prompt_cache_options",
            "text",
        ):
            if key == "reasoning" and not isinstance(config.get(key), dict):
                continue
            if key in config:
                options[key] = copy.deepcopy(config[key])
        request_fields = {
            "background",
            "include",
            "max_output_tokens",
            "metadata",
            "parallel_tool_calls",
            "reasoning",
            "safety_identifier",
            "service_tier",
            "temperature",
            "text",
            "top_p",
            "truncation",
        }
        reserved = {
            "abort_signal",
            "audio_urls",
            "contexts",
            "extra_user_content_parts",
            "func_tool",
            "image_urls",
            "input",
            "instructions",
            "messages",
            "model",
            "prompt",
            "request_max_retries",
            "session_id",
            "stream",
            "system_prompt",
            "tool_calls_result",
            "tool_choice",
            "tools",
        }
        extra_body = copy.deepcopy(config.get("custom_extra_body", {}))
        if not isinstance(extra_body, dict):
            extra_body = {}
        for key, value in extra.items():
            if key in reserved:
                continue
            if key in request_fields:
                options[key] = copy.deepcopy(value)
            else:
                extra_body[key] = copy.deepcopy(value)
        if extra_body:
            options["extra_body"] = extra_body
        if config.get("responses_background"):
            options["background"] = True
        if mode == "stateless":
            options["store"] = False
            includes = list(options.get("include", []))
            if "reasoning.encrypted_content" not in includes:
                includes.append("reasoning.encrypted_content")
            options["include"] = includes
        elif options.get("store") is not True:
            raise ValueError("Stored Responses state modes require store=true")
        web = self.provider_config.get("web_search", {})
        if isinstance(web, dict):
            includes = list(options.get("include", []))
            if (
                web.get("include_sources")
                and "web_search_call.action.sources" not in includes
            ):
                includes.append("web_search_call.action.sources")
            if (
                web.get("include_raw_results")
                and "web_search_call.results" not in includes
            ):
                includes.append("web_search_call.results")
            if includes:
                options["include"] = includes
        return options

    def _parse(
        self,
        response: Response,
        *,
        requested_model: str | None = None,
        replay_origin: str | None = None,
    ) -> LLMResponse:
        text: list[str] = []
        reasoning: list[str] = []
        refusal: list[str] = []
        args: list[dict] = []
        names: list[str] = []
        ids: list[str] = []
        tool_call_errors: dict[str, str] = {}
        citations: list[LLMCitation] = []
        sources: list[LLMSource] = []
        output = _value(response, "output", []) or []
        status = _value(response, "status")
        incomplete_details = _value(response, "incomplete_details")
        incomplete_reason = _value(incomplete_details, "reason")
        if status in {"failed", "cancelled"}:
            error = _value(response, "error")
            raise ProviderResponseError(
                f"OpenAI Responses ended with status={status}: {error or 'unknown error'}"
            )
        if incomplete_reason == "content_filter":
            raise LLMContentFilteredError(
                "OpenAI Responses was blocked by content filtering."
            )
        finish_reason = (
            "length"
            if status == "incomplete" and incomplete_reason == "max_output_tokens"
            else (str(status) if status is not None else None)
        )
        is_truncated = finish_reason in {"length", "max_tokens"}
        seen_call_ids: set[str] = set()
        has_ambiguous_ids = False
        for item in output:
            kind = _value(item, "type")
            if kind == "function_call":
                raw_call_id = _value(item, "call_id", None)
                call_id = raw_call_id if isinstance(raw_call_id, str) else ""
                stripped_id = call_id.strip()
                if not stripped_id or stripped_id in seen_call_ids:
                    has_ambiguous_ids = True
                else:
                    seen_call_ids.add(stripped_id)
                tool_name = str(_value(item, "name", ""))
                item_status = _value(item, "status")
                parsed_arguments, arg_err = parse_tool_call_arguments(
                    _value(item, "arguments", None)
                )
                if arg_err is not None:
                    tool_call_errors[call_id] = arg_err
                if (
                    item_status in {"incomplete", "in_progress"}
                    and call_id not in tool_call_errors
                ):
                    tool_call_errors[call_id] = (
                        f"Tool call is unfinished (status={item_status})."
                    )
                    parsed_arguments = {}
                args.append(parsed_arguments)
                names.append(tool_name)
                ids.append(call_id)
            if kind == "reasoning":
                for summary in _value(item, "summary", []) or []:
                    reasoning.append(_value(summary, "text", ""))
            if kind == "web_search_call":
                for source in _value(_value(item, "action", {}), "sources", []) or []:
                    url = _value(source, "url")
                    if url:
                        sources.append(
                            LLMSource(
                                url=url,
                                title=_value(source, "title"),
                                snippet=_value(source, "snippet"),
                                source_type="web_search",
                            )
                        )
                for source in _value(item, "results", []) or []:
                    url = _value(source, "url")
                    if url:
                        sources.append(
                            LLMSource(
                                url=url,
                                title=_value(source, "title"),
                                snippet=_value(source, "snippet"),
                                source_type="web_search_result",
                            )
                        )
            for part in _value(item, "content", []) or []:
                part_type = _value(part, "type")
                if part_type in {"output_text", "text"}:
                    text.append(_value(part, "text", ""))
                elif part_type == "refusal":
                    refusal.append(_value(part, "refusal", ""))
                for annotation in _value(part, "annotations", []) or []:
                    if _value(annotation, "type") == "url_citation" and (
                        url := _value(annotation, "url")
                    ):
                        citations.append(
                            LLMCitation(
                                url=url,
                                title=_value(annotation, "title"),
                                start_index=_value(annotation, "start_index"),
                                end_index=_value(annotation, "end_index"),
                            )
                        )
        if (tool_call_errors or is_truncated) and has_ambiguous_ids:
            raise ToolCallArgumentError(
                "OpenAI Responses returned truncated or invalid tool calls with "
                "empty or duplicate tool call IDs; tool execution was skipped."
            )
        usage = self._extract_response_usage(response)
        state_model = requested_model or _value(response, "model")
        origin = replay_origin or self.get_replay_origin(model=state_model)
        state_data: dict[str, Any] = {
            "response_id": _value(response, "id"),
            "context_fingerprint": "",
            "replay_origin": origin,
        }
        if self.provider_config.get("responses_state_mode", "stateless") == "stateless":
            state_data["output_items"] = [
                self._output_item_for_input(item) for item in output
            ]

        result = LLMResponse(
            role="tool" if args else "assistant",
            completion_text="".join(text) or "".join(refusal),
            tools_call_args=args,
            tools_call_name=names,
            tools_call_ids=ids,
            tools_call_errors=tool_call_errors,
            reasoning_content="\n".join(reasoning) or None,
            raw_completion=response,
            id=_value(response, "id"),
            usage=usage or TokenUsage(),
            finish_reason=finish_reason,
            incomplete_details=incomplete_details,
            refusal="".join(refusal) or None,
            citations=self._dedupe(citations, lambda item: item.url),
            sources=self._dedupe(sources, lambda item: item.url),
            replay_origin=origin,
            provider_state=ProviderMessageState(
                provider_type="openai_responses",
                provider_id=str(self.provider_config.get("id", "")),
                model=state_model,
                data=state_data,
            ),
        )
        if status == "incomplete":
            if not (
                result.completion_text
                or result.reasoning_content
                or result.tools_call_args
            ):
                raise ProviderResponseError(
                    "OpenAI Responses ended incomplete without visible output."
                )
        return result

    @staticmethod
    def _dedupe(items: list[Any], key: Any) -> list[Any]:
        seen: set[str] = set()
        result = []
        for item in items:
            value = key(item)
            if value and value not in seen:
                seen.add(value)
                result.append(item)
        return result

    def _extract_response_usage(self, response: Any) -> TokenUsage | None:
        """Normalize an upstream Responses API usage report.

        Args:
            response: Upstream response or a snapshot from a stream event.

        Returns:
            Normalized token counts, or None when usage was not reported.
        """
        usage = _value(response, "usage")
        if usage is None:
            return None
        input_details = _value(usage, "input_tokens_details")
        cached = _value(input_details, "cached_tokens", 0) or 0
        return TokenUsage(
            input_other=(_value(usage, "input_tokens", 0) or 0) - cached,
            input_cached=cached,
            output=_value(usage, "output_tokens", 0) or 0,
        )

    async def _await_abortable(
        self,
        awaitable: Any,
        abort_signal: asyncio.Event | None,
    ) -> Any:
        if abort_signal is None:
            return await awaitable
        task = asyncio.ensure_future(awaitable)
        abort = asyncio.create_task(abort_signal.wait())
        try:
            done, _ = await asyncio.wait(
                {task, abort}, return_when=asyncio.FIRST_COMPLETED
            )
            if abort in done:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise asyncio.CancelledError("OpenAI Responses request aborted")
            return await task
        finally:
            for pending in (task, abort):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, abort, return_exceptions=True)

    def _build_prompt_cache_key(
        self,
        payloads: dict[str, Any],
        extra_body: dict[str, Any],
        conversation_id: str | None,
    ) -> str:
        """Build a stable hashed prompt_cache_key without leaking raw identifiers."""
        if not conversation_id:
            session = getattr(current_message_event.get(), "agent_session", None)
            session_id = getattr(session, "session_id", None)
            if isinstance(session_id, str):
                conversation_id = session_id.strip()

        if conversation_id:
            seed = f"conv:{conversation_id}"
        else:
            provider = self.provider_config.get("id") or self.get_model()
            prefix = extra_body.get("instructions") or payloads.get("instructions")
            items = payloads.get("input")
            if not prefix and isinstance(items, list):
                roles = {"system", "developer"}
                for item in items:
                    if isinstance(item, dict) and item.get("role") in roles:
                        prefix = item.get("content")
                        break
            if isinstance(prefix, (dict, list)):
                prefix = json.dumps(
                    prefix, sort_keys=True, ensure_ascii=False, default=str
                )
            else:
                prefix = str(prefix) if prefix else ""
            seed = f"provider:{provider}:{prefix}"

        return hashlib.sha256(f"astrbot-responses:{seed}".encode()).hexdigest()[:32]

    @classmethod
    def _is_unsupported_prompt_cache_key_error(cls, exc: Exception) -> bool:
        """Return whether an upstream HTTP 400/422 error rejected prompt_cache_key."""
        status = getattr(exc, "status_code", None)
        if not isinstance(status, int) or isinstance(status, bool):
            status = getattr(getattr(exc, "response", None), "status_code", None)
        if status not in (400, 422):
            return False

        body = getattr(exc, "body", None)
        if isinstance(body, dict):
            detail = body.get("detail")
            if isinstance(detail, list) and detail:
                return any(
                    cls._REJECTION.search(f"{e.get('type', '')} {e.get('msg', '')}")
                    for e in detail
                    if isinstance(e, dict)
                    and isinstance(e.get("loc"), (list, tuple))
                    and tuple(e["loc"])
                    in (("body", "prompt_cache_key"), ("prompt_cache_key",))
                )
            err = body.get("error")
            if not isinstance(err, dict):
                err = body
            if err.get("param") is not None:
                reason = f"{err.get('code', '')} {err.get('message', '')}"
                return err["param"] == "prompt_cache_key" and bool(
                    cls._REJECTION.search(reason)
                )
            if isinstance(err.get("message"), str):
                return bool(cls._UNSUPPORTED_CACHE_KEY.search(err["message"]))

        return bool(cls._UNSUPPORTED_CACHE_KEY.search(str(exc)))

    def _response_request_headers(
        self, client: Any, conversation_id: str | None
    ) -> dict[str, str]:
        """Build request headers and pin the selected client credentials."""
        headers = dict(
            extra_headers_kwargs(self._request_extra_headers(), conversation_id).get(
                "extra_headers", {}
            )
        )
        api_key = getattr(client, "api_key", None)
        if isinstance(api_key, str) and api_key:
            custom = getattr(self, "custom_headers", None) or {}
            configured = {key.lower(): value for key, value in custom.items()}
            existing = {key.lower() for key in headers}
            if isinstance(client, AsyncAzureOpenAI) and "api-key" not in existing:
                headers["api-key"] = configured.get("api-key", api_key)
            if "authorization" not in configured and "authorization" not in existing:
                headers["Authorization"] = f"Bearer {api_key}"
        return headers

    @asynccontextmanager
    async def _create(
        self,
        client: Any,
        options: dict,
        retries: int | None,
        abort_signal: asyncio.Event | None,
        conversation_id: str | None = None,
        *,
        model: str,
        streaming: bool = False,
    ) -> AsyncIterator[tuple[Any, ChatAttempt]]:
        conversation_id = (
            conversation_id.strip() or None
            if isinstance(conversation_id, str)
            else None
        )
        request_options = dict(options)
        extra_body_value = request_options.get("extra_body")
        extra_body: dict[str, Any] = (
            dict(extra_body_value) if isinstance(extra_body_value, dict) else {}
        )

        cache_field = "prompt_cache_key"
        opted_out = False
        if cache_field in extra_body:
            if extra_body[cache_field] is None:
                del extra_body[cache_field]
                request_options.pop(cache_field, None)
                opted_out = True
            else:
                request_options.pop(cache_field, None)
        elif cache_field in request_options and request_options[cache_field] is None:
            del request_options[cache_field]
            opted_out = True
        if extra_body:
            request_options["extra_body"] = extra_body
        else:
            request_options.pop("extra_body", None)

        unsupported = getattr(self, "_unsupported_cache_key_models", None)
        if unsupported is None:
            unsupported = set()
            self._unsupported_cache_key_models = unsupported
        request_model = extra_body.get("model") or request_options.get("model") or model
        auto_key = (
            self.provider_config.get("responses_state_mode", "stateless") == "stateless"
            and not opted_out
            and cache_field not in request_options
            and cache_field not in extra_body
            and request_model not in unsupported
        )
        if auto_key:
            request_options[cache_field] = self._build_prompt_cache_key(
                request_options, extra_body, conversation_id
            )

        headers = self._response_request_headers(client, conversation_id)

        def request_kwargs() -> dict[str, Any]:
            kwargs = dict(request_options)
            if headers:
                kwargs["extra_headers"] = headers
            return kwargs

        def open_request() -> Any:
            return chat_request(
                self,
                "OpenAI Responses",
                model,
                lambda: self._await_abortable(
                    client.responses.create(**request_kwargs()),
                    abort_signal,
                ),
                conversation_id=conversation_id,
                max_attempts=retries,
                streaming=streaming,
            )

        async with AsyncExitStack() as stack:
            try:
                result = await stack.enter_async_context(open_request())
            except Exception as exc:
                if not auto_key or not self._is_unsupported_prompt_cache_key_error(exc):
                    raise
                unsupported.add(request_model)
                request_options.pop(cache_field, None)
                logger.warning(
                    "Responses endpoint rejected prompt_cache_key for model %s; "
                    "retrying without cache routing",
                    request_model,
                )
                result = await stack.enter_async_context(open_request())
            yield result

    async def _prepare_state_continuation(
        self,
        client: Any,
        history: list[dict],
        model: str,
        options: dict,
        *,
        sanitized_history: list[dict] | None = None,
        sanitized_index_map: dict[int, int] | None = None,
        replay_origin: str | None = None,
    ) -> None:
        """Attach valid stored Responses state and limit input to new history."""
        mode = self.provider_config.get("responses_state_mode", "stateless")
        use_incremental_input = False
        matching_index: int | None = None
        matching_sanitized_index: int | None = None
        matching_state: ProviderMessageState | None = None
        for index in range(len(history) - 1, -1, -1):
            state = self._matching_state(
                history[index],
                model,
                replay_origin=replay_origin,
            )
            if state is not None:
                matching_index = index
                matching_state = state
                break
        call_id_map: dict[str, str] = {}
        if sanitized_history is None or sanitized_index_map is None:
            sanitized_history, sanitized_index_map = self._sanitize_history(history)
        if matching_state is not None and matching_index is not None:
            if matching_state.data.get("context_fingerprint") != self._fingerprint(
                history[:matching_index]
            ):
                matching_state = None
            else:
                matching_sanitized_index = sanitized_index_map.get(matching_index)
                if matching_sanitized_index is None:
                    matching_state = None
                else:
                    computed_call_ids = self._matching_state_call_ids(
                        history[matching_index],
                        sanitized_history[matching_sanitized_index],
                        matching_state,
                    )
                    if computed_call_ids is None:
                        matching_state = None
                    else:
                        call_id_map = computed_call_ids

        if mode == "previous_response_id" and matching_state is not None:
            response_id = matching_state.data.get("response_id")
            if isinstance(response_id, str) and response_id:
                options["previous_response_id"] = response_id
                options["store"] = True
                use_incremental_input = True
        elif mode == "conversation":
            conversation_id = (
                matching_state.data.get("conversation_id") if matching_state else None
            )
            if not isinstance(conversation_id, str) or not conversation_id:
                conversation = await client.conversations.create(
                    **self._request_extra_headers_kwargs(),
                )
                conversation_id = _value(conversation, "id")
            options["conversation"] = conversation_id
            options["store"] = True
            use_incremental_input = matching_state is not None

        if use_incremental_input and matching_sanitized_index is not None:
            incremental_input, _ = await self._input_items_from_history(
                sanitized_history[matching_sanitized_index + 1 :],
                model,
                sanitize=False,
                replay_origin=replay_origin,
            )
            for item in incremental_input:
                if item.get("type") != "function_call_output":
                    continue
                call_id = item.get("call_id")
                if not isinstance(call_id, str):
                    continue
                stored_call_id = call_id_map.get(call_id)
                if stored_call_id:
                    item["call_id"] = stored_call_id
            options["input"] = incremental_input

    @staticmethod
    def _remember_stream_response_id(state: _ResponsesStreamState, event: Any) -> None:
        """Remember a response ID from an event that will not be fully merged."""
        response_id = _value(event, "response_id")
        if isinstance(response_id, str):
            state.response_id = response_id
        response = _value(event, "response")
        if response is not None:
            response_id = _value(response, "id")
            if isinstance(response_id, str):
                state.response_id = response_id

    async def _close_stream(self, stream: AsyncIterator[Any]) -> None:
        """Close an SDK stream when it exposes an asynchronous close method."""
        aclose = getattr(stream, "aclose", None)
        if aclose is None:
            return
        try:
            await aclose()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Unable to close OpenAI Responses stream", exc_info=True)

    async def _next_abortable_stream_event(
        self,
        stream: AsyncIterator[Any],
        iterator: AsyncIterator[Any],
        state: _ResponsesStreamState,
        client: Any,
        abort_signal: asyncio.Event | None,
        conversation_id: str | None = None,
    ) -> Any:
        """Read one event while allowing an abort signal to stop pending I/O."""
        if abort_signal is None:
            return await anext(iterator)

        event_task = asyncio.ensure_future(anext(iterator))
        abort_task = asyncio.create_task(abort_signal.wait())
        try:
            done, _ = await asyncio.wait(
                {event_task, abort_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if abort_task in done:
                if event_task in done:
                    try:
                        self._remember_stream_response_id(state, event_task.result())
                    except StopAsyncIteration:
                        # The stream ended without another event or response id.
                        pass
                if state.response_id:
                    await self._cancel_background_response(
                        client, state.response_id, conversation_id
                    )
                await self._close_stream(stream)
                raise asyncio.CancelledError("OpenAI Responses stream aborted")
            return await event_task
        finally:
            for task in (event_task, abort_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(event_task, abort_task, return_exceptions=True)

    def supports_native_structured_output(self) -> bool:
        return True

    async def text_chat(
        self,
        prompt: str | None = None,
        session_id: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        func_tool: ToolSet | None = None,
        contexts: list[Message] | list[dict] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None = None,
        model: str | None = None,
        extra_user_content_parts: list[ContentPart] | None = None,
        response_format: StructuredOutputSpec | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs,
    ) -> LLMResponse:
        ensure_native_structured_output(self, response_format)
        _ = session_id
        conversation_id = kwargs.pop("conversation_id", None)
        if audio_urls:
            raise ProviderResponseError(
                "OpenAI Responses audio input is not supported by this provider"
            )
        model = model or self.get_model()
        history = self._build_history(
            contexts,
            prompt,
            image_urls,
            tool_calls_result,
            extra_user_content_parts,
        )
        replay_origin = self.get_replay_origin(model=model)
        sanitized_history, sanitized_index_map = self._sanitize_history(history)
        items, instructions = await self._input_items_from_history(
            sanitized_history,
            model,
            sanitize=False,
            replay_origin=replay_origin,
        )
        if system_prompt:
            instructions = "\n\n".join(filter(None, [system_prompt, instructions]))
        options = self._request_options(
            model=model,
            items=items,
            instructions=instructions,
            func_tool=func_tool,
            tool_choice=tool_choice,
            extra=kwargs,
        )
        if response_format is not None:
            text_options = dict(options.get("text") or {})
            text_options.update(openai_responses_text_format(response_format))
            options["text"] = text_options
        key = random.choice(self.api_keys or [self.chosen_api_key])  # noqa: S311  # non-cryptographic jitter/identifier selection
        client = self._client_for(key)
        mode = self.provider_config.get("responses_state_mode", "stateless")
        await self._prepare_state_continuation(
            client,
            history,
            model,
            options,
            sanitized_history=sanitized_history,
            sanitized_index_map=sanitized_index_map,
            replay_origin=replay_origin,
        )
        async with self._create(
            client,
            options,
            request_max_retries,
            kwargs.get("abort_signal"),
            conversation_id,
            model=model,
        ) as (response, request):
            if self.provider_config.get("responses_background"):
                response = await self._poll_background(
                    client,
                    response,
                    kwargs.get("abort_signal"),
                    request_max_retries,
                    conversation_id,
                )
            request.usage = self._extract_response_usage(response)
            if _value(response, "status") == "failed":
                request.status = "error"
        result = self._parse(
            response,
            requested_model=model,
            replay_origin=replay_origin,
        )
        if result.provider_state:
            result.provider_state.data["context_fingerprint"] = self._fingerprint(
                history
            )
            if mode == "conversation":
                result.provider_state.data["conversation_id"] = options.get(
                    "conversation"
                )
        return result

    async def _cancel_background_response(
        self, client: Any, response_id: str, conversation_id: str | None = None
    ) -> None:
        try:
            await retry_provider_request(
                "OpenAI Responses",
                lambda: client.responses.cancel(
                    response_id,
                    **self._request_extra_headers_kwargs(conversation_id),
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Unable to cancel OpenAI Responses background response %s",
                response_id,
                exc_info=True,
            )

    async def _poll_background(
        self,
        client: Any,
        response: Response,
        abort_signal: asyncio.Event | None,
        request_max_retries: int | None = None,
        conversation_id: str | None = None,
    ) -> Response:
        timeout = float(self.provider_config.get("responses_background_timeout", 600))
        interval = float(
            self.provider_config.get("responses_background_poll_interval", 1)
        )
        response_id = _value(response, "id")
        if not isinstance(response_id, str) or not response_id:
            raise ProviderResponseError(
                "OpenAI Responses background request did not return a response ID"
            )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while _value(response, "status") in {"queued", "in_progress"}:
            if abort_signal and abort_signal.is_set():
                await self._cancel_background_response(
                    client, response_id, conversation_id
                )
                raise asyncio.CancelledError(
                    "OpenAI Responses background request aborted"
                )
            if loop.time() >= deadline:
                await self._cancel_background_response(
                    client, response_id, conversation_id
                )
                raise ProviderResponseError(
                    "OpenAI Responses background request timed out"
                )
            wait_seconds = min(interval, max(0, deadline - loop.time()))
            if abort_signal is None:
                await asyncio.sleep(wait_seconds)
            else:
                abort = asyncio.create_task(abort_signal.wait())
                try:
                    done, _ = await asyncio.wait(
                        {abort}, timeout=wait_seconds, return_when=asyncio.ALL_COMPLETED
                    )
                    if abort in done:
                        await self._cancel_background_response(
                            client, response_id, conversation_id
                        )
                        raise asyncio.CancelledError(
                            "OpenAI Responses background request aborted"
                        )
                finally:
                    if not abort.done():
                        abort.cancel()
                    await asyncio.gather(abort, return_exceptions=True)
            if abort_signal and abort_signal.is_set():
                await self._cancel_background_response(client, response_id)
                raise asyncio.CancelledError(
                    "OpenAI Responses background request aborted"
                )
            response = await retry_provider_request(
                "OpenAI Responses",
                lambda: client.responses.retrieve(
                    response_id,
                    **self._request_extra_headers_kwargs(conversation_id),
                ),
                max_attempts=request_max_retries,
            )
        return response

    async def text_chat_stream(
        self, *args: Any, **kwargs: Any
    ) -> AsyncGenerator[LLMResponse]:
        kwargs["stream"] = True
        conversation_id = kwargs.pop("conversation_id", None)
        response_format = kwargs.pop("response_format", None)
        ensure_native_structured_output(self, response_format)
        # Build the request independently; a streamed response is not replayed after visible output.
        prompt = (
            kwargs.get("prompt") if "prompt" in kwargs else (args[0] if args else None)
        )
        if kwargs.get("audio_urls"):
            raise ProviderResponseError(
                "OpenAI Responses audio input is not supported by this provider"
            )
        model = kwargs.get("model") or self.get_model()
        contexts = kwargs.get("contexts")
        history = self._build_history(
            contexts,
            prompt,
            kwargs.get("image_urls"),
            kwargs.get("tool_calls_result"),
            kwargs.get("extra_user_content_parts"),
        )
        replay_origin = self.get_replay_origin(model=model)
        sanitized_history, sanitized_index_map = self._sanitize_history(history)
        items, instructions = await self._input_items_from_history(
            sanitized_history,
            model,
            sanitize=False,
            replay_origin=replay_origin,
        )
        if kwargs.get("system_prompt"):
            instructions = "\n\n".join(
                filter(None, [kwargs["system_prompt"], instructions])
            )
        options = self._request_options(
            model=model,
            items=items,
            instructions=instructions,
            func_tool=kwargs.get("func_tool"),
            tool_choice=kwargs.get("tool_choice", "auto"),
            extra=kwargs,
        )
        if response_format is not None:
            text_options = dict(options.get("text") or {})
            text_options.update(openai_responses_text_format(response_format))
            options["text"] = text_options
        options["stream"] = True
        client = self._client_for(random.choice(self.api_keys or [self.chosen_api_key]))  # noqa: S311  # non-cryptographic jitter/identifier selection
        mode = self.provider_config.get("responses_state_mode", "stateless")
        await self._prepare_state_continuation(
            client,
            history,
            model,
            options,
            sanitized_history=sanitized_history,
            sanitized_index_map=sanitized_index_map,
            replay_origin=replay_origin,
        )
        async with self._create(
            client,
            options,
            kwargs.get("request_max_retries"),
            kwargs.get("abort_signal"),
            conversation_id,
            model=model,
            streaming=True,
        ) as (raw_stream, request):
            stream = cast(AsyncIterator[Any], raw_stream)
            state = _ResponsesStreamState()
            iterator = stream.__aiter__()
            while True:
                try:
                    while True:
                        event = await self._next_abortable_stream_event(
                            stream,
                            iterator,
                            state,
                            client,
                            kwargs.get("abort_signal"),
                            conversation_id,
                        )
                        event_response = _value(event, "response")
                        if event_response is not None:
                            usage = self._extract_response_usage(event_response)
                            if usage is not None:
                                request.usage = usage
                        if _value(event, "type", "") == "response.failed":
                            request.status = "error"
                        for delta in _merge_responses_stream_event(state, event):
                            if (
                                delta.completion_text
                                or delta.reasoning_content
                                or delta.tools_call_args
                            ):
                                request.mark_first_token()
                            yield delta
                except StopAsyncIteration:
                    break
                except asyncio.CancelledError:
                    raise
                except ProviderResponseError:
                    raise
                except Exception as exc:
                    if (
                        not options.get("background")
                        or not isinstance(state.response_id, str)
                        or not state.response_id
                    ):
                        await self._close_stream(stream)
                        raise ProviderResponseError(
                            "OpenAI Responses stream interrupted after output; it was not replayed."
                        ) from exc
                    replay_response_id = state.response_id
                    await self._close_stream(stream)
                    stream = cast(
                        AsyncIterator[Any],
                        await retry_provider_request(
                            "OpenAI Responses",
                            lambda replay_response_id=replay_response_id: (
                                client.responses.retrieve(
                                    replay_response_id,
                                    stream=True,
                                    starting_after=(
                                        state.last_sequence_number
                                        if state.last_sequence_number is not None
                                        else 0
                                    ),
                                    **self._request_extra_headers_kwargs(
                                        conversation_id
                                    ),
                                )
                            ),
                            max_attempts=kwargs.get("request_max_retries"),
                        ),
                    )
                    iterator = stream.__aiter__()
        if state.final is None:
            raise ProviderResponseError(
                "OpenAI Responses stream ended without response.completed"
            )
        result = self._parse(
            state.final,
            requested_model=model,
            replay_origin=replay_origin,
        )
        if result.provider_state:
            result.provider_state.data["sequence_number"] = state.last_sequence_number
            result.provider_state.data["context_fingerprint"] = self._fingerprint(
                history
            )
            if mode == "conversation":
                result.provider_state.data["conversation_id"] = options.get(
                    "conversation"
                )
        yield result
