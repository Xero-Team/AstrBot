"""OpenAI Decisions API classifier adapter (``POST /decisions``)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from astrbot import logger
from astrbot.core.config.defaults.provider_templates_chat import (
    OPENAI_DECISION_TEMPLATE,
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

_DEFAULT_API_BASE = "https://api.openai.com/v1"


def _extract_list_probabilities(
    raw_probabilities: object,
    *,
    expect_int_value: bool = False,
) -> dict[str, object] | None:
    if not isinstance(raw_probabilities, list):
        return None
    mapped: dict[str, object] = {}
    for entry in raw_probabilities:
        if not isinstance(entry, Mapping):
            return None
        value = entry.get("value")
        if expect_int_value:
            if not isinstance(value, int) or isinstance(value, bool):
                return None
            key = str(value)
        elif not isinstance(value, str):
            return None
        else:
            key = value
        if key in mapped:
            return None
        mapped[key] = entry.get("probability")
    return mapped


@register_provider_adapter(
    "openai_decision",
    "OpenAI Decisions 分类器适配器",
    provider_type=ProviderType.CLASSIFIER,
    default_config_tmpl=OPENAI_DECISION_TEMPLATE,
    provider_display_name="OpenAI Decisions",
)
class OpenAIDecisionProvider(ClassifierHttpProvider):
    """Classifier provider backed by the OpenAI Decisions API."""

    vendor_name = "OpenAI"
    log_tag = "OpenAI Decision"
    error_prefix = "OpenAI decision"
    failure_message = "OpenAI decision evaluation failed"
    timeout_message = "OpenAI decision evaluation timed out"
    empty_questions_message = "OpenAI decision questions must not be empty"
    default_model = ""
    default_timeout = 5.0
    default_total_timeout = 10.0
    auth_header = "Authorization"
    auth_scheme = "Bearer "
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

    def _prepare_request(
        self,
        state: ClassifierInput,
        snapshot: dict[str, ClassifierQuestion],
    ) -> tuple[bytes, object]:
        request_input = self._build_input(state)
        specs: dict[str, QuestionSpec] = {}
        payload_questions: list[dict[str, object]] = []
        for index, (head, question) in enumerate(snapshot.items()):
            name = f"q{index}"
            instructions = validate_instructions(head, question.instructions)
            if isinstance(question, ChoiceQuestion):
                criteria = validate_choice_criteria(head, question.criteria)
                payload_questions.append(
                    {
                        "type": "choice",
                        "name": name,
                        "instructions": instructions,
                        "choices": [
                            {"value": option_id, "description": description}
                            for option_id, description in criteria.items()
                        ],
                    }
                )
                specs[name] = QuestionSpec(
                    head=head,
                    wire_name=name,
                    kind="choice",
                    expected_keys=frozenset(criteria),
                )
            elif isinstance(question, ScoreQuestion):
                levels, legend = validate_score_criteria(head, question.criteria)
                payload_questions.append(
                    {
                        "type": "score",
                        "name": name,
                        "instructions": instructions,
                        "levels": [
                            {"label": str(level_index), "description": level}
                            for level_index, level in enumerate(levels)
                        ],
                    }
                )
                specs[name] = QuestionSpec(
                    head=head,
                    wire_name=name,
                    kind="score",
                    legend=legend,
                )
            else:
                payload_questions.append(
                    {
                        "type": "predicate",
                        "name": name,
                        "instructions": instructions,
                    }
                )
                specs[name] = QuestionSpec(
                    head=head,
                    wire_name=name,
                    kind="noul",
                )

        body = encode_json_body(
            {
                "model": self.get_model(),
                "input": request_input,
                "questions": payload_questions,
            },
            error_message="OpenAI decision state is not JSON serializable",
        )
        return body, specs

    def _build_input(self, state: ClassifierInput) -> object:
        if state is None or isinstance(state, str):
            return state or ""
        if isinstance(state, (dict, list)):
            if isinstance(state, dict) or all(isinstance(item, dict) for item in state):
                return [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_json", "data": state}],
                    }
                ]
            try:
                return json.dumps(state, ensure_ascii=False, allow_nan=False)
            except TypeError, ValueError, UnicodeEncodeError:
                raise ValueError(
                    "OpenAI decision state is not JSON serializable"
                ) from None
        raise ValueError("OpenAI decision state must be a string, a dict, or a list")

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
        if not isinstance(raw_answers, list):
            logger.warning("[%s] Invalid response", self.log_tag)
            raise ClassifierHttpResponseError(
                f"{self.error_prefix} endpoint returned an invalid response"
            )

        answers_by_name: dict[str, Mapping[str, object]] = {}
        for raw_answer in raw_answers:
            if not isinstance(raw_answer, Mapping):
                logger.warning("[%s] Invalid response", self.log_tag)
                raise ClassifierHttpResponseError(
                    f"{self.error_prefix} endpoint returned an invalid response"
                )
            name = raw_answer.get("name")
            if (
                not isinstance(name, str)
                or name not in specs
                or name in answers_by_name
            ):
                logger.warning(
                    "[%s] Unknown or duplicate answer name",
                    self.log_tag,
                )
                raise ClassifierHttpResponseError(
                    f"{self.error_prefix} endpoint returned an unknown "
                    "or duplicate answer name"
                )
            answers_by_name[name] = raw_answer

        answers: dict[str, ClassifierAnswer] = {}
        for name, spec in specs.items():
            raw_answer = answers_by_name.get(name)
            if raw_answer is None:
                logger.warning("[%s] Missing answer for %s", self.log_tag, spec.head)
                raise ClassifierHttpResponseError(
                    f"{self.error_prefix} endpoint returned no answer for {spec.head}"
                )
            answer_type = raw_answer.get("type")
            if answer_type == "refusal":
                logger.warning(
                    "[%s] Model refused question %s",
                    self.log_tag,
                    spec.head,
                )
                raise ClassifierHttpResponseError(
                    f"{self.error_prefix} model refused question {spec.head}"
                )
            if spec.kind == "noul":
                probability = (
                    raw_answer.get("probability")
                    if answer_type == "predicate"
                    else None
                )
                answers[spec.head] = self._require_noul(probability)
                continue

            expected_keys = (
                spec.legend.keys()
                if spec.kind == "score" and spec.legend is not None
                else spec.expected_keys
            )
            prob_map = (
                _extract_list_probabilities(
                    raw_answer.get("probabilities"),
                    expect_int_value=spec.kind == "score",
                )
                if answer_type == spec.kind
                else None
            )
            probabilities = (
                validate_probability_map(prob_map, expected_keys)
                if prob_map is not None
                else None
            )
            if spec.kind == "score" and spec.legend is not None:
                answers[spec.head] = self._require_score(
                    raw_answer.get("score"),
                    raw_answer.get("confidence"),
                    spec.legend,
                    probabilities,
                )
            else:
                answers[spec.head] = self._require_choice(
                    raw_answer.get("choice"),
                    raw_answer.get("confidence"),
                    probabilities,
                )

        model, usage = extract_result_envelope(
            body,
            error_prefix=self.error_prefix,
        )
        return ClassifierResult(model=model, answers=answers, usage=usage)
