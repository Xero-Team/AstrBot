"""Shared aiohttp transport and validation for classifier HTTP adapters."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any, Literal, TypeGuard
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from pydantic import ValidationError

from astrbot import logger
from astrbot.core.typed_decision import (
    ChoiceAnswer,
    ChoiceQuestion,
    ClassifierInput,
    ClassifierQuestion,
    ClassifierResult,
    ClassifierUsage,
    NoulAnswer,
    NoulQuestion,
    ScoreAnswer,
    ScoreQuestion,
)
from astrbot.core.utils.proxy_route import (
    aiohttp_request_proxy,
    create_aiohttp_session,
)

from ..provider import ClassifierProvider

DEFAULT_DECISION_TIMEOUT = 5.0
DEFAULT_DECISION_TOTAL_TIMEOUT = 10.0
DEFAULT_DECISION_MAX_CONCURRENCY = 4
DEFAULT_DECISION_MAX_ATTEMPTS = 3
DEFAULT_DECISION_RETRY_DELAY = 0.5

RETRYABLE_DECISION_STATUSES = frozenset({429, 529})


class ClassifierHttpResponseError(ValueError):
    """A safe-to-surface classifier endpoint failure with a static message."""

    def __init__(self, message: str, *, expose: bool = False) -> None:
        super().__init__(message)
        self.expose = expose


def parse_positive_number(
    value: object,
    *,
    field_name: str,
    integer: bool = False,
) -> int | float:
    """Parse a positive number while rejecting booleans and non-finite values."""
    kind = "an integer greater than 0" if integer else "a finite number greater than 0"
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{field_name} must be {kind}")
    if integer and isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{field_name} must be {kind}")
    try:
        parsed: int | float = int(value) if integer else float(value)
    except ValueError, OverflowError:
        raise ValueError(f"{field_name} must be {kind}") from None
    if (isinstance(parsed, float) and not math.isfinite(parsed)) or parsed <= 0:
        raise ValueError(f"{field_name} must be {kind}")
    return parsed


def _validate_https_base(api_base: object, *, default_base: str) -> str:
    text = str(api_base or "").strip() or default_base
    if not text:
        raise ValueError("classifier api_base is required")
    try:
        parsed = urlsplit(text)
        _ = parsed.port
    except ValueError:
        raise ValueError("classifier api_base URL is invalid") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError(
            "classifier api_base must be an HTTPS URL without credentials or fragment"
        )
    return text


def normalize_decision_endpoint(api_base: object, *, default_base: str) -> str:
    """Resolve an HTTPS API base and append ``/decisions`` when absent.

    Args:
        api_base: Configured API base URL, or empty to use ``default_base``.
        default_base: Fallback API base URL.

    Returns:
        Normalized endpoint URL preserving query parameters.
    """
    raw = _validate_https_base(api_base, default_base=default_base)
    parsed = urlsplit(raw)
    path = parsed.path.rstrip("/")
    if not path.endswith("/decisions"):
        path += "/decisions"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))


def normalize_systemone_endpoint(
    api_base: object,
    *,
    default_base: str = "",
) -> str:
    """Normalize a System One API base using the upstream endpoint rule.

    A base with a trailing slash or an existing ``/systemone`` suffix is kept
    without the trailing slash; otherwise ``/systemone`` is appended.
    """
    raw = _validate_https_base(api_base, default_base=default_base)
    parsed = urlsplit(raw)
    if parsed.query:
        raise ValueError("classifier api_base must not include a query string")
    stripped = raw.rstrip("/")
    if raw.endswith("/") or stripped.endswith("/systemone"):
        return stripped
    return f"{stripped}/systemone"


def snapshot_questions(
    questions: Mapping[str, ClassifierQuestion],
) -> dict[str, ClassifierQuestion]:
    """Copy typed questions before awaiting network I/O."""
    snapshot: dict[str, ClassifierQuestion] = {}
    for name, question in questions.items():
        if not isinstance(question, (NoulQuestion, ChoiceQuestion, ScoreQuestion)):
            raise ValueError(
                f"question {name} must use a typed classifier question model"
            )
        snapshot[name] = question.model_copy(deep=True)
    return snapshot


def classifier_value_to_text(
    value: object,
    *,
    error_message: str,
) -> str:
    """Convert a classifier input value into instruction or criteria text."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except TypeError, ValueError, UnicodeEncodeError:
        raise ValueError(error_message) from None


