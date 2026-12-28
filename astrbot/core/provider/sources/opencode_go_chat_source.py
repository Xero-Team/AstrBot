from typing import Any

from ..register import register_provider_adapter
from .openai_chat_completions_source import ProviderOpenAIChatCompletions
from .opencode_go_common import (
    OPENCODE_GO_CHAT_API_BASE,
    OPENCODE_GO_USER_AGENT,
    OpenCodeGoSessionMixin,
    apply_default_user_agent,
    resolve_opencode_go_models_url,
)
from .request_retry import retry_provider_request


@register_provider_adapter(
    "opencode_go_chat_completion",
    "OpenCode Go Chat Completions Provider Adapter",
)
class ProviderOpenCodeGoChat(OpenCodeGoSessionMixin, ProviderOpenAIChatCompletions):
    def __init__(
        self,
        provider_config: dict,
        provider_settings: dict,
    ) -> None:
        merged_provider_config = dict(provider_config)
        merged_provider_config["api_base"] = (
            merged_provider_config.get("api_base") or ""
        ).strip() or OPENCODE_GO_CHAT_API_BASE
        raw_keys = merged_provider_config.get("key")
        if isinstance(raw_keys, list):
            merged_provider_config["key"] = [
                key.strip() for key in raw_keys if isinstance(key, str) and key.strip()
            ]
        merged_provider_config = apply_default_user_agent(
            merged_provider_config,
            OPENCODE_GO_USER_AGENT,
        )
        super().__init__(merged_provider_config, provider_settings)

    def _models_headers(self) -> dict[str, str]:
        headers = {
            str(key): str(value) for key, value in (self.custom_headers or {}).items()
        }
        for key, value in (self._request_extra_headers() or {}).items():
            headers[key] = value
        api_key = next(
            (
                key.strip()
                for key in self.api_keys
                if isinstance(key, str) and key.strip()
            ),
            "",
        )
        if not api_key and isinstance(self.chosen_api_key, str):
            api_key = self.chosen_api_key.strip()
        if api_key and not any(key.lower() == "authorization" for key in headers):
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    async def get_models(self) -> list[str]:
        url = resolve_opencode_go_models_url(str(self.client.base_url))
        http_client = self.client._client

        async def fetch() -> Any:
            response = await http_client.get(
                url,
                headers=self._models_headers(),
                timeout=15,
            )
            response.raise_for_status()
            return response.json()

        data = await retry_provider_request("OpenCodeGo", fetch)
        raw_models = data.get("data") if isinstance(data, dict) else None
        if not isinstance(raw_models, list):
            return []
        return sorted(
            {
                model_id.strip()
                for model in raw_models
                if isinstance(model, dict)
                and isinstance(model_id := model.get("id"), str)
                and model_id.strip()
                and model.get("type") in (None, "chat")
            }
        )
