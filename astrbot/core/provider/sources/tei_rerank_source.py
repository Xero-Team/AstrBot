import asyncio
import math
from collections.abc import Mapping
from urllib.parse import urlsplit

import aiohttp

from astrbot import logger
from astrbot.core.utils.proxy_route import (
    aiohttp_request_proxy,
    create_aiohttp_session,
    resolve_proxy_route,
)

from ..entities import ProviderType, RerankResult
from ..provider import RerankProvider
from ..register import register_provider_adapter

_REQUEST_ERROR = "TEI rerank request failed"


class _RerankHTTPError(RuntimeError):
    """Sanitized rerank failure that preserves the HTTP status code."""

    def __init__(self, status_code: int) -> None:
        super().__init__(_REQUEST_ERROR)
        self.status_code = status_code


@register_provider_adapter(
    "tei_rerank",
    "HuggingFace TEI Rerank adapter",
    provider_type=ProviderType.RERANK,
)
class TEIRerankProvider(RerankProvider):
    """Rerank documents through a HuggingFace Text Embeddings Inference server."""

    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        super().__init__(provider_config, provider_settings)
        self.provider_config = provider_config
        self.provider_settings = provider_settings
        self.api_key = str(provider_config.get("rerank_api_key", "") or "").strip()
        self.base_url = (
            str(provider_config.get("rerank_api_base") or "http://127.0.0.1:8080")
            .strip()
            .rstrip("/")
        )
        self.timeout = float(provider_config.get("timeout", 20))
        self.truncate = bool(provider_config.get("tei_rerank_truncate", False))
        direction = (
            str(provider_config.get("tei_rerank_truncation_direction") or "right")
            .strip()
            .lower()
        )
        self.truncation_direction = (
            direction if direction in {"left", "right"} else "right"
        )
        self.raw_scores = bool(provider_config.get("tei_rerank_raw_scores", False))
        self.return_text = bool(provider_config.get("tei_rerank_return_text", False))
        self._route = resolve_proxy_route(
            local_config=provider_config,
            destination_host=urlsplit(self.base_url).hostname,
        )

        headers = self.request_headers.copy()
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        self.client = create_aiohttp_session(
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=self.timeout),
        )

    def _build_payload(self, query: str, documents: list[str]) -> dict:
        payload: dict = {"query": query, "texts": documents}
        if self.truncate:
            payload["truncate"] = True
            payload["truncation_direction"] = self.truncation_direction
        if self.raw_scores:
            payload["raw_scores"] = True
        if self.return_text:
            payload["return_text"] = True
        return payload

    def _parse_results(
        self,
        response_data: object,
        top_n: int | None,
    ) -> list[RerankResult]:
        if response_data is None:
            return []
        if not isinstance(response_data, list):
            raise ValueError("TEI rerank returned an invalid response shape")
        results: list[RerankResult] = []
        for item in response_data:
            if not isinstance(item, Mapping):
                raise ValueError("TEI rerank returned an invalid result item")
            score = float(item["score"])
            if not math.isfinite(score):
                raise ValueError("TEI rerank returned a non-finite score")
            results.append(
                RerankResult(
                    index=int(item["index"]),
                    relevance_score=score,
                )
            )
        if top_n is not None and top_n > 0:
            results = results[:top_n]
        return results

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int | None = None,
    ) -> list[RerankResult]:
        if not documents:
            logger.warning("TEI rerank input is empty, returning no results")
            return []
        if not query.strip():
            logger.warning("TEI rerank query is empty, returning no results")
            return []

        client = self.client
        if client is None or getattr(client, "closed", False):
            logger.error("TEI rerank client session is not available")
            raise RuntimeError(_REQUEST_ERROR)

        payload = self._build_payload(query, documents)
        try:
            async with client.post(
                f"{self.base_url}/rerank",
                json=payload,
                proxy=aiohttp_request_proxy(self._route),
                allow_redirects=False,
            ) as response:
                status = getattr(response, "status", None)
                if not isinstance(status, int):
                    raise RuntimeError(_REQUEST_ERROR)
                if not 200 <= status < 300:
                    logger.error(
                        "TEI rerank HTTP request failed with status %d", status
                    )
                    raise _RerankHTTPError(status)
                response_data = await response.json()
                return self._parse_results(response_data, top_n)
        except asyncio.CancelledError:
            raise
        except _RerankHTTPError:
            raise
        except aiohttp.ClientError as exc:
            logger.error("TEI rerank network failure: %s", type(exc).__name__)
            raise RuntimeError(_REQUEST_ERROR) from None
        except Exception as exc:
            logger.error("TEI rerank request failed: %s", type(exc).__name__)
            raise RuntimeError(_REQUEST_ERROR) from None

    async def test(self) -> None:
        client = self.client
        if client is None or getattr(client, "closed", False):
            raise RuntimeError(_REQUEST_ERROR)
        try:
            async with client.get(
                f"{self.base_url}/health",
                proxy=aiohttp_request_proxy(self._route),
                allow_redirects=False,
            ) as response:
                status = getattr(response, "status", None)
                if not isinstance(status, int) or not 200 <= status < 300:
                    logger.error(
                        "TEI rerank health check failed with status %s",
                        status if isinstance(status, int) else "unknown",
                    )
                    raise RuntimeError("TEI service health check failed")
        except asyncio.CancelledError:
            raise
        except RuntimeError:
            raise
        except aiohttp.ClientError as exc:
            logger.error("TEI rerank health check failed: %s", type(exc).__name__)
            raise RuntimeError("TEI service health check failed") from None

        result = await self.rerank("Apple", documents=["apple", "banana"])
        if not result:
            raise RuntimeError(
                "TEI Rerank provider test failed: no results returned. "
                "Please ensure a reranker model is loaded in TEI."
            )

    async def terminate(self) -> None:
        client = self.client
        self.client = None
        if client is None or getattr(client, "closed", False):
            return
        try:
            await client.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("TEI rerank client close failed: %s", type(exc).__name__)