def validate_instructions(head: str, instructions: object) -> str:
    """Serialize and validate non-empty question instructions."""
    text = classifier_value_to_text(
        instructions,
        error_message=f"question {head} instructions are not JSON serializable",
    ).strip()
    if not text:
        raise ValueError(f"question {head} requires non-empty instructions")
    return text


def validate_choice_criteria(
    head: str,
    criteria: object,
) -> dict[str, str]:
    """Validate choice option IDs and stringify their descriptions."""
    if not isinstance(criteria, Mapping) or len(criteria) < 2:
        raise ValueError(f"question {head} requires at least two criteria entries")
    validated: dict[str, str] = {}
    for option_id, description in criteria.items():
        if not isinstance(option_id, str) or not option_id.strip():
            raise ValueError(f"question {head} has invalid choice criteria")
        validated[option_id] = classifier_value_to_text(
            description,
            error_message=f"question {head} has invalid choice criteria",
        )
    return validated


def validate_score_criteria(
    head: str,
    criteria: object,
) -> tuple[list[str], dict[str, str]]:
    """Validate ordered score level descriptions and return ``(levels, legend)``."""
    if not isinstance(criteria, list) or len(criteria) < 2:
        raise ValueError(f"question {head} requires at least two criteria entries")
    levels: list[str] = []
    for level in criteria:
        text = classifier_value_to_text(
            level,
            error_message=f"question {head} has invalid score criteria",
        )
        if not text.strip():
            raise ValueError(
                f"question {head} requires at least two non-empty criteria entries"
            )
        levels.append(text)
    legend = {str(index): level for index, level in enumerate(levels)}
    return levels, legend


def encode_json_body(
    payload: Mapping[str, object],
    *,
    error_message: str,
) -> bytes:
    """Serialize a request payload as strict UTF-8 JSON bytes."""
    try:
        return json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except TypeError, ValueError, UnicodeEncodeError:
        raise ValueError(error_message) from None


