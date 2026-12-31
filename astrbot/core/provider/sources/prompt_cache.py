"""Prompt-cache routing helpers shared by OpenAI-compatible providers."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from astrbot.core.platform.current_event import current_message_event

REJECTION = re.compile(
    r"unsupported|not\s+supported|does\s+not\s+support|unknown|unrecognized|"
    r"unexpected|extra|disallowed|forbidden|not\s+allowed|not\s+permitted",
    re.IGNORECASE,
)
# Match the parameter name in prose, excluding fields in echoed request bodies.
KEY_NAME = r"['\"`]?prompt_cache_key['\"`]?(?![a-z0-9_]|['\"`]?\s*:)"
UNSUPPORTED_CACHE_KEY = re.compile(
    rf"(?:{REJECTION.pattern})(?:[:\s]+[a-z_]+){{0,4}}[:\s]+{KEY_NAME}"
    rf"|(?<![a-z0-9_]){KEY_NAME}(?:[:\s]+[a-z_]+){{0,4}}\s+(?:{REJECTION.pattern})",
    re.IGNORECASE,
)


def resolve_prompt_cache_conversation_id(conversation_id: str | None) -> str | None:
    """Return the conversation id used for prompt-cache routing."""
    if isinstance(conversation_id, str):
        stripped = conversation_id.strip()
        if stripped:
            return stripped
    session = getattr(current_message_event.get(), "agent_session", None)
    session_id = getattr(session, "session_id", None)
    if isinstance(session_id, str):
        stripped_session = session_id.strip()
        if stripped_session:
            return stripped_session
    return None


def build_prompt_cache_key(
    *,
    provider: str,
    conversation_id: str | None,
    prefix: Any,
    salt: str,
) -> str:
    """Build a stable hashed prompt_cache_key without leaking raw identifiers."""
    resolved_conversation_id = resolve_prompt_cache_conversation_id(conversation_id)
    if resolved_conversation_id:
        seed = f"conv:{resolved_conversation_id}"
    else:
        if isinstance(prefix, (dict, list)):
            encoded_prefix = json.dumps(
                prefix,
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            )
        else:
            encoded_prefix = str(prefix) if prefix else ""
        seed = f"provider:{provider}:{encoded_prefix}"
    return hashlib.sha256(f"{salt}:{seed}".encode()).hexdigest()[:32]


def is_unsupported_prompt_cache_key_error(exc: Exception) -> bool:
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
                REJECTION.search(f"{e.get('type', '')} {e.get('msg', '')}")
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
            return err["param"] == "prompt_cache_key" and bool(REJECTION.search(reason))
        if isinstance(err.get("message"), str):
            return bool(UNSUPPORTED_CACHE_KEY.search(err["message"]))

    return bool(UNSUPPORTED_CACHE_KEY.search(str(exc)))
