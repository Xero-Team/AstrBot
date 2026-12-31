import asyncio
import contextvars
import copy
import inspect
import json
import random
import re
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import aclosing, asynccontextmanager
from typing import Any, Literal

import httpx2
from openai import AsyncAzureOpenAI, AsyncOpenAI, NotFoundError
from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk
from openai.types.completion_usage import CompletionUsage

import astrbot.core.message.components as Comp
from astrbot import logger
from astrbot.core.agent.history_sanitizer import IMAGE_HISTORY_PLACEHOLDER
from astrbot.core.agent.llm_types import (
    LLMResponse,
    TokenUsage,
    ToolCallsResult,
    parse_tool_call_arguments,
)
from astrbot.core.agent.message import (
    AudioURLPart,
    ContentPart,
    ImageURLPart,
    Message,
    TextPart,
)
from astrbot.core.agent.tool import ToolSet
from astrbot.core.exceptions import (
    EmptyModelOutputError,
    LLMContentFilteredError,
    ToolCallArgumentError,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.provider.entities import StructuredOutputSpec
from astrbot.core.provider.provider import Provider
from astrbot.core.provider.structured_output import (
    ensure_native_structured_output,
    openai_chat_response_format,
)
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.media_utils import (
    describe_media_ref,
    resolve_media_ref_to_base64_data,
)
from astrbot.core.utils.network_utils import (
    create_proxy_client,
    is_connection_error,
    log_connection_failure,
)
from astrbot.core.utils.string_utils import normalize_and_dedupe_strings

from ..register import register_provider_adapter
from .chat_request import chat_request
from .prompt_cache import build_prompt_cache_key, is_unsupported_prompt_cache_key_error
from .request_extra_headers import extra_headers_kwargs
from .request_retry import retry_provider_request

_request_api_key: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "openai_chat_completions_request_api_key", default=None
)
_abort_signal: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar(
    "openai_chat_completions_abort_signal", default=None
)


