import asyncio
import math
import os
from functools import partial
from http import HTTPStatus
from typing import Any
from urllib.parse import urlsplit

import requests
from dashscope import MultiModalEmbedding, TextEmbedding

from astrbot import logger
from astrbot.core.utils.proxy_route import resolve_proxy_route

from ..entities import ProviderType
from ..provider import EmbeddingProvider
from ..register import register_provider_adapter

_DEFAULT_API_BASE = "https://dashscope.aliyuncs.com/api/v1"
_DEFAULT_MODEL = "text-embedding-v4"
_REQUEST_ERROR = "DashScope Embedding request failed"


@register_provider_adapter(
    "dashscope_embedding",
    "DashScope Embedding provider adapter",
    provider_type=ProviderType.EMBEDDING,
)
class DashScopeEmbeddingProvider(EmbeddingProvider):
    """Embed text with the native DashScope SDK.

    Text models call ``TextEmbedding`` and multimodal embedding models call
    ``MultiModalEmbedding`` with each text wrapped in a content dict.
    """

    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        super().__init__(provider_config, provider_settings)
        self.provider_config = provider_config

        self.api_key = str(
            provider_config.get("embedding_api_key")
            or os.getenv("DASHSCOPE_API_KEY", "")
        ).strip()
        if not self.api_key:
            raise ValueError("DashScope Embedding API Key is required.")

        self.base_url = str(
            provider_config.get("embedding_api_base") or _DEFAULT_API_BASE
        ).strip()
        self.model = str(
            provider_config.get("embedding_model") or _DEFAULT_MODEL
        ).strip()
        self.set_model(self.model)

    async def get_embedding(self, text: str) -> list[float]:
        embeddings = await self.get_embeddings([text])
        return embeddings[0] if embeddings else []

    def _is_multimodal_model(self) -> bool:
        return (
            "vl-embedding" in self.model
            or self.model.startswith("multimodal-embedding")
            or self.model.startswith("tongyi-embedding-vision")
        )

    def _request_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "base_address": self.base_url,
            "headers": self.request_headers.copy(),
        }
        dimensions = self.get_dim()
        if dimensions > 0:
            kwargs["dimension"] = dimensions
        return kwargs

    def _create_session(self) -> requests.Session:
        route = resolve_proxy_route(
            local_config=self.provider_config,
            destination_host=urlsplit(self.base_url).hostname,
        )
        session = requests.Session()
        session.trust_env = False
        if route.proxy_url:
            session.proxies = {
                "http": route.proxy_url,
                "https": route.proxy_url,
            }
        return session

    def _call_sdk(
        self,
        text: list[str],
        *,
        is_multimodal: bool,
        kwargs: dict[str, Any],
    ) -> Any:
        session = self._create_session()
        try:
            call_kwargs = {**kwargs, "api_key": self.api_key, "session": session}
            if is_multimodal:
                return MultiModalEmbedding.call(
                    model=self.model,
                    input=[{"text": item} for item in text],
                    **call_kwargs,
                )
            return TextEmbedding.call(
                model=self.model,
                input=text,
                **call_kwargs,
            )
        finally:
            session.close()

    def _parse_response(self, response: Any, expected_count: int) -> list[list[float]]:
        status = getattr(response, "status_code", None)
        if status != HTTPStatus.OK:
            logger.error(
                "DashScope Embedding request failed with status %s",
                status if isinstance(status, int) else "unknown",
            )
            if isinstance(status, int):
                raise RuntimeError(f"{_REQUEST_ERROR} (HTTP {status})")
            raise RuntimeError(_REQUEST_ERROR)

        output = getattr(response, "output", None)
        raw_embeddings = (
            output.get("embeddings", []) if isinstance(output, dict) else []
        )
        if (
            not isinstance(raw_embeddings, list)
            or len(raw_embeddings) != expected_count
        ):
            logger.error("DashScope Embedding returned an invalid embedding count")
            raise RuntimeError(_REQUEST_ERROR)

        def _index(item: dict) -> int:
            value = item.get("text_index")
            if value is None:
                value = item.get("index", 0)
            return int(value)

        try:
            items = sorted(raw_embeddings, key=_index)
            embeddings: list[list[float]] = []
            for item in items:
                if not isinstance(item, dict):
                    raise TypeError("embedding item must be a mapping")
                raw_vector = item.get("embedding")
                if not isinstance(raw_vector, list) or not raw_vector:
                    raise ValueError("embedding vector is missing or empty")
                vector = [float(value) for value in raw_vector]
                if not all(math.isfinite(value) for value in vector):
                    raise ValueError("embedding vector contains non-finite values")
                embeddings.append(vector)
            return embeddings
        except Exception as exc:
            logger.error(
                "DashScope Embedding response parsing failed: %s",
                type(exc).__name__,
            )
            raise RuntimeError(_REQUEST_ERROR) from None

    async def get_embeddings(self, text: list[str]) -> list[list[float]]:
        if not text:
            return []

        is_multimodal = self._is_multimodal_model()
        kwargs = self._request_kwargs()
        try:
            response = await asyncio.to_thread(
                partial(self._call_sdk, is_multimodal=is_multimodal, kwargs=kwargs),
                text,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("DashScope Embedding request failed: %s", type(exc).__name__)
            raise RuntimeError(_REQUEST_ERROR) from None
        return self._parse_response(response, len(text))
