"""Gemini Decisions API classifier adapter (``POST /decisions``)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

from astrbot import logger
from astrbot.core.config.defaults.provider_templates_chat import (
    GEMINI_DECISION_TEMPLATE,
)
from astrbot.core.typed_decision import (
    ChoiceQuestion,
    ClassifierAnswer,
    ClassifierInput,
    ClassifierQuestion,
    ClassifierResult,
    ScoreQuestion,
)

from ..entities import ProviderType
from ..register import register_provider_adapter
from .decision_common import (
    ClassifierHttpProvider,
    ClassifierHttpResponseError,
    QuestionSpec,
    encode_json_body,
    extract_result_envelope,
    normalize_decision_endpoint,
    validate_choice_criteria,
    validate_instructions,
    validate_probability_map,
    validate_score_criteria,
)

_DEFAULT_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
_SAFETY_ERROR_CODES = (
    "safety",
    "prohibited_content",
    "blocklist",
    "image_safety",
    "content_blocked",
)


@register_provider_adapter(
    "gemini_decision",
    "Gemini Decisions 分类器适配器",
    provider_type=ProviderType.CLASSIFIER,
    default_config_tmpl=GEMINI_DECISION_TEMPLATE,
    provider_display_name="Gemini Decisions",
)
class GeminiDecisionProvider(ClassifierHttpProvider):
    """Classifier provider backed by the Gemini Decisions API."""

    vendor_name = "Gemini"
    log_tag = "Gemini Decision"
    error_prefix = "Gemini decision"
    failure_message = "Gemini decision evaluation failed"
    timeout_message = "Gemini decision evaluation timed out"
    empty_questions_message = "Gemini decision questions must not be empty"
    default_model = ""
    default_timeout = 5.0
    default_total_timeout = 10.0
    auth_header = "x-goog-api-key"
    auth_scheme = ""
    expose_detailed_errors = True

    def __init__(
        self,
        provider_config: dict[str, Any],
        provider_settings: dict[str, Any],
    ) -> None:
        endpoint = normalize_decision_endpoint(
            provider_config.get("api_base"),
            default_base=_DEFAULT_API_BASE,
        )
        super().__init__(
            provider_config,
            provider_settings,
            endpoint=endpoint,
        )

    def _build_input(self, state: ClassifierInput) -> str:
        if state is None or isinstance(state, str):
            return state or "{}"
        if isinstance(state, (dict, list)):
            try:
                return json.dumps(state, ensure_ascii=False, allow_nan=False)
            except TypeError, ValueError, UnicodeEncodeError:
                raise ValueError(
                    "Gemini decision state is not JSON serializable"
                ) from None
        raise ValueError("Gemini decision state must be a string, a dict, or a list")

    def _prepare_request(
        self,
        state: ClassifierInput,
        snapshot: dict[str, ClassifierQuestion],
    ) -> tuple[bytes, object]:
        specs: dict[str, QuestionSpec] = {}
        payload_questions: dict[str, dict[str, object]] = {}
        for index, (head, question) in enumerate(snapshot.items()):
            name = f"q{index}"
            instructions = validate_instructions(head, question.instructions)
            payload: dict[str, object] = {"instructions": instructions}
            if isinstance(question, ChoiceQuestion):
                criteria = validate_choice_criteria(head, question.criteria)
                payload.update(type="choice", criteria=criteria)
                specs[name] = QuestionSpec(
                    head=head,
                    wire_name=name,
                    kind="choice",
                    expected_keys=frozenset(criteria),
                )
            elif isinstance(question, ScoreQuestion):
                levels, legend = validate_score_criteria(head, question.criteria)
                payload.update(type="score", criteria=levels)
                specs[name] = QuestionSpec(
                    head=head,
                    wire_name=name,
                    kind="score",
                    legend=legend,
                )
            else:
                payload["type"] = "noul"
                specs[name] = QuestionSpec(
                    head=head,
                    wire_name=name,
                    kind="noul",
                )
            payload_questions[name] = payload

        body = encode_json_body(
            {
                "model": self.get_model(),
                "input": self._build_input(state),
                "questions": payload_questions,
            },
            error_message="Gemini decision request is not JSON serializable",
        )
        return body, specs

    async def _handle_error_status(
        self,
        response: Any,
    ) -> str | None:
        if response.status != 400:
            return None
        try:
            error_body = await response.json()
        except TimeoutError, asyncio.CancelledError:
            raise
        except Exception:
            error_body = None
        error = error_body.get("error") if isinstance(error_body, Mapping) else None
        if not isinstance(error, Mapping):
            return None
        code = error.get("code")
        if code in _SAFETY_ERROR_CODES:
            logger.warning("[%s] Input blocked by content filters", self.log_tag)
            return "Gemini decision input was blocked by content filters"
        if code == "invalid_request":
            logger.error("[%s] HTTP 400 (invalid_request)", self.log_tag)
            return "Gemini decision endpoint returned HTTP 400 (invalid_request)"
        return None

    def _parse_response(
        self,
        body: object,
        context: object,
    ) -> ClassifierResult:
        assert isinstance(context, dict)
        specs: dict[str, QuestionSpec] = context
        if not isinstance(body, Mapping):
            raise ClassifierHttpResponseError(
                f"{self.error_prefix} endpoint returned an invalid response"
            )
        raw_answers = body.get("answers")
        if not isinstance(raw_answers, Mapping) or set(raw_answers) != set(specs):
            raise ClassifierHttpResponseError(
                f"{self.error_prefix} endpoint returned missing or unknown answers"
            )

        answers: dict[str, ClassifierAnswer] = {}
        for name, spec in specs.items():
            raw_answer = raw_answers[name]
            if not isinstance(raw_answer, Mapping):
                raise self._invalid_answer("decision")
            if spec.kind == "noul":
                answers[spec.head] = self._require_noul(
                    raw_answer.get("noul") if raw_answer.get("type") == "noul" else None
                )
            elif spec.kind == "choice":
                probabilities = (
                    validate_probability_map(
                        raw_answer.get("probabilities"),
                        spec.expected_keys,
                    )
                    if raw_answer.get("type") == "choice"
                    else None
                )
                answers[spec.head] = self._require_choice(
                    raw_answer.get("choice"),
                    raw_answer.get("confidence"),
                    probabilities,
                )
            elif spec.legend is not None:
                probabilities = (
                    validate_probability_map(
                        raw_answer.get("probabilities"),
                        spec.legend.keys(),
                    )
                    if raw_answer.get("type") == "score"
                    else None
                )
                answers[spec.head] = self._require_score(
                    raw_answer.get("score"),
                    raw_answer.get("confidence"),
                    spec.legend,
                    probabilities,
                )

        model, usage = extract_result_envelope(
            body,
            error_prefix=self.error_prefix,
        )
        return ClassifierResult(model=model, answers=answers, usage=usage)
