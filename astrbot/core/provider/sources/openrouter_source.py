from typing import Any

from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

from ..register import register_provider_adapter
from .openai_chat_completions_source import ProviderOpenAIChatCompletions


@register_provider_adapter(
    "openrouter_chat_completion", "OpenRouter Chat Completion Provider Adapter"
)
class ProviderOpenRouter(ProviderOpenAIChatCompletions):
    def __init__(
        self,
        provider_config: dict,
        provider_settings: dict,
    ) -> None:
        super().__init__(provider_config, provider_settings)
        # Reference to: https://openrouter.ai/docs/api/reference/overview#headers
        custom_headers = dict(getattr(self.client, "_custom_headers", {}))
        custom_headers["HTTP-Referer"] = "https://github.com/AstrBotDevs/AstrBot"
        custom_headers["X-OpenRouter-Title"] = "AstrBot"
        custom_headers["X-OpenRouter-Categories"] = "general-chat,personal-agent"
        self.client._custom_headers = custom_headers
        self.reasoning_key = "reasoning"

    def _apply_provider_specific_request_overrides(
        self,
        payloads: dict[str, Any],
        extra_body: dict[str, Any],
    ) -> None:
        """Apply OpenRouter defaults while preserving explicit user settings.

        Args:
            payloads: Request payload dictionary.
            extra_body: Additional provider-specific request arguments.
        """
        super()._apply_provider_specific_request_overrides(payloads, extra_body)
        effective_model = self._resolve_replay_model(
            payloads.get("model"),
            extra_body=extra_body,
        ).lower()
        if effective_model.startswith("anthropic/"):
            if "cache_control" in extra_body:
                if extra_body["cache_control"] is None:
                    extra_body.pop("cache_control", None)
            else:
                extra_body["cache_control"] = {"type": "ephemeral"}

    def _extract_reasoning_content(
        self, completion: ChatCompletion | ChatCompletionChunk
    ) -> str | None:
        reasoning = super()._extract_reasoning_content(completion)
        if (
            reasoning
            or not isinstance(completion, ChatCompletion)
            or not completion.choices
        ):
            return reasoning

        details = getattr(completion.choices[0].message, "reasoning_details", None)
        if not isinstance(details, list):
            return reasoning

        parts: list[str] = []
        previous_type = None
        for detail in details:
            if not isinstance(detail, dict):
                continue
            detail_type = detail.get("type")
            if detail_type == "reasoning.summary":
                text = detail.get("summary")
            elif detail_type == "reasoning.text":
                text = detail.get("text")
            else:
                continue
            if isinstance(text, str) and text:
                if (
                    parts
                    and detail_type != previous_type
                    and not parts[-1][-1].isspace()
                    and not text[0].isspace()
                ):
                    parts.append("\n\n")
                parts.append(text)
                previous_type = detail_type
        return "".join(parts) if parts else reasoning
