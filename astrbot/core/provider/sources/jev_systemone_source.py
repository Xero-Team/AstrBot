"""TypeSafe System One HTTP adapter: https://docs.typesafe.ai/api."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from astrbot.core.config.default import JEV_SYSTEMONE_TEMPLATE
from astrbot.core.typed_decision import (
    ClassifierInput,
    ClassifierQuestion,
    ClassifierResult,
)

from ..entities import ProviderType
from ..register import register_provider_adapter
from .decision_common import (
    ClassifierHttpProvider,
    ClassifierHttpResponseError,
    encode_json_body,
    normalize_systemone_endpoint,
)

_DEFAULT_MODEL = "jev-latest"
_DEFAULT_TIMEOUT = 2.0
_DEFAULT_TOTAL_TIMEOUT = 5.0


@register_provider_adapter(
    "jev_systemone",
    "JEV System One 分类器适配器",
    provider_type=ProviderType.CLASSIFIER,
    default_config_tmpl=JEV_SYSTEMONE_TEMPLATE,
    provider_display_name="JEV System One",
)
class JevSystemOneProvider(ClassifierHttpProvider):
    """System One compatible classifier for structured decisions."""

    vendor_name = "JEV"
    log_tag = "JEV"
    error_prefix = "JEV"
    failure_message = "JEV evaluation failed"
    timeout_message = "JEV evaluation timed out"
    empty_questions_message = "JEV requires at least one typed question"
    default_model = _DEFAULT_MODEL
    default_timeout = _DEFAULT_TIMEOUT
    default_total_timeout = _DEFAULT_TOTAL_TIMEOUT
    auth_header = "Authorization"
    auth_scheme = "Bearer "
    expose_detailed_errors = False

    def __init__(
        self,
        provider_config: dict[str, Any],
        provider_settings: dict[str, Any],
    ) -> None:
        endpoint = normalize_systemone_endpoint(provider_config.get("api_base"))
        super().__init__(
            provider_config,
            provider_settings,
            endpoint=endpoint,
        )

    def _prepare_request(
        self,
        state: ClassifierInput,
        snapshot: dict[str, ClassifierQuestion],
    ) -> tuple[bytes, object]:
        payload = {
            "state": state,
            "model": self.get_model(),
            "questions": {
                name: question.model_dump(exclude_none=True)
                for name, question in snapshot.items()
            },
        }
        body = encode_json_body(
            payload,
            error_message="JEV request is not JSON serializable",
        )
        return body, snapshot

    def _parse_response(
        self,
        body: object,
        context: object,
    ) -> ClassifierResult:
        if not isinstance(body, Mapping):
            raise ClassifierHttpResponseError(
                "JEV endpoint returned an invalid response"
            )
        return ClassifierResult.model_validate(body)