def is_finite_number(value: object) -> TypeGuard[int | float]:
    """Return True for finite int/float values, excluding booleans."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and (isinstance(value, int) or math.isfinite(value))
    )


def is_unit_number(value: object) -> TypeGuard[int | float]:
    """Return True for finite numeric values within ``[0, 1]``."""
    return is_finite_number(value) and 0 <= value <= 1


def validate_probability_map(
    raw_probabilities: object,
    expected_keys: AbstractSet[str],
) -> dict[str, float] | None:
    """Validate a probability mapping against exact expected keys and unit bounds."""
    if not isinstance(raw_probabilities, Mapping) or len(raw_probabilities) != len(
        expected_keys
    ):
        return None
    probabilities: dict[str, float] = {}
    for key, value in raw_probabilities.items():
        if (
            not isinstance(key, str)
            or key not in expected_keys
            or not is_unit_number(value)
        ):
            return None
        probabilities[key] = float(value)
    return probabilities


def build_noul_answer(probability: object) -> NoulAnswer | None:
    """Validate and construct a noul answer from a probability value."""
    if not is_unit_number(probability):
        return None
    return NoulAnswer(type="noul", noul=float(probability))


def build_choice_answer(
    choice: object,
    confidence: object,
    probabilities: Mapping[str, float] | None,
) -> ChoiceAnswer | None:
    """Validate and construct a choice answer."""
    if (
        not isinstance(choice, str)
        or not is_unit_number(confidence)
        or probabilities is None
        or choice not in probabilities
    ):
        return None
    try:
        return ChoiceAnswer(
            type="choice",
            choice=choice,
            probabilities=dict(probabilities),
            confidence=float(confidence),
        )
    except ValidationError:
        return None


def build_score_answer(
    score: object,
    confidence: object,
    legend: Mapping[str, str],
    probabilities: Mapping[str, float] | None,
) -> ScoreAnswer | None:
    """Validate and construct a score answer."""
    if (
        not is_finite_number(score)
        or not 0 <= score <= len(legend) - 1
        or not is_unit_number(confidence)
        or probabilities is None
    ):
        return None
    try:
        return ScoreAnswer(
            type="score",
            score=float(score),
            legend=dict(legend),
            probabilities=dict(probabilities),
            confidence=float(confidence),
        )
    except ValidationError:
        return None


def extract_result_envelope(
    body: Mapping[str, object],
    *,
    error_prefix: str,
) -> tuple[str, ClassifierUsage]:
    """Extract the response ``model`` and token usage without fabricating values."""
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ClassifierHttpResponseError(f"{error_prefix} response is missing model")
    raw_usage = body.get("usage")
    if not isinstance(raw_usage, Mapping):
        raise ClassifierHttpResponseError(f"{error_prefix} response is missing usage")
    input_tokens = raw_usage.get("input_tokens")
    output_tokens = raw_usage.get("output_tokens")
    if not _is_nonnegative_int(input_tokens) or not _is_nonnegative_int(output_tokens):
        raise ClassifierHttpResponseError(f"{error_prefix} response has invalid usage")
    try:
        usage = ClassifierUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
    except ValidationError:
        raise ClassifierHttpResponseError(
            f"{error_prefix} response has invalid usage"
        ) from None
    return model.strip(), usage


def _is_nonnegative_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(frozen=True, slots=True)
class QuestionSpec:
    """Snapshotted question metadata used to validate a provider response."""

    head: str
    wire_name: str
    kind: Literal["noul", "choice", "score"]
    expected_keys: AbstractSet[str] = frozenset()
    legend: Mapping[str, str] | None = None


class ClassifierHttpProvider(ClassifierProvider):
    """Shared aiohttp transport, concurrency, timeout, and retry for classifiers."""

    vendor_name = "Classifier"
    log_tag = "Classifier"
    error_prefix = "classifier decision"
    failure_message = "Classifier decision evaluation failed"
    timeout_message = "Classifier decision evaluation timed out"
    empty_questions_message = "Classifier questions must not be empty"
    default_model = ""
    default_timeout = DEFAULT_DECISION_TIMEOUT
    default_total_timeout = DEFAULT_DECISION_TOTAL_TIMEOUT
    auth_header = "Authorization"
    auth_scheme = "Bearer "
    expose_detailed_errors = False

    def __init__(
        self,
        provider_config: dict[str, Any],
        provider_settings: dict[str, Any],
        *,
        endpoint: str,
    ) -> None:
        super().__init__(provider_config, provider_settings)
        self.endpoint = endpoint
        raw_model = provider_config.get("model")
        if raw_model is not None and not isinstance(raw_model, str):
            raise ValueError(f"{self.vendor_name} model must be a string")
        model = (raw_model or "").strip() or self.default_model
        if not model:
            raise ValueError(f"{self.vendor_name} requires a model")
        api_key = self._require_api_key(provider_config.get("key"))
        self.timeout = float(
            parse_positive_number(
                provider_config.get("timeout", self.default_timeout),
                field_name="timeout",
            )
        )
        self.total_timeout = float(
            parse_positive_number(
                provider_config.get("total_timeout", self.default_total_timeout),
                field_name="total_timeout",
            )
        )
        self.max_concurrency = int(
            parse_positive_number(
                provider_config.get(
                    "max_concurrency",
                    DEFAULT_DECISION_MAX_CONCURRENCY,
                ),
                field_name="max_concurrency",
                integer=True,
            )
        )
        self.request_semaphore = asyncio.Semaphore(self.max_concurrency)
        self.set_model(model)
        headers = {
            name: value
            for name, value in self.request_headers.items()
            if name.lower() != self.auth_header.lower()
        }
        headers[self.auth_header] = f"{self.auth_scheme}{api_key}"
        headers["Content-Type"] = "application/json"
        self.client = create_aiohttp_session(
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=self.timeout),
        )

    def _require_api_key(self, value: object) -> str:
        if (
            not isinstance(value, list)
            or not value
            or not isinstance(value[0], str)
            or not value[0].strip()
        ):
            raise ValueError(f"{self.vendor_name} requires an API key")
        return value[0].strip()

    def _http_error_message(self, status: int) -> str:
        return f"{self.error_prefix} endpoint returned HTTP {status}"

    def _invalid_json_message(self) -> str:
        return f"{self.error_prefix} endpoint returned invalid JSON"

    def _unsupported_network_message(self) -> str:
        return (
            f"{self.error_prefix} request failed: unable to connect "
            "(check network or proxy)"
        )

    async def _handle_error_status(
        self,
        response: aiohttp.ClientResponse,
    ) -> str | None:
        return None

    def _invalid_answer(self, kind: str) -> ClassifierHttpResponseError:
        logger.warning("[%s] Invalid %s answer", self.log_tag, kind)
        return ClassifierHttpResponseError(
            f"{self.error_prefix} endpoint returned an invalid {kind} answer"
        )

    def _require_noul(self, probability: object) -> NoulAnswer:
        answer = build_noul_answer(probability)
        if answer is None:
            raise self._invalid_answer("noul")
        return answer

    def _require_choice(
        self,
        choice: object,
        confidence: object,
        probabilities: Mapping[str, float] | None,
    ) -> ChoiceAnswer:
        answer = build_choice_answer(choice, confidence, probabilities)
        if answer is None:
            raise self._invalid_answer("choice")
        return answer

    def _require_score(
        self,
        score: object,
        confidence: object,
        legend: Mapping[str, str],
        probabilities: Mapping[str, float] | None,
    ) -> ScoreAnswer:
        answer = build_score_answer(score, confidence, legend, probabilities)
        if answer is None:
            raise self._invalid_answer("score")
        return answer

    def _prepare_request(
        self,
        state: ClassifierInput,
        snapshot: dict[str, ClassifierQuestion],
    ) -> tuple[bytes, object]:
        raise NotImplementedError

    def _parse_response(
        self,
        body: object,
        context: object,
    ) -> ClassifierResult:
        raise NotImplementedError

    async def _send_request(self, request: bytes) -> object:
        proxy = aiohttp_request_proxy(self.get_network_route())

        for attempt in range(DEFAULT_DECISION_MAX_ATTEMPTS):
            retry = False
            async with self.client.post(
                self.endpoint,
                data=request,
                proxy=proxy,
                allow_redirects=False,
            ) as response:
                status = response.status
                if (
                    status in RETRYABLE_DECISION_STATUSES
                    and attempt < DEFAULT_DECISION_MAX_ATTEMPTS - 1
                ):
                    retry = True
                elif status != 200:
                    handled = await self._handle_error_status(response)
                    if handled is not None:
                        raise ClassifierHttpResponseError(handled, expose=True)
                    logger.warning("[%s] HTTP %s", self.log_tag, status)
                    raise ClassifierHttpResponseError(self._http_error_message(status))
                else:
                    try:
                        return await response.json()
                    except TimeoutError, asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.error("[%s] Invalid JSON response", self.log_tag)
                        raise ClassifierHttpResponseError(
                            self._invalid_json_message()
                        ) from None
            if retry:
                logger.warning(
                    "[%s] Request failed with retryable status; retrying (%s/%s)",
                    self.log_tag,
                    attempt + 2,
                    DEFAULT_DECISION_MAX_ATTEMPTS,
                )
                await asyncio.sleep(DEFAULT_DECISION_RETRY_DELAY * 2**attempt)
        raise ClassifierHttpResponseError(self.failure_message)

    async def evaluate(
        self,
        state: ClassifierInput,
        questions: dict[str, ClassifierQuestion],
    ) -> ClassifierResult:
        if not questions:
            raise ValueError(self.empty_questions_message)
        snapshot = snapshot_questions(questions)
        request, context = self._prepare_request(state, snapshot)
        try:
            async with asyncio.timeout(self.total_timeout):
                async with self.request_semaphore:
                    body = await self._send_request(request)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            logger.warning("[%s] Request timed out", self.log_tag)
            raise TimeoutError(self.timeout_message) from None
        except ClassifierHttpResponseError as exc:
            if self.expose_detailed_errors or exc.expose:
                raise RuntimeError(str(exc)) from None
            logger.warning("[%s] Request failed", self.log_tag)
            raise RuntimeError(self.failure_message) from None
        except Exception as exc:
            logger.warning("[%s] Request failed (%s)", self.log_tag, type(exc).__name__)
            raise RuntimeError(self.failure_message) from None

        try:
            result = self._parse_response(body, context)
            result.validate_questions(snapshot)
            return result
        except asyncio.CancelledError:
            raise
        except ClassifierHttpResponseError as exc:
            if self.expose_detailed_errors or exc.expose:
                raise RuntimeError(str(exc)) from None
            logger.warning("[%s] Invalid response", self.log_tag)
            raise RuntimeError(self.failure_message) from None
        except Exception:
            logger.warning("[%s] Invalid response", self.log_tag)
            raise RuntimeError(self.failure_message) from None

    async def terminate(self) -> None:
        """Close the HTTP session owned by this adapter."""
        await self.client.close()