async def _await_abortable(awaitable: Any) -> Any:
    signal = _abort_signal.get()
    if signal is None:
        return await awaitable
    task = asyncio.ensure_future(awaitable)
    abort_task = asyncio.create_task(signal.wait())
    try:
        done, _ = await asyncio.wait(
            {task, abort_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if abort_task in done:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise asyncio.CancelledError("OpenAI request aborted")
        return await task
    finally:
        for pending in (task, abort_task):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(task, abort_task, return_exceptions=True)


def _collect_reserved_tool_call_ids(messages: list) -> set[str]:
    reserved: set[str] = set()
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "assistant":
            raw_tool_calls = msg.get("tool_calls")
            if isinstance(raw_tool_calls, list):
                for tc in raw_tool_calls:
                    if (
                        isinstance(tc, dict)
                        and isinstance(tc.get("id"), str)
                        and tc["id"]
                    ):
                        reserved.add(tc["id"])
        elif role == "tool":
            tool_call_id = msg.get("tool_call_id")
            if isinstance(tool_call_id, str) and tool_call_id:
                reserved.add(tool_call_id)
    return reserved


class OpenAIChatStreamAccumulator:
    """Public-SDK-independent accumulator for Chat Completions stream deltas."""

    def __init__(self) -> None:
        self.id = ""
        self.model = ""
        self.usage: Any = None
        self.finish_reason: str | None = None
        self.content = ""
        self.reasoning = ""
        self.refusal = ""
        self.calls: dict[int, dict[str, str]] = {}

    def add(self, chunk: ChatCompletionChunk) -> None:
        self.id = chunk.id or self.id
        self.model = chunk.model or self.model
        if chunk.usage is not None:
            self.usage = chunk.usage
        if not chunk.choices:
            return
        choice = chunk.choices[0]
        if choice.finish_reason is not None:
            self.finish_reason = choice.finish_reason
        delta = choice.delta
        if delta is None:
            return
        content = delta.content
        if isinstance(content, str):
            self.content += content
        self.reasoning += getattr(delta, "reasoning_content", None) or ""
        self.refusal += getattr(delta, "refusal", None) or ""
        for position, call in enumerate(delta.tool_calls or []):
            index = getattr(call, "index", None)
            if index is None:
                index = position
            target = self.calls.setdefault(
                index, {"id": "", "name": "", "arguments": ""}
            )
            target["id"] += getattr(call, "id", None) or ""
            function = getattr(call, "function", None)
            if function is not None:
                target["name"] += getattr(function, "name", None) or ""
                target["arguments"] += getattr(function, "arguments", None) or ""

    def completion(self) -> ChatCompletion:
        message: dict[str, Any] = {"role": "assistant", "content": self.content or None}
        if self.reasoning:
            message["reasoning_content"] = self.reasoning
        if self.refusal:
            message["refusal"] = self.refusal
        if self.calls:
            message["tool_calls"] = [
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"]},
                }
                for _, call in sorted(self.calls.items())
            ]
        data: dict[str, Any] = {
            "id": self.id or "stream",
            "object": "chat.completion",
            "created": 0,
            "model": self.model or "unknown",
            "choices": [
                {"index": 0, "message": message, "finish_reason": self.finish_reason}
            ],
        }
        if self.usage is not None:
            data["usage"] = (
                self.usage.model_dump()
                if hasattr(self.usage, "model_dump")
                else self.usage
            )
        return ChatCompletion.model_validate(data)


@register_provider_adapter(
    "openai_chat_completions",
    "OpenAI Chat Completions Provider Adapter",
)
class ProviderOpenAIChatCompletions(Provider):
    _ERROR_TEXT_CANDIDATE_MAX_CHARS = 4096
    _EMPTY_OBJECT_PROPERTIES_ERROR_PATTERNS = (
        "should be non-empty for object type",
        "must be non-empty for object type",
    )

    @classmethod
    def _truncate_error_text_candidate(cls, text: str) -> str:
        if len(text) <= cls._ERROR_TEXT_CANDIDATE_MAX_CHARS:
            return text
        return text[: cls._ERROR_TEXT_CANDIDATE_MAX_CHARS]

    @staticmethod
    def _safe_json_dump(value: Any) -> str | None:
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            return None

    def _get_image_moderation_error_patterns(self) -> list[str]:
        """Return configured moderation patterns (case-insensitive substring match, not regex)."""
        configured = self.provider_config.get("image_moderation_error_patterns", [])
        patterns: list[str] = []
        if isinstance(configured, str):
            configured = [configured]
        if isinstance(configured, list):
            for pattern in configured:
                if not isinstance(pattern, str):
                    continue
                pattern = pattern.strip()
                if pattern:
                    patterns.append(pattern)
        return patterns

    @staticmethod
    def _extract_error_text_candidates(error: Exception) -> list[str]:
        candidates: list[str] = []

        def _append_candidate(candidate: Any):
            if candidate is None:
                return
            text = str(candidate).strip()
            if not text:
                return
            candidates.append(
                ProviderOpenAIChatCompletions._truncate_error_text_candidate(text)
            )

        _append_candidate(str(error))

        body = getattr(error, "body", None)
        if isinstance(body, dict):
            err_obj = body.get("error")
            body_text = ProviderOpenAIChatCompletions._safe_json_dump(
                {"error": err_obj} if isinstance(err_obj, dict) else body
            )
            _append_candidate(body_text)
            if isinstance(err_obj, dict):
                for field in ("message", "type", "code", "param"):
                    value = err_obj.get(field)
                    if value is not None:
                        _append_candidate(value)
        elif isinstance(body, str):
            _append_candidate(body)

        response = getattr(error, "response", None)
        if response is not None:
            response_text = getattr(response, "text", None)
            if isinstance(response_text, str):
                _append_candidate(response_text)

        return normalize_and_dedupe_strings(candidates)

    def _is_content_moderated_upload_error(self, error: Exception) -> bool:
        patterns = [
            pattern.lower() for pattern in self._get_image_moderation_error_patterns()
        ]
        if not patterns:
            return False
        candidates = [
            candidate.lower()
            for candidate in self._extract_error_text_candidates(error)
        ]
        for pattern in patterns:
            if any(pattern in candidate for candidate in candidates):
                return True
        return False

    @staticmethod
    def _context_contains_image(contexts: list[dict]) -> bool:
        for context in contexts:
            content = context.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if isinstance(item, dict) and item.get("type") in {
                    "image_url",
                    "audio_url",
                }:
                    return True
        return False

    def _is_invalid_attachment_error(self, error: Exception) -> bool:
        body = getattr(error, "body", None)
        code: str | None = None
        message: str | None = None
        if isinstance(body, dict):
            err_obj = body.get("error")
            if isinstance(err_obj, dict):
                raw_code = err_obj.get("code")
                raw_message = err_obj.get("message")
                code = raw_code.lower() if isinstance(raw_code, str) else None
                message = raw_message.lower() if isinstance(raw_message, str) else None

        if code == "invalid_attachment":
            return True

        text_sources: list[str] = []
        if message:
            text_sources.append(message)
        if code:
            text_sources.append(code)
        text_sources.extend(map(str, self._extract_error_text_candidates(error)))

        error_text = " ".join(text.lower() for text in text_sources if text)
        return "invalid_attachment" in error_text or (
            "download attachment" in error_text and "404" in error_text
        )

    async def _image_ref_to_data_url(
        self,
        image_ref: str,
        *,
        mode: Literal["safe", "strict"] = "safe",
    ) -> str | None:
        image_data = await resolve_media_ref_to_base64_data(
            image_ref,
            media_type="image",
            strict=mode == "strict",
        )
        return image_data.to_data_url() if image_data else None

    async def _resolve_image_part(
        self,
        image_url: str,
        *,
        image_detail: str | None = None,
    ) -> dict | None:
        image_data = await self._image_ref_to_data_url(image_url, mode="safe")
        if not image_data:
            logger.warning("图片预处理结果为空，将忽略。")
            return None
        image_payload = {"url": image_data}

        if image_detail:
            image_payload["detail"] = image_detail
        return {
            "type": "image_url",
            "image_url": image_payload,
        }

    def _extract_image_part_info(self, part: dict) -> tuple[str | None, str | None]:
        if not isinstance(part, dict) or part.get("type") != "image_url":
            return None, None

        image_url_data = part.get("image_url")
        if not isinstance(image_url_data, dict):
            logger.warning("图片内容块格式无效，将保留原始内容。")
            return None, None

        url = image_url_data.get("url")
        if not isinstance(url, str) or not url:
            logger.warning("图片内容块缺少有效 URL，将保留原始内容。")
            return None, None

        image_detail = image_url_data.get("detail")
        if not isinstance(image_detail, str):
            image_detail = None
        return url, image_detail

    def _extract_audio_part_info(self, part: dict) -> str | None:
        if not isinstance(part, dict) or part.get("type") != "audio_url":
            return None

        audio_url_data = part.get("audio_url")
        if not isinstance(audio_url_data, dict):
            logger.warning("音频内容块格式无效，将保留原始内容。")
            return None

        url = audio_url_data.get("url")
        if not isinstance(url, str) or not url:
            logger.warning("音频内容块缺少有效路径，将保留原始内容。")
            return None

        return url

    async def _resolve_audio_part(self, audio_ref: str) -> dict | None:
        try:
            audio_data = await resolve_media_ref_to_base64_data(
                audio_ref,
                media_type="audio",
                strict=True,
            )
        except Exception as exc:
            logger.warning("音频预处理失败，将忽略。错误: %s", exc)
            return None

        if not audio_data or not audio_data.format:
            logger.warning("音频预处理结果为空，将忽略。")
            return None

        return {
            "type": "input_audio",
            "input_audio": {
                "data": audio_data.base64_data,
                "format": audio_data.format,
            },
        }

    async def _transform_content_part(self, part: dict) -> dict:
        if not isinstance(part, dict):
            return part

        if part.get("type") == "image_url":
            url, image_detail = self._extract_image_part_info(part)
            if not url:
                return part
            if url == IMAGE_HISTORY_PLACEHOLDER:
                return {"type": "text", "text": url}

            try:
                resolved_part = await self._resolve_image_part(
                    url, image_detail=image_detail
                )
            except Exception as exc:
                logger.warning(
                    "图片 %s 预处理失败，将忽略。错误: %s",
                    describe_media_ref(url),
                    safe_error("", exc),
                )
                return {"type": "text", "text": IMAGE_HISTORY_PLACEHOLDER}

            if resolved_part is None:
                return {"type": "text", "text": IMAGE_HISTORY_PLACEHOLDER}
            return resolved_part

        if part.get("type") == "audio_url":
            audio_ref = self._extract_audio_part_info(part)
            if not audio_ref:
                return part
            resolved_part = await self._resolve_audio_part(audio_ref)
            return resolved_part or part

        return part

    async def _materialize_message_image_parts(self, message: dict) -> dict:
        content = message.get("content")
        if not isinstance(content, list):
            return {**message}

        new_content = [await self._transform_content_part(part) for part in content]
        return {**message, "content": new_content}

    async def _materialize_context_image_parts(
        self, context_query: list[dict]
    ) -> list[dict]:
        return [
            await self._materialize_message_image_parts(message)
            for message in context_query
        ]

    async def _fallback_to_text_only_and_retry(
        self,
        payloads: dict,
        context_query: list,
        chosen_key: str,
        available_api_keys: list[str],
        func_tool: ToolSet | None,
        reason: str,
        *,
        image_fallback_used: bool = False,
    ) -> tuple:
        logger.warning(
            "检测到图片请求失败（%s），已移除图片并重试（保留文本内容）。",
            reason,
        )
        new_contexts = await self._remove_image_from_context(context_query)
        payloads["messages"] = new_contexts
        return (
            False,
            chosen_key,
            available_api_keys,
            payloads,
            new_contexts,
            func_tool,
            image_fallback_used,
        )

    def _create_http_client(self, provider_config: dict) -> httpx2.AsyncClient:
        """创建带代理的 HTTP 客户端"""
        return create_proxy_client("OpenAI", provider_config, httpx_module=httpx2)

    def __init__(self, provider_config, provider_settings) -> None:
        super().__init__(provider_config, provider_settings)
        self.chosen_api_key = None
        self.api_keys: list = super().get_keys()
        self.chosen_api_key = self.api_keys[0] if len(self.api_keys) > 0 else None
        self.timeout = provider_config.get("timeout", 120)
        self.custom_headers = self.request_headers
        if isinstance(self.timeout, str):
            self.timeout = int(self.timeout)

        api_base = provider_config.get("api_base") or None
        if provider_config.get("api_version"):
            # Using Azure OpenAI API
            azure_kwargs = {
                "api_key": self.chosen_api_key,
                "api_version": provider_config.get("api_version", None),
                "default_headers": self.custom_headers,
                "timeout": self.timeout,
                "max_retries": 0,
                "http_client": self._create_http_client(provider_config),
            }
            if isinstance(api_base, str):
                self.client = AsyncAzureOpenAI(base_url=api_base, **azure_kwargs)
            else:
                self.client = AsyncAzureOpenAI(**azure_kwargs)
        else:
            # Using OpenAI Official API
            self.client = AsyncOpenAI(
                api_key=self.chosen_api_key,
                base_url=api_base if isinstance(api_base, str) else None,
                default_headers=self.custom_headers,
                timeout=self.timeout,
                max_retries=0,
                http_client=self._create_http_client(provider_config),
            )

        self.default_params = inspect.signature(
            self.client.chat.completions.create,
        ).parameters.keys()

        model = provider_config.get("model", "unknown")
        self.set_model(model)

        self.reasoning_key = "reasoning_content"
        self._unsupported_cache_key_models: set[str] = set()

    def _request_extra_headers(self) -> dict[str, str] | None:
        return None

    def _request_extra_headers_kwargs(
        self, conversation_id: str | None = None
    ) -> dict[str, Any]:
        return extra_headers_kwargs(self._request_extra_headers(), conversation_id)

    def _ollama_disable_thinking_enabled(self) -> bool:
        value = self.provider_config.get("ollama_disable_thinking", False)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _get_replay_endpoint(self) -> str:
        """Return the effective OpenAI-compatible endpoint URL for replay origin scoping."""
        client = getattr(self, "client", None)
        base_url = getattr(client, "base_url", None) if client is not None else None
        if base_url:
            return str(base_url)
        return str(
            (getattr(self, "provider_config", None) or {}).get("api_base")
            or "https://api.openai.com/v1"
        )

    def _resolve_replay_model(
        self,
        model: str | None = None,
        extra_body: Mapping[str, Any] | None = None,
    ) -> str:
        """Resolve the effective wire model for replay origin scoping.

        ``custom_extra_body["model"]`` is a protected request field for this
        provider and is stripped before dispatch, so only the request model or
        configured default can reach the wire.
        """
        for candidate in (model, getattr(self, "model_name", "")):
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return ""

    def _request_client(self):
        """Return a request-scoped client only when a request selected a key."""
        key = _request_api_key.get()
        return self.client.with_options(api_key=key) if key is not None else self.client

    _PROTECTED_EXTRA_BODY_FIELDS = frozenset(
        {"messages", "model", "stream", "stream_options", "tools", "tool_choice"}
    )

    def _unwrap_nested_extra_body(self, extra_body: dict[str, Any]) -> None:
        """Unwrap accidental ``extra_body`` double-wrapping from ``custom_extra_body``.

        OpenAI SDK examples (such as Google's Gemini OpenAI-compatible docs) pass
        ``extra_body={"google": ...}`` as a keyword argument. When users copy that
        outer key verbatim into AstrBot's ``custom_extra_body`` (which is already
        forwarded as ``extra_body``), the wire JSON becomes
        ``{"extra_body": {"google": ...}}`` and upstream endpoints ignore or reject
        it. Promote nested keys to top-level ``extra_body`` without overwriting
        explicit sibling keys or promoting request-defining fields.
        """
        unwrapped = False
        for _ in range(4):
            nested = extra_body.get("extra_body")
            if not isinstance(nested, dict):
                break
            extra_body.pop("extra_body", None)
            for key, value in nested.items():
                if key == "extra_body" and isinstance(value, dict):
                    extra_body["extra_body"] = value
                elif key not in self._PROTECTED_EXTRA_BODY_FIELDS:
                    extra_body.setdefault(key, value)
            unwrapped = True

        if unwrapped and not getattr(self, "_warned_nested_extra_body", False):
            self._warned_nested_extra_body = True
            provider_id = getattr(self, "provider_config", {}).get("id") or getattr(
                self, "model_name", "unknown"
            )
            logger.warning(
                "Detected nested 'extra_body' in custom_extra_body for provider %s; "
                "unwrapping it into top-level request parameters. Place those keys "
                "directly in custom_extra_body instead.",
                provider_id,
            )

    def _apply_provider_specific_request_overrides(
        self,
        payloads: dict[str, Any],
        extra_body: dict[str, Any],
    ) -> None:
        self._unwrap_nested_extra_body(extra_body)

        provider = self.provider_config.get("provider")
        model = str(payloads.get("model", "")).lower()

        # NVIDIA's hosted MiniMax M3 endpoint can return empty choices when
        # max_tokens is omitted (#9206). Scope the compatibility default to
        # that model; other NVIDIA models have different token limits.
        if (
            provider == "nvidia"
            and model == "minimaxai/minimax-m3"
            and "max_tokens" not in payloads
            and "max_tokens" not in extra_body
        ):
            payloads["max_tokens"] = 8192

        if provider != "ollama":
            return
        if not self._ollama_disable_thinking_enabled():
            return

        # Ollama's OpenAI-compatible endpoint reliably maps reasoning_effort=none
        # to think=false, while direct think=false passthrough is not stable.
        extra_body.pop("reasoning", None)
        extra_body.pop("think", None)
        extra_body["reasoning_effort"] = "none"

    def _normalize_request_payload(self, payloads: dict[str, Any]) -> dict[str, Any]:
        """Move unsupported parameters into extra_body without allowing overrides.

        Request-defining fields must remain owned by the provider, rather than by
        a user-configured custom body.
        """
        extra_body = {
            key: value
            for key, value in payloads.items()
            if key not in self.default_params
        }
        for key in extra_body:
            del payloads[key]

        custom_extra_body = self.provider_config.get("custom_extra_body", {})
        protected_fields = self._PROTECTED_EXTRA_BODY_FIELDS
        if isinstance(custom_extra_body, dict):
            extra_body.update(
                {
                    key: value
                    for key, value in custom_extra_body.items()
                    if key not in protected_fields
                }
            )
        self._apply_provider_specific_request_overrides(payloads, extra_body)
        for key in protected_fields:
            extra_body.pop(key, None)
        return extra_body

    async def get_models(self):
        try:
            models_str = []
            models = await retry_provider_request(
                "OpenAI",
                lambda: self.client.models.list(
                    **self._request_extra_headers_kwargs(),
                ),
            )
            models = sorted(models.data, key=lambda x: x.id)
            for model in models:
                models_str.append(model.id)
            return models_str
        except NotFoundError as e:
            raise Exception(f"获取模型列表失败：{e}")

    @staticmethod
    def _sanitize_assistant_messages(payloads: dict) -> None:
        """Normalize assistant messages and pair tool calls with their results.

        Args:
            payloads: Request payload to update in place before sending.
        """
        messages = payloads.get("messages")
        if not isinstance(messages, list):
            return

        def _is_empty(content: Any) -> bool:
            return content is None or content == "" or content == []

        # Reserve every existing tool-call ID and tool-message ID upfront so
        # generated replacement IDs can never collide with an orphan or later
        # tool message.
        reserved_tool_call_ids = _collect_reserved_tool_call_ids(messages)

        removed_assistant = object()
        ambiguous_ids_by_cleaned_index: dict[int, set[str]] = {}
        cleaned: list[Any] = []
        for idx, msg in enumerate(messages):
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                cleaned.append(msg)
                continue

            content = msg.get("content")
            tool_calls = msg.get("tool_calls")
            reasoning_content = msg.get("reasoning_content")

            if tool_calls:
                if not isinstance(tool_calls, list):
                    tool_calls = None
                    msg.pop("tool_calls", None)
                else:
                    # Drop malformed tool-call entries (non-dict or missing/empty
                    # string ID) so invalid items never reach strict providers.
                    valid_tool_calls = [
                        tc
                        for tc in tool_calls
                        if isinstance(tc, dict)
                        and isinstance(tc.get("id"), str)
                        and tc["id"]
                    ]
                    counts = Counter(tc["id"] for tc in valid_tool_calls)
                    ambiguous_ids = {
                        call_id for call_id, count in counts.items() if count > 1
                    }
                    if ambiguous_ids:
                        # A repeated ID in the same batch cannot be reliably matched
                        # to its result. Omit those calls and their results from this
                        # request without changing the saved conversation.
                        ambiguous_ids_by_cleaned_index[len(cleaned)] = ambiguous_ids
                        valid_tool_calls = [
                            tc
                            for tc in valid_tool_calls
                            if tc["id"] not in ambiguous_ids
                        ]
                    if valid_tool_calls:
                        tool_calls = valid_tool_calls
                        msg["tool_calls"] = tool_calls
                    else:
                        tool_calls = None
                        msg.pop("tool_calls", None)

            if _is_empty(content) and not tool_calls:
                if not reasoning_content:
                    # Drop assistant messages without content, tool_calls, or reasoning.
                    logger.debug(
                        f"Filtered empty assistant message at index {idx} (no content, tool_calls, or reasoning_content)"
                    )
                    # Keep a boundary so a later tool result cannot be matched
                    # to a call preceding this removed assistant message.
                    cleaned.append(removed_assistant)
                    continue
                else:
                    # Preserve reasoning-only assistant messages with an empty string
                    # placeholder to satisfy API schema validation.
                    msg["content"] = ""

            elif _is_empty(content) and tool_calls:
                msg["content"] = None

            cleaned.append(msg)

        # Drop orphaned or duplicate tool messages whose assistant(tool_calls)
        # was removed by context truncation / compression, and drop unanswered
        # tool calls along with delayed results from earlier unanswered rounds.
        used_tool_call_ids: set[str] = set()
        unresolved_original_ids: set[str] = set()
        pending_tool_call_ids: dict[str, str] = {}
        pending_assistant: dict[str, Any] | None = None
        final: list = []
        removed_tool_messages = 0
        for msg_index, msg in enumerate([*cleaned, removed_assistant]):
            role = msg.get("role") if isinstance(msg, dict) else None
            if (
                role != "tool"
                and pending_tool_call_ids
                and pending_assistant is not None
            ):
                # An assistant tool call requires a corresponding tool result.
                # Remove unanswered calls before the next message or end of input,
                # and mark their original IDs unresolved so a delayed result cannot
                # attach to a later call reusing the same original ID.
                unresolved_original_ids.update(pending_tool_call_ids.keys())
                unanswered_ids = set(pending_tool_call_ids.values())
                pending_assistant["tool_calls"] = [
                    tc
                    for tc in pending_assistant["tool_calls"]
                    if tc["id"] not in unanswered_ids
                ]
                if not pending_assistant["tool_calls"]:
                    pending_assistant.pop("tool_calls")
                    if _is_empty(pending_assistant.get("content")):
                        if pending_assistant.get("reasoning_content"):
                            pending_assistant["content"] = ""
                        elif final and final[-1] is pending_assistant:
                            final.pop()
                pending_tool_call_ids = {}
            if msg_index in ambiguous_ids_by_cleaned_index:
                unresolved_original_ids.update(
                    ambiguous_ids_by_cleaned_index[msg_index]
                )
            if msg is removed_assistant:
                continue
            if not isinstance(msg, dict):
                final.append(msg)
                pending_tool_call_ids = {}
                continue
            if role == "assistant" and msg.get("tool_calls"):
                pending_assistant = msg
                pending_tool_call_ids = {}
                tool_calls_copied = False
                for tc_idx, tc in enumerate(msg["tool_calls"]):
                    original_id = tc["id"]
                    call_id = original_id
                    if (
                        call_id in used_tool_call_ids
                        or call_id in unresolved_original_ids
                    ):
                        suffix = 0
                        call_id = f"call_astrbot_{msg_index}_{suffix}"
                        while (
                            call_id in reserved_tool_call_ids
                            or call_id in used_tool_call_ids
                        ):
                            suffix += 1
                            call_id = f"call_astrbot_{msg_index}_{suffix}"
                        if not tool_calls_copied:
                            msg["tool_calls"] = list(msg["tool_calls"])
                            tool_calls_copied = True
                        msg["tool_calls"][tc_idx] = {**tc, "id": call_id}
                    used_tool_call_ids.add(call_id)
                    if original_id in unresolved_original_ids:
                        # An earlier call with this original ID went unanswered or
                        # was omitted as ambiguous, so a raw tool message carrying
                        # original_id may be a delayed result from that earlier round.
                        pending_tool_call_ids[call_id] = call_id
                    else:
                        pending_tool_call_ids[original_id] = call_id
                final.append(msg)
            elif role == "tool":
                tool_call_id = msg.get("tool_call_id")
                if tool_call_id in pending_tool_call_ids:
                    msg["tool_call_id"] = pending_tool_call_ids.pop(tool_call_id)
                    final.append(msg)
                else:
                    removed_tool_messages += 1
            else:
                pending_tool_call_ids = {}
                final.append(msg)
        if removed_tool_messages:
            logger.debug(
                "Filtered %d orphaned or duplicate tool message(s)",
                removed_tool_messages,
            )
        payloads["messages"] = final

    def _prompt_cache_key_enabled(self) -> bool:
        """Return whether chat requests may carry an automatic prompt_cache_key."""
        configured = self.provider_config.get("enable_prompt_cache_key")
        if isinstance(configured, bool):
            return configured
        return self.provider_config.get("provider") == "openai"

    def _build_prompt_cache_key(
        self,
        payloads: dict[str, Any],
        conversation_id: str | None,
    ) -> str:
        """Build a stable hashed prompt_cache_key without leaking raw identifiers."""
        provider = self.provider_config.get("id") or self.get_model()
        prefix = None
        messages = payloads.get("messages")
        if isinstance(messages, list):
            for message in messages:
                if isinstance(message, dict) and message.get("role") in {
                    "system",
                    "developer",
                }:
                    prefix = message.get("content")
                    break
        return build_prompt_cache_key(
            provider=provider,
            conversation_id=conversation_id,
            prefix=prefix,
            salt="astrbot-chat",
        )

    @classmethod
    def _is_unsupported_prompt_cache_key_error(cls, exc: Exception) -> bool:
        """Return whether an upstream HTTP 400/422 error rejected prompt_cache_key."""
        return is_unsupported_prompt_cache_key_error(exc)

    @asynccontextmanager
    async def _open_chat_request(
        self,
        payloads: dict[str, Any],
        extra_body: dict[str, Any],
        *,
        stream: bool,
        conversation_id: str | None,
        request_max_retries: int | None,
    ) -> AsyncIterator[tuple[Any, Any]]:
        """Open a chat request with compatibility fallbacks for old endpoints.

        Standard JSON Schema ``parameters`` (including ``properties: {}``) are
        sent for zero-argument tools. If a legacy Gemini OpenAI-compatible
        endpoint rejects empty object properties with HTTP 400 before a
        response/stream is opened, retry once on shallow copies with empty
        ``parameters`` omitted.

        When an automatic ``prompt_cache_key`` is rejected with HTTP 400/422,
        retry once without it and remember the model so later requests skip it.
        An explicit ``prompt_cache_key`` in the request or ``custom_extra_body``
        disables the automatic key; ``null`` opts out and is not sent.
        """
        model_name = (
            extra_body.get("model") or payloads.get("model") or self.get_model()
        )
        client = self._request_client()
        active_payloads = payloads
        active_extra_body = extra_body

        cache_field = "prompt_cache_key"
        explicit_cache_key = (
            cache_field in active_extra_body or cache_field in active_payloads
        )
        if active_extra_body.get(cache_field, ...) is None:
            active_extra_body = {
                key: value
                for key, value in active_extra_body.items()
                if key != cache_field
            }
        elif active_payloads.get(cache_field, ...) is None:
            active_payloads = {
                key: value
                for key, value in active_payloads.items()
                if key != cache_field
            }
        auto_cache_key = False
        if (
            not explicit_cache_key
            and self._prompt_cache_key_enabled()
            and model_name not in self._unsupported_cache_key_models
        ):
            auto_cache_key = True
            active_payloads = {
                **active_payloads,
                cache_field: self._build_prompt_cache_key(
                    active_payloads,
                    conversation_id,
                ),
            }

        def _create_request():
            request_kwargs: dict[str, Any] = {
                **active_payloads,
                "stream": stream,
                "extra_body": active_extra_body,
                **self._request_extra_headers_kwargs(conversation_id),
            }
            if stream:
                request_kwargs["stream_options"] = {"include_usage": True}
            return _await_abortable(client.chat.completions.create(**request_kwargs))

        retried_omit_empty_params = False
        retried_without_cache_key = False
        while True:
            entered = False
            try:
                async with chat_request(
                    self,
                    "OpenAI",
                    model_name,
                    _create_request,
                    streaming=stream,
                    conversation_id=conversation_id,
                    max_attempts=request_max_retries,
                ) as result:
                    entered = True
                    yield result
                return
            except Exception as exc:
                if entered:
                    raise
                status_code: int | None = None
                for attr in ("status_code", "status", "code"):
                    value = getattr(exc, attr, None)
                    if isinstance(value, int) and not isinstance(value, bool):
                        status_code = value
                        break
                if status_code is None:
                    response = getattr(exc, "response", None)
                    resp_status = getattr(response, "status_code", None)
                    if isinstance(resp_status, int) and not isinstance(
                        resp_status, bool
                    ):
                        status_code = resp_status
                if status_code is None:
                    body = getattr(exc, "body", None)
                    err_obj = body.get("error") if isinstance(body, dict) else None
                    err_code = (
                        err_obj.get("code") if isinstance(err_obj, dict) else None
                    )
                    if isinstance(err_code, int) and not isinstance(err_code, bool):
                        status_code = err_code
                if (
                    auto_cache_key
                    and not retried_without_cache_key
                    and self._is_unsupported_prompt_cache_key_error(exc)
                ):
                    self._unsupported_cache_key_models.add(model_name)
                    active_payloads = {
                        key: value
                        for key, value in active_payloads.items()
                        if key != cache_field
                    }
                    auto_cache_key = False
                    retried_without_cache_key = True
                    logger.warning(
                        "Model %s rejected prompt_cache_key (HTTP %s); "
                        "retrying without prompt-cache routing.",
                        model_name,
                        status_code,
                    )
                    continue
                if (
                    retried_omit_empty_params
                    or status_code != 400
                    or not any(
                        pattern in candidate.lower()
                        for candidate in self._extract_error_text_candidates(exc)
                        for pattern in self._EMPTY_OBJECT_PROPERTIES_ERROR_PATTERNS
                    )
                ):
                    raise

                target_in_extra = isinstance(active_extra_body.get("tools"), list)
                source_tools = (
                    active_extra_body["tools"]
                    if target_in_extra
                    else active_payloads.get("tools")
                )
                if not isinstance(source_tools, list) or not source_tools:
                    raise
                fallback_tools: list[Any] = []
                changed = False
                for item in source_tools:
                    if isinstance(item, dict) and isinstance(
                        item.get("function"), dict
                    ):
                        fn = item["function"]
                        params = fn.get("parameters")
                        if "parameters" in fn and not (
                            isinstance(params, dict) and params.get("properties")
                        ):
                            fallback_tools.append(
                                {
                                    **item,
                                    "function": {
                                        k: v for k, v in fn.items() if k != "parameters"
                                    },
                                }
                            )
                            changed = True
                            continue
                    fallback_tools.append(item)
                if not changed:
                    raise

                logger.warning(
                    "Model %s rejected empty tool parameter schema (HTTP 400); "
                    "retrying once with empty parameters omitted.",
                    model_name,
                )
                if target_in_extra:
                    active_extra_body = {**active_extra_body, "tools": fallback_tools}
                else:
                    active_payloads = {**active_payloads, "tools": fallback_tools}
                retried_omit_empty_params = True

    async def _query(
        self,
        payloads: dict,
        tools: ToolSet | None,
        *,
        request_max_retries: int | None = None,
        conversation_id: str | None = None,
    ) -> LLMResponse:
        if tools:
            model = str(payloads.get("model", "")).lower()
            is_gemini = "gemini" in model
            tool_list = tools.openai_chat_completions_schema(
                omit_empty_parameter_field=False,
                flatten_null_unions=is_gemini,
            )
            if tool_list:
                payloads["tools"] = tool_list
                payloads["tool_choice"] = payloads.get("tool_choice", "auto")

        extra_body = self._normalize_request_payload(payloads)

        self._sanitize_assistant_messages(payloads)

        async with self._open_chat_request(
            payloads,
            extra_body,
            stream=False,
            conversation_id=conversation_id,
            request_max_retries=request_max_retries,
        ) as (completion, request):
            if isinstance(completion, ChatCompletion):
                usage = completion.usage
                if usage is None and completion.choices:
                    usage = getattr(completion.choices[0], "usage", None)
                if usage is not None:
                    request.usage = self._extract_usage(usage)

        if not isinstance(completion, ChatCompletion):
            raise Exception(
                f"API 返回的 completion 类型错误：{type(completion)}: {completion}。",
            )

        logger.debug(f"completion: {completion}")

        replay_origin = self.get_replay_origin(
            model=payloads.get("model"),
            extra_body=extra_body,
        )
        llm_response = await self._parse_openai_completion(
            completion,
            tools,
            replay_origin=replay_origin,
        )

        return llm_response

    async def _query_stream(
        self,
        payloads: dict,
        tools: ToolSet | None,
        *,
        request_max_retries: int | None = None,
        conversation_id: str | None = None,
    ) -> AsyncGenerator[LLMResponse]:
        """流式查询API，逐步返回结果"""
        if tools:
            model = str(payloads.get("model", "")).lower()
            is_gemini = "gemini" in model
            tool_list = tools.openai_chat_completions_schema(
                omit_empty_parameter_field=False,
                flatten_null_unions=is_gemini,
            )
            if tool_list:
                payloads["tools"] = tool_list
                payloads["tool_choice"] = payloads.get("tool_choice", "auto")

        extra_body = self._normalize_request_payload(payloads)

        self._sanitize_assistant_messages(payloads)

        llm_response = LLMResponse("assistant", is_chunk=True)

        state = OpenAIChatStreamAccumulator()

        # Some OpenAI-compatible gateways replay the full tool call `id` or
        # `function.name` on every chunk of one call, send the two fields on separate
        # frames, stream the name in fragments, or omit `index` on continuation
        # frames. Chunk fields are concatenated while accumulating, so a replayed
        # name accumulates to "readreadread" and a sparse upstream index is used as
        # a dict key that does not match the active call. Keep one slot per call,
        # forward only what has not been accumulated yet, and hand out dense
        # positions in the order the calls arrive: renumbering by upstream index is
        # impossible here because earlier frames have already been yielded.
        tool_call_slots: list[dict] = []
        slot_of_index: dict[int, dict] = {}
        slot_of_id: dict[str, dict] = {}

        async with self._open_chat_request(
            payloads,
            extra_body,
            stream=True,
            conversation_id=conversation_id,
            request_max_retries=request_max_retries,
        ) as (stream, request):
            async for chunk in stream:
                if (signal := _abort_signal.get()) is not None and signal.is_set():
                    raise asyncio.CancelledError("OpenAI stream aborted")
                choice = chunk.choices[0] if chunk.choices else None
                delta = choice.delta if choice else None
                choice_usage = getattr(choice, "usage", None)
                if reported_usage := chunk.usage or choice_usage:
                    request.usage = self._extract_usage(reported_usage)

                if delta and (dtcs := delta.tool_calls):
                    for idx, tc in enumerate(dtcs):
                        # siliconflow workaround
                        if tc.function and tc.function.arguments:
                            tc.type = "function"
                        # Fix for #6661: Add missing 'index' field to tool_call deltas
                        # Gemini and some OpenAI-compatible proxies omit this field
                        if not hasattr(tc, "index") or tc.index is None:
                            tc.index = idx
                    # Normalize the replayed identity and the sparse upstream indices,
                    # see the comment above `tool_call_slots`.
                    for tc in dtcs:
                        incoming_id = tc.id or ""
                        incoming_name = (
                            tc.function.name if tc.function and tc.function.name else ""
                        )
                        slot = slot_of_id.get(incoming_id) if incoming_id else None
                        if slot is None and tc.index is not None:
                            slot = slot_of_index.get(tc.index)
                        if slot is None and not incoming_id and not incoming_name:
                            # A continuation frame without identity belongs to the call
                            # that is still streaming.
                            slot = tool_call_slots[-1] if tool_call_slots else None
                        if (
                            slot is not None
                            and incoming_id
                            and slot["id"]
                            and not incoming_id.startswith(slot["id"])
                            and not slot["id"].startswith(incoming_id)
                        ):
                            # The same incoming index now carries a different call.
                            slot = None
                        if slot is None:
                            slot = {
                                "id": "",
                                "name": "",
                                "position": len(tool_call_slots),
                            }
                            tool_call_slots.append(slot)
                        # Forward only the part that has not been accumulated yet: a
                        # replayed value contributes nothing, a fragment is appended as
                        # it arrives.
                        id_delta = (
                            incoming_id[len(slot["id"]) :]
                            if incoming_id.startswith(slot["id"])
                            else incoming_id
                        )
                        name_delta = (
                            incoming_name[len(slot["name"]) :]
                            if incoming_name.startswith(slot["name"])
                            else incoming_name
                        )
                        slot["id"] += id_delta
                        slot["name"] += name_delta
                        if tc.index is not None:
                            slot_of_index[tc.index] = slot
                        if slot["id"]:
                            slot_of_id[slot["id"]] = slot
                        tc.index = slot["position"]
                        tc.id = id_delta
                        if tc.function:
                            tc.function.name = name_delta
                # The accumulator tolerates null-delta terminal and usage frames, so
                # pass every chunk to retain finish_reason and usage metadata.
                state.add(chunk)
                # logger.debug(f"chunk delta: {delta}")
                # handle the content delta
                reasoning = self._extract_reasoning_content(chunk)
                _y = False
                llm_response.id = chunk.id
                llm_response.reasoning_content = None
                llm_response.completion_text = ""
                if reasoning is not None:
                    llm_response.reasoning_content = reasoning
                    _y = True
                if delta and delta.content:
                    # Don't strip streaming chunks to preserve spaces between words
                    completion_text = self._normalize_content(
                        delta.content, strip=False
                    )
                    llm_response.result_chain = MessageChain(
                        chain=[Comp.Plain(completion_text)],
                    )
                    _y = True
                if reported_usage is not None:
                    llm_response.usage = request.usage
                if not chunk.usage and choice_usage:
                    # Some gateways only return usage on the choice (AstrBot #6614).
                    state.usage = choice_usage
                if _y or (delta and delta.tool_calls):
                    request.mark_first_token()
                if _y:
                    yield llm_response

        if tools is not None and state.calls and state.finish_reason is None:
            raise ToolCallArgumentError(
                "OpenAI stream ended without finish_reason while emitting tool "
                "calls; tool execution was skipped."
            )
        try:
            final_completion = state.completion()
        except Exception as e:
            raise RuntimeError(
                "Unable to construct OpenAI Chat Completions stream result"
            ) from e
        replay_origin = self.get_replay_origin(
            model=payloads.get("model"),
            extra_body=extra_body,
        )
        yield await self._parse_openai_completion(
            final_completion,
            tools,
            replay_origin=replay_origin,
        )

    def _extract_reasoning_content(
        self,
        completion: ChatCompletion | ChatCompletionChunk,
    ) -> str | None:
        """Extract reasoning content from OpenAI ChatCompletion if available."""

        def _get_reasoning_attr(obj: Any) -> str | None:
            fields_set = getattr(obj, "model_fields_set", None)
            if isinstance(fields_set, set) and self.reasoning_key in fields_set:
                attr = getattr(obj, self.reasoning_key, "")
                return "" if attr is None else str(attr)
            attr = getattr(obj, self.reasoning_key, None)
            return None if attr is None else str(attr)

        if not completion.choices:
            return None
        if isinstance(completion, ChatCompletion):
            choice = completion.choices[0]
            reasoning_attr = _get_reasoning_attr(choice.message)
        elif isinstance(completion, ChatCompletionChunk):
            delta = completion.choices[0].delta
            reasoning_attr = _get_reasoning_attr(delta)
        else:
            return None
        return reasoning_attr

    def _extract_usage(self, usage: CompletionUsage | dict) -> TokenUsage:
        if isinstance(usage, dict):
            usage = CompletionUsage.model_construct(**usage)
        details = usage.prompt_tokens_details
        if isinstance(details, dict):
            cached = details.get("cached_tokens") or 0
        else:
            cached = getattr(details, "cached_tokens", 0) or 0
        cached = cached if isinstance(cached, int) else 0
        prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
        completion_tokens = getattr(usage, "completion_tokens", 0) or 0
        return TokenUsage(
            input_other=prompt_tokens - cached,
            input_cached=cached,
            output=completion_tokens,
        )

    @staticmethod
    def _normalize_content(raw_content: Any, strip: bool = True) -> str:
        """Normalize content from various formats to plain string.

        Some LLM providers return content as list[dict] format
        like [{'type': 'text', 'text': '...'}] instead of
        plain string. This method handles both formats.

        Args:
            raw_content: The raw content from LLM response, can be str, list, dict, or other.
            strip: Whether to strip whitespace from the result. Set to False for
                   streaming chunks to preserve spaces between words.

        Returns:
            Normalized plain text string.
        """
        # Handle dict format (e.g., {"type": "text", "text": "..."})
        if isinstance(raw_content, dict):
            if "text" in raw_content:
                text_val = raw_content.get("text", "")
                return str(text_val) if text_val is not None else ""
            # For other dict formats, return empty string and log
            logger.warning(f"Unexpected dict format content: {raw_content}")
            return ""

        if isinstance(raw_content, list):
            # Check if this looks like OpenAI content-part format
            # Only process if at least one item has {'type': 'text', 'text': ...} structure
            has_content_part = any(
                isinstance(part, dict) and part.get("type") == "text"
                for part in raw_content
            )
            if has_content_part:
                text_parts = []
                for part in raw_content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        text_val = part.get("text", "")
                        # Coerce to str in case text is null or non-string
                        text_parts.append(str(text_val) if text_val is not None else "")
                return "".join(text_parts)
            # Not content-part format, return string representation
            return str(raw_content)

        if isinstance(raw_content, str):
            content = raw_content.strip() if strip else raw_content
            # Check if the string is a JSON-encoded list (e.g., "[{'type': 'text', ...}]")
            # This can happen when streaming concatenates content that was originally list format
            # Only check if it looks like a complete JSON array (requires strip for check)
            check_content = raw_content.strip()
            if (
                check_content.startswith("[")
                and check_content.endswith("]")
                and len(check_content) < 8192
            ):
                try:
                    # First try standard JSON parsing
                    parsed = json.loads(check_content)
                except json.JSONDecodeError:
                    # If that fails, try parsing as Python literal (handles single quotes)
                    # This is safer than blind replace("'", '"') which corrupts apostrophes
                    try:
                        import ast

                        parsed = ast.literal_eval(check_content)
                    except ValueError, SyntaxError, TypeError:
                        # TypeError: unhashable set elements / dict keys,
                        # e.g. "[ {{...}} ]" is parsed as a set containing a dict
                        parsed = None

                if isinstance(parsed, list):
                    # Only convert if it matches OpenAI content-part schema
                    # i.e., at least one item has {'type': 'text', 'text': ...}
                    has_content_part = any(
                        isinstance(part, dict) and part.get("type") == "text"
                        for part in parsed
                    )
                    if has_content_part:
                        text_parts = []
                        for part in parsed:
                            if isinstance(part, dict) and part.get("type") == "text":
                                text_val = part.get("text", "")
                                # Coerce to str in case text is null or non-string
                                text_parts.append(
                                    str(text_val) if text_val is not None else ""
                                )
                        if text_parts:
                            return "".join(text_parts)
            return content

        # Fallback for other types (int, float, etc.)
        return str(raw_content) if raw_content is not None else ""

    async def _parse_openai_completion(
        self,
        completion: ChatCompletion,
        tools: ToolSet | None,
        *,
        replay_origin: str | None = None,
    ) -> LLMResponse:
        """Parse OpenAI ChatCompletion into LLMResponse"""
        llm_response = LLMResponse("assistant")

        if not completion.choices:
            data = getattr(completion, "data", None)
            if isinstance(data, dict):
                try:
                    completion = ChatCompletion.model_validate(data)
                except TypeError, ValueError:
                    # Unparseable fallback data leaves choices empty and raises below.
                    pass

        if not completion.choices:
            raise EmptyModelOutputError(
                f"OpenAI completion has no choices. response_id={completion.id}"
            )
        choice = completion.choices[0]
        llm_response.finish_reason = choice.finish_reason

        # Content filter takes precedence over tool-call argument validation.
        if choice.finish_reason == "content_filter":
            raise LLMContentFilteredError(
                "OpenAI completion was blocked by content filtering."
            )

        # parse the text completion
        if choice.message.content is not None:
            completion_text = self._normalize_content(choice.message.content)
            # Some compatible providers wrap reasoning in <think> or <thinking> tags.
            reasoning_pattern = re.compile(r"<(think|thinking)>(.*?)</\1>", re.DOTALL)
            matches = reasoning_pattern.findall(completion_text)
            if matches:
                llm_response.reasoning_content = "\n".join(
                    [match[1].strip() for match in matches],
                )
                completion_text = reasoning_pattern.sub("", completion_text).strip()
            completion_text = re.sub(
                r"</(?:think|thinking)>\s*$", "", completion_text
            ).strip()
            llm_response.result_chain = MessageChain().message(completion_text)
        elif refusal := getattr(choice.message, "refusal", None):
            refusal_text = self._normalize_content(refusal)
            if refusal_text:
                llm_response.result_chain = MessageChain().message(refusal_text)

        # parse the reasoning content if any
        # the priority is higher than the <think> tag extraction
        reasoning_content = self._extract_reasoning_content(completion)
        if reasoning_content is not None:
            llm_response.reasoning_content = reasoning_content

        # parse tool calls if any
        if choice.message.tool_calls and tools is not None:
            args_ls = []
            func_name_ls = []
            tool_call_ids = []
            tool_call_extra_content_dict = {}
            tool_call_errors: dict[str, str] = {}
            seen_call_ids: set[str] = set()
            has_ambiguous_ids = False
            for tool_call in choice.message.tool_calls:
                if isinstance(tool_call, str):
                    # workaround for #1359
                    tool_call = json.loads(tool_call)
                if tools is None:
                    # 工具集未提供
                    # Should be unreachable
                    raise Exception("工具集未提供")

                if tool_call.type == "function":
                    # workaround for #1454
                    args, arg_err = parse_tool_call_arguments(
                        tool_call.function.arguments
                    )
                    raw_id = tool_call.id
                    stripped_id = raw_id.strip() if isinstance(raw_id, str) else ""
                    if not stripped_id or stripped_id in seen_call_ids:
                        has_ambiguous_ids = True
                    else:
                        seen_call_ids.add(stripped_id)
                    if arg_err is not None:
                        error_key = raw_id if isinstance(raw_id, str) else ""
                        tool_call_errors[error_key] = arg_err
                    args_ls.append(args)
                    func_name_ls.append(tool_call.function.name)
                    tool_call_ids.append(tool_call.id)

                    # Preserve extra tool-call metadata such as thought signatures.
                    extra_content = getattr(tool_call, "extra_content", None)
                    if extra_content is not None:
                        if isinstance(extra_content, dict) and isinstance(
                            extra_content.get("google"), dict
                        ):
                            origin = replay_origin or self.get_replay_origin()
                            extra_content = {
                                **extra_content,
                                "google": {
                                    **extra_content["google"],
                                    "replay_origin": origin,
                                },
                            }
                        tool_call_extra_content_dict[tool_call.id] = extra_content

            if (tool_call_errors or llm_response.is_truncated) and has_ambiguous_ids:
                raise ToolCallArgumentError(
                    "OpenAI returned truncated or invalid tool calls with empty or "
                    "duplicate tool call IDs; tool execution was skipped."
                )

            llm_response.role = "tool"
            llm_response.tools_call_args = args_ls
            llm_response.tools_call_name = func_name_ls
            llm_response.tools_call_ids = tool_call_ids
            llm_response.tools_call_extra_content = tool_call_extra_content_dict
            llm_response.tools_call_errors = tool_call_errors
        # specially handle finish reason
        llm_response.refusal = getattr(choice.message, "refusal", None)
        if choice.finish_reason in {"length", "max_tokens"}:
            llm_response.incomplete_details = {"reason": "max_output_tokens"}
        has_text_output = bool((llm_response.completion_text or "").strip())
        has_reasoning_output = bool((llm_response.reasoning_content or "").strip())
        if (
            not has_text_output
            and not has_reasoning_output
            and not llm_response.tools_call_args
        ):
            logger.error(f"OpenAI completion has no usable output: {completion}.")
            raise EmptyModelOutputError(
                "OpenAI completion has no usable output. "
                f"response_id={completion.id}, finish_reason={choice.finish_reason}"
            )

        llm_response.raw_completion = completion
        llm_response.id = completion.id
        llm_response.usage = (
            self._extract_usage(completion.usage) if completion.usage else TokenUsage()
        )

        return llm_response

    async def _prepare_chat_payload(
        self,
        prompt: str | None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        contexts: list[dict] | list[Message] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None = None,
        model: str | None = None,
        extra_user_content_parts: list[ContentPart] | None = None,
        **kwargs,
    ) -> tuple:
        """准备聊天所需的有效载荷和上下文"""
        if contexts is None:
            contexts = []
        new_record = None
        if prompt is not None:
            new_record = await self.assemble_context(
                prompt or "",
                image_urls,
                audio_urls,
                extra_user_content_parts,
            )
        context_query = [dict(m) for m in self._ensure_message_to_dicts(contexts)]
        if new_record:
            context_query.append(new_record)
        if system_prompt:
            context_query.insert(0, {"role": "system", "content": system_prompt})

        # tool calls result
        if tool_calls_result:
            if isinstance(tool_calls_result, ToolCallsResult):
                context_query.extend(tool_calls_result.to_messages())
            else:
                for tcr in tool_calls_result:
                    context_query.extend(tcr.to_messages())

        for part in context_query:
            part.pop("_no_save", None)
            # provider_state is AstrBot-internal continuation metadata. The
            # Chat Completions wire protocol does not accept it.
            part.pop("provider_state", None)

        if self._context_contains_image(context_query):
            context_query = await self._materialize_context_image_parts(context_query)

        model = model or self.get_model()

        payloads = {"messages": context_query, "model": model}
        internal_keys = {"abort_signal", "request_max_retries", "session_id"}
        payloads.update(
            {
                key: copy.deepcopy(value)
                for key, value in kwargs.items()
                if key not in internal_keys and value is not None
            }
        )

        self._finally_convert_payload(payloads)

        return payloads, context_query

    def _finally_convert_payload(self, payloads: dict) -> None:
        """Finally convert the payload. Such as think part conversion, tool inject."""
        raw_custom_extra_body = (getattr(self, "provider_config", None) or {}).get(
            "custom_extra_body"
        )
        extra_body = (
            dict(raw_custom_extra_body)
            if isinstance(raw_custom_extra_body, dict)
            else None
        )
        if extra_body is not None:
            self._unwrap_nested_extra_body(extra_body)
        effective_model = self._resolve_replay_model(
            payloads.get("model"),
            extra_body=extra_body,
        )
        model = effective_model.lower()
        is_gemini = "gemini" in model
        replay_origin = self.get_replay_origin(
            model=effective_model,
            extra_body=extra_body,
        )
        _deepseek_v4_markers = ("deepseek-v4-pro", "deepseek-v4-flash", "deepseek-v4")
        is_deepseek_v4_reasoning = (
            any(marker in model for marker in _deepseek_v4_markers)
            or "api.deepseek.com" in self.client.base_url.host
        )
        # deepseek-chat and deepseek-reasoner now point to V4 models (per official website)

        # MiMo 推理模型（MiMo-V2.5-Pro / MiMo-V2.5 / MiMo-V2-Pro / MiMo-V2-Omni / MiMo-V2-Flash）
        # 要求 assistant 历史消息必须回传 reasoning_content，否则返回 400
        mimo_reasoning_models = {
            "mimo-v2.5-pro",
            "mimo-v2.5",
            "mimo-v2-pro",
            "mimo-v2-omni",
            "mimo-v2-flash",
        }
        is_mimo_reasoning = model in mimo_reasoning_models
        for message in payloads.get("messages", []):
            if message.get("role") == "assistant" and isinstance(
                message.get("tool_calls"), list
            ):
                new_tool_calls: list | None = None
                for tc_idx, tc in enumerate(message["tool_calls"]):
                    if not isinstance(tc, dict):
                        continue
                    extra_content = tc.get("extra_content")
                    if (
                        not isinstance(extra_content, dict)
                        or "google" not in extra_content
                    ):
                        continue
                    if new_tool_calls is None:
                        new_tool_calls = list(message["tool_calls"])
                    google_extra = extra_content.get("google")
                    new_extra = {
                        k: v for k, v in extra_content.items() if k != "google"
                    }
                    if (
                        is_gemini
                        and isinstance(google_extra, dict)
                        and google_extra.get("replay_origin") == replay_origin
                    ):
                        clean_google = {
                            k: v
                            for k, v in google_extra.items()
                            if k not in {"replay_origin", "server_parts"}
                        }
                        if clean_google:
                            new_extra["google"] = clean_google
                    new_tc = dict(tc)
                    if new_extra:
                        new_tc["extra_content"] = new_extra
                    else:
                        new_tc.pop("extra_content", None)
                    new_tool_calls[tc_idx] = new_tc
                if new_tool_calls is not None:
                    message["tool_calls"] = new_tool_calls

            if message.get("role") == "assistant" and isinstance(
                message.get("content"), list
            ):
                reasoning_content = ""
                reasoning_content_present = False
                new_content = []  # not including think part
                for part in message["content"]:
                    if part.get("type") == "think":
                        reasoning_content_present = True
                        reasoning_content += str(part.get("think"))
                    else:
                        new_content.append(part)
                # Some providers (Grok, etc.) reject empty content lists.
                # When all parts were think blocks, fall back to None.
                message["content"] = new_content or None
                if reasoning_content_present:
                    message["reasoning_content"] = reasoning_content

            if (
                message.get("role") == "assistant"
                and is_deepseek_v4_reasoning
                and "reasoning_content" not in message
            ):
                # DeepSeek v4 reasoning models require the field on assistant
                # history messages, even when the reasoning content is empty.
                message["reasoning_content"] = ""

            if (
                message.get("role") == "assistant"
                and is_mimo_reasoning
                and "reasoning_content" not in message
            ):
                # MiMo 推理模型要求 assistant 历史消息回传 reasoning_content，
                # 缺失时 API 返回 400。参见 MiMo 官方文档。
                message["reasoning_content"] = ""

            # Gemini 的 function_response 要求 google.protobuf.Struct（即 JSON 对象），
            # 纯文本会触发 400 Invalid argument，需要包一层 JSON。
            if is_gemini and message.get("role") == "tool":
                content = message.get("content", "")
                if isinstance(content, str):
                    try:
                        json.loads(content)
                    except json.JSONDecodeError, ValueError:
                        message["content"] = json.dumps(
                            {"result": content}, ensure_ascii=False
                        )

    async def _handle_api_error(
        self,
        e: Exception,
        payloads: dict,
        context_query: list,
        func_tool: ToolSet | None,
        chosen_key: str,
        available_api_keys: list[str],
        retry_cnt: int,
        max_retries: int,
        image_fallback_used: bool = False,
    ) -> tuple:
        """处理API错误并尝试恢复"""
        if isinstance(e, (ToolCallArgumentError, EmptyModelOutputError)):
            raise e
        # An overflow message can mention tool support or token counts containing "429".
        if "context length" in str(e).lower():
            raise e
        if "429" in str(e):
            logger.warning("API 调用过于频繁，尝试使用其他 Key 重试。")
            # 最后一次不等待
            if retry_cnt < max_retries - 1:
                await asyncio.sleep(1)
            if chosen_key in available_api_keys:
                available_api_keys.remove(chosen_key)
            if len(available_api_keys) > 0:
                chosen_key = random.choice(available_api_keys)  # noqa: S311  # non-cryptographic jitter/identifier selection
                return (
                    False,
                    chosen_key,
                    available_api_keys,
                    payloads,
                    context_query,
                    func_tool,
                    image_fallback_used,
                )
            raise e
        if "The model is not a VLM" in str(e):  # siliconcloud
            if image_fallback_used or not self._context_contains_image(context_query):
                raise e
            # 尝试删除所有 image
            return await self._fallback_to_text_only_and_retry(
                payloads,
                context_query,
                chosen_key,
                available_api_keys,
                func_tool,
                "model_not_vlm",
                image_fallback_used=True,
            )
        if self._is_content_moderated_upload_error(e):
            if image_fallback_used or not self._context_contains_image(context_query):
                raise e
            return await self._fallback_to_text_only_and_retry(
                payloads,
                context_query,
                chosen_key,
                available_api_keys,
                func_tool,
                "image_content_moderated",
                image_fallback_used=True,
            )
        if self._is_invalid_attachment_error(e):
            if image_fallback_used or not self._context_contains_image(context_query):
                raise e
            return await self._fallback_to_text_only_and_retry(
                payloads,
                context_query,
                chosen_key,
                available_api_keys,
                func_tool,
                "invalid_attachment",
                image_fallback_used=True,
            )

        if (
            "Function calling is not enabled" in str(e)
            or ("tool" in str(e).lower() and "support" in str(e).lower())
            or ("function" in str(e).lower() and "support" in str(e).lower())
        ):
            # openai, ollama, gemini openai, siliconcloud 的错误提示与 code 不统一，只能通过字符串匹配
            logger.warning(
                f"{self.get_model()} 不支持函数工具调用，已自动去除，不影响使用。如需永久关闭，可前往 WebUI 中关闭工具调用。",
            )
            payloads.pop("tools", None)
            return (
                False,
                chosen_key,
                available_api_keys,
                payloads,
                context_query,
                None,
                image_fallback_used,
            )
        # logger.error(f"发生了错误。Provider 配置如下: {self.provider_config}")

        if is_connection_error(e):
            log_connection_failure("OpenAI", e, self.get_network_route().proxy_url)

        raise e

    def supports_native_structured_output(self) -> bool:
        return True

    async def text_chat(
        self,
        prompt=None,
        session_id=None,
        image_urls=None,
        audio_urls=None,
        func_tool=None,
        contexts=None,
        system_prompt=None,
        tool_calls_result=None,
        model=None,
        extra_user_content_parts=None,
        response_format: StructuredOutputSpec | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs,
    ) -> LLMResponse:
        ensure_native_structured_output(self, response_format)
        conversation_id = kwargs.pop("conversation_id", None)
        payloads, context_query = await self._prepare_chat_payload(
            prompt,
            image_urls,
            audio_urls,
            contexts,
            system_prompt,
            tool_calls_result,
            model=model,
            extra_user_content_parts=extra_user_content_parts,
            **kwargs,
        )
        if func_tool and not func_tool.empty():
            payloads["tool_choice"] = tool_choice
        if response_format is not None:
            payloads["response_format"] = openai_chat_response_format(response_format)

        llm_response = None
        max_retries = 3
        available_api_keys = self.api_keys.copy()
        chosen_key = random.choice(available_api_keys or [self.chosen_api_key or ""])  # noqa: S311  # non-cryptographic jitter/identifier selection
        image_fallback_used = False

        last_exception = None
        retry_cnt = 0
        query_kwargs = {}
        if conversation_id:
            query_kwargs["conversation_id"] = conversation_id
        for retry_cnt in range(max_retries):
            try:
                key_token = _request_api_key.set(chosen_key)
                abort_token = _abort_signal.set(kwargs.get("abort_signal"))
                try:
                    llm_response = await self._query(
                        payloads,
                        func_tool,
                        request_max_retries=request_max_retries,
                        **query_kwargs,
                    )
                    return llm_response
                finally:
                    _request_api_key.reset(key_token)
                    _abort_signal.reset(abort_token)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                last_exception = e
                (
                    success,
                    chosen_key,
                    available_api_keys,
                    payloads,
                    context_query,
                    func_tool,
                    image_fallback_used,
                ) = await self._handle_api_error(
                    e,
                    payloads,
                    context_query,
                    func_tool,
                    chosen_key,
                    available_api_keys,
                    retry_cnt,
                    max_retries,
                    image_fallback_used=image_fallback_used,
                )
                if success:
                    break

        if llm_response is None:
            logger.error(f"API 调用失败，重试 {max_retries} 次仍然失败。")
            if last_exception is None:
                raise Exception("未知错误")
            raise last_exception
        return llm_response

    async def text_chat_stream(
        self,
        prompt=None,
        session_id=None,
        image_urls=None,
        audio_urls=None,
        func_tool=None,
        contexts=None,
        system_prompt=None,
        tool_calls_result=None,
        model=None,
        extra_user_content_parts=None,
        response_format: StructuredOutputSpec | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs,
    ) -> AsyncGenerator[LLMResponse]:
        """流式对话，与服务商交互并逐步返回结果"""
        ensure_native_structured_output(self, response_format)
        conversation_id = kwargs.pop("conversation_id", None)
        payloads, context_query = await self._prepare_chat_payload(
            prompt,
            image_urls,
            audio_urls,
            contexts,
            system_prompt,
            tool_calls_result,
            model=model,
            extra_user_content_parts=extra_user_content_parts,
            **kwargs,
        )
        if func_tool and not func_tool.empty():
            payloads["tool_choice"] = tool_choice
        if response_format is not None:
            payloads["response_format"] = openai_chat_response_format(response_format)

        max_retries = 3
        available_api_keys = self.api_keys.copy()
        chosen_key = random.choice(available_api_keys or [self.chosen_api_key or ""])  # noqa: S311  # non-cryptographic jitter/identifier selection
        image_fallback_used = False

        last_exception = None
        retry_cnt = 0
        yielded_visible_output = False
        query_kwargs = {}
        if conversation_id:
            query_kwargs["conversation_id"] = conversation_id
        for retry_cnt in range(max_retries):
            try:
                key_token = _request_api_key.set(chosen_key)
                abort_token = _abort_signal.set(kwargs.get("abort_signal"))
                try:
                    async with aclosing(
                        self._query_stream(
                            payloads,
                            func_tool,
                            request_max_retries=request_max_retries,
                            **query_kwargs,
                        )
                    ) as responses:
                        async for response in responses:
                            if (
                                response.completion_text
                                or response.reasoning_content
                                or response.tools_call_args
                            ):
                                yielded_visible_output = True
                            yield response
                    return
                finally:
                    _request_api_key.reset(key_token)
                    _abort_signal.reset(abort_token)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if yielded_visible_output:
                    raise RuntimeError(
                        "OpenAI stream interrupted after output; it was not replayed."
                    ) from e
                last_exception = e
                (
                    success,
                    chosen_key,
                    available_api_keys,
                    payloads,
                    context_query,
                    func_tool,
                    image_fallback_used,
                ) = await self._handle_api_error(
                    e,
                    payloads,
                    context_query,
                    func_tool,
                    chosen_key,
                    available_api_keys,
                    retry_cnt,
                    max_retries,
                    image_fallback_used=image_fallback_used,
                )
                if success:
                    break

        if last_exception is not None:
            logger.error(f"API 调用失败，重试 {max_retries} 次仍然失败。")
            if last_exception is None:
                raise Exception("未知错误")
            raise last_exception

    async def _remove_image_from_context(self, contexts: list):
        """从上下文中删除所有带有 image 的记录"""
        new_contexts = []

        for context in contexts:
            if "content" in context and isinstance(context["content"], list):
                # continue
                new_content = []
                for item in context["content"]:
                    if isinstance(item, dict) and "image_url" in item:
                        continue
                    new_content.append(item)
                if not new_content:
                    # 用户只发了图片
                    new_content = [{"type": "text", "text": "[图片]"}]
                context["content"] = new_content
            new_contexts.append(context)
        return new_contexts

    def get_current_key(self) -> str:
        return getattr(self, "chosen_api_key", None) or ""

    def get_keys(self) -> list[str]:
        return self.api_keys

    def set_key(self, key) -> None:
        self.chosen_api_key = str(key)

    async def assemble_context(
        self,
        text: str,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        extra_user_content_parts: list[ContentPart] | None = None,
    ) -> dict:
        """组装成符合 OpenAI 格式的 role 为 user 的消息段"""

        # 构建内容块列表
        content_blocks = []

        # 1. 用户原始发言（OpenAI 建议：用户发言在前）
        if text:
            content_blocks.append({"type": "text", "text": text})
        elif image_urls:
            # 如果没有文本但有图片，添加占位文本
            content_blocks.append({"type": "text", "text": "[Image]"})
        elif audio_urls:
            content_blocks.append({"type": "text", "text": "[Audio]"})
        elif extra_user_content_parts:
            # 如果只有额外内容块，也需要添加占位文本
            content_blocks.append({"type": "text", "text": " "})

        # 2. 额外的内容块（系统提醒、指令等）
        if extra_user_content_parts:
            for part in extra_user_content_parts:
                if isinstance(part, TextPart):
                    content_blocks.append({"type": "text", "text": part.text})
                elif isinstance(part, ImageURLPart):
                    image_part = await self._resolve_image_part(
                        part.image_url.url,
                    )
                    if image_part:
                        content_blocks.append(image_part)
                elif isinstance(part, AudioURLPart):
                    audio_part = await self._resolve_audio_part(part.audio_url.url)
                    if audio_part:
                        content_blocks.append(audio_part)
                else:
                    raise ValueError(f"不支持的额外内容块类型: {type(part)}")

        # 3. 图片内容
        if image_urls:
            for image_url in image_urls:
                image_part = await self._resolve_image_part(image_url)
                if image_part:
                    content_blocks.append(image_part)

        if audio_urls:
            for audio_path in audio_urls:
                audio_part = await self._resolve_audio_part(audio_path)
                if audio_part:
                    content_blocks.append(audio_part)

        # 如果只有主文本且没有额外内容块和图片，返回简单格式以保持向后兼容
        if (
            text
            and not extra_user_content_parts
            and not image_urls
            and not audio_urls
            and len(content_blocks) == 1
            and content_blocks[0]["type"] == "text"
        ):
            return {"role": "user", "content": content_blocks[0]["text"]}

        # 否则返回多模态格式
        return {"role": "user", "content": content_blocks}

    async def encode_image_bs64(self, image_url: str) -> str:
        """将图片转换为 base64"""
        image_data = await self._image_ref_to_data_url(image_url, mode="strict")
        if image_data is None:
            raise RuntimeError(
                f"Failed to encode image data: {describe_media_ref(image_url)}"
            )
        return image_data

    async def terminate(self):
        if self.client:
            await self.client.close()
