"""Pure inbound turn routing: command, LLM, or drop."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from astrbot.core.command import (
    CommandCatalog,
    CommandResolution,
    CommandResolutionKind,
)
from astrbot.core.message.components import Mention, Reply
from astrbot.core.utils.string_utils import to_halfwidth

RouteKind = Literal["ordinary", "passthrough", "turn_flush"]
PrivateAccess = Literal["open", "prefix", "off"]
GroupAccess = Literal["open", "prefix", "off"]

INBOUND_FLUSH_KEYS = ("turn_flush", "turn_continuation")
MANAGER_FLUSH_TOKEN = "_turn_flush_token"  # noqa: S105  # constant/name, not a credential
MANAGER_FLUSH_SENTINEL = object()


def is_passthrough_notice_event(event: object) -> bool:
    """Return whether an event is a non-message passthrough notification.

    Args:
        event: Inbound event exposing ``get_extra``.

    Returns:
        True for OneBot notice/request events and platform notification events.
    """
    get_extra = getattr(event, "get_extra", None)
    if not callable(get_extra):
        return False
    return get_extra("onebot_post_type") in {"notice", "request"} or bool(
        get_extra("platform_notice_event")
    )


def is_manager_flush(extras: dict | None) -> bool:
    """Return whether extras were signed by TurnWindowManager.

    Args:
        extras: Event extras. Adapter-supplied values never compare equal
            to the process-local sentinel.
    """
    if not isinstance(extras, dict):
        return False
    return extras.get(MANAGER_FLUSH_TOKEN) is MANAGER_FLUSH_SENTINEL


@dataclass(frozen=True, slots=True)
class LlmAccess:
    """LLM access policy for one configuration profile."""

    prefixes: tuple[str, ...] = ("/",)
    private: PrivateAccess = "prefix"
    group: GroupAccess = "prefix"
    reply_to_bot: bool = False


@dataclass(frozen=True, slots=True)
class TurnRouteInput:
    """Inputs for one inbound routing decision."""

    message_str: str
    messages: tuple[object, ...]
    is_private: bool
    command_prefixes: tuple[str, ...]
    llm_access: LlmAccess
    catalog: CommandCatalog
    self_id: str = ""
    is_notice_or_request: bool = False
    has_open_window: bool = False
    is_manager_flush: bool = False
    explicit_surface: bool = False


@dataclass(frozen=True, slots=True)
class TurnRouteResult:
    """Routing extras written onto an inbound event."""

    should_run_command: bool
    should_run_llm: bool
    route_kind: RouteKind
    wake_reasons: frozenset[str]
    message_str: str
    stop: bool
    resolution: CommandResolution | None = None
    consumed_prefix: str | None = None


def longest_prefix_match(text: str, prefixes: Sequence[str]) -> str | None:
    """Return the longest prefix that matches on a token boundary.

    Args:
        text: Source text already stripped of surrounding spaces.
        prefixes: Candidate prefixes; empty strings are ignored.

    Returns:
        The matched prefix, or None when nothing matches.
    """
    matched: str | None = None
    for prefix in prefixes:
        if not prefix or not _matches_prefix(text, prefix):
            continue
        if matched is None or len(prefix) > len(matched):
            matched = prefix
    return matched


def public_root_token(text: str, command_prefixes: Sequence[str]) -> str:
    """Normalize a trigger or command path to its first occupancy token.

    Args:
        text: User-typed trigger or command path.
        command_prefixes: Command framing prefixes such as ``/``.

    Returns:
        The first word after stripping the longest command prefix. A bare
        command prefix such as ``/`` yields an empty token.
    """
    stripped = (text or "").strip()
    if not stripped:
        return ""
    prefix = longest_prefix_match(stripped, command_prefixes)
    rest = stripped[len(prefix) :].strip() if prefix else stripped
    if not rest:
        return ""
    return to_halfwidth(rest.split()[0])


def llm_access_from_config(config: dict) -> LlmAccess:
    """Build LLM access policy from a configuration profile.

    Args:
        config: Mapping that contains ``llm_access``. Missing keys use defaults.

    Returns:
        Frozen LLM access policy.
    """
    raw = config.get("llm_access") or {}
    prefixes = tuple(
        str(item) for item in raw.get("prefixes", ["/"]) if str(item).strip()
    )
    private = raw.get("private", "prefix")
    group = raw.get("group", "prefix")
    if private not in {"open", "prefix", "off"}:
        private = "prefix"
    if group not in {"open", "prefix", "off"}:
        group = "prefix"
    return LlmAccess(
        prefixes=prefixes or ("/",),
        private=private,
        group=group,
        reply_to_bot=bool(raw.get("reply_to_bot", False)),
    )


def command_prefixes_from_config(config: dict) -> tuple[str, ...]:
    """Return non-empty command prefixes for the active configuration profile.

    Args:
        config: Mapping that contains ``command_prefixes``.

    Returns:
        Command framing prefixes. Defaults to ``("/",)``.
    """
    raw = config.get("command_prefixes") or ["/"]
    prefixes = tuple(str(item) for item in raw if str(item).strip())
    return prefixes or ("/",)


def strip_inbound_flush_flags(extras: dict) -> None:
    """Remove client-supplied flush flags from inbound extras.

    Args:
        extras: Mutable extras dict attached to an adapter event.
    """
    for key in INBOUND_FLUSH_KEYS:
        extras.pop(key, None)
    extras.pop(MANAGER_FLUSH_TOKEN, None)
    if extras.get("route_kind") == "turn_flush":
        extras.pop("route_kind", None)


def route_turn(inp: TurnRouteInput) -> TurnRouteResult:
    """Classify one ordinary inbound message.

    Args:
        inp: Catalog snapshot, configuration, and message facts.

    Returns:
        Routing extras. Command matching strips ``command_prefixes`` first
        and never falls through from ``UNKNOWN_SUBCOMMAND`` to the LLM.
    """
    if inp.is_manager_flush:
        return TurnRouteResult(
            should_run_command=False,
            should_run_llm=True,
            route_kind="turn_flush",
            wake_reasons=frozenset({"turn_continuation"}),
            message_str=inp.message_str,
            stop=False,
        )
    if inp.is_notice_or_request:
        return TurnRouteResult(
            should_run_command=False,
            should_run_llm=False,
            route_kind="passthrough",
            wake_reasons=frozenset(),
            message_str=inp.message_str,
            stop=False,
        )

    blocked_by_other_mention = _first_mention_is_other(inp)
    command_text, command_prefix = _strip_command_prefix(inp.message_str, inp)
    if command_prefix is not None and not blocked_by_other_mention:
        command_text, resolution = _prepare_command_text(command_text, inp.catalog)
        if resolution.kind is CommandResolutionKind.MATCHED:
            return TurnRouteResult(
                True,
                False,
                "ordinary",
                frozenset({"command"}),
                command_text,
                False,
                resolution,
                consumed_prefix=command_prefix,
            )
        if resolution.kind is CommandResolutionKind.INCOMPLETE_GROUP:
            return TurnRouteResult(
                False,
                False,
                "ordinary",
                frozenset({"command"}),
                command_text,
                True,
                resolution,
                consumed_prefix=command_prefix,
            )
        if resolution.kind is CommandResolutionKind.UNKNOWN_SUBCOMMAND:
            return TurnRouteResult(
                False,
                False,
                "ordinary",
                frozenset({"command"}),
                command_text,
                True,
                resolution,
                consumed_prefix=command_prefix,
            )

    if inp.explicit_surface:
        mode = inp.llm_access.private if inp.is_private else inp.llm_access.group
        if mode != "off":
            llm_text, reasons, consumed_prefix = _llm_payload(
                inp, blocked_by_other_mention
            )
            return TurnRouteResult(
                False,
                True,
                "ordinary",
                frozenset({"explicit_surface", *reasons}),
                llm_text,
                False,
                consumed_prefix=consumed_prefix,
            )

    llm_ok, reasons = _llm_gate(inp, blocked_by_other_mention)
    if llm_ok:
        llm_text, extra_reasons, consumed_prefix = _llm_payload(
            inp, blocked_by_other_mention
        )
        return TurnRouteResult(
            False,
            True,
            "ordinary",
            frozenset(reasons | extra_reasons),
            llm_text,
            False,
            consumed_prefix=consumed_prefix,
        )
    return TurnRouteResult(False, False, "ordinary", frozenset(), inp.message_str, True)


_LINE_BREAK_WHITESPACE = frozenset("\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029")


def _strip_edges(text: str) -> str:
    """Strip horizontal whitespace at both edges without rewriting text."""
    normalized = to_halfwidth(text)
    start = 0
    end = len(text)
    while (
        start < end
        and normalized[start].isspace()
        and normalized[start] not in _LINE_BREAK_WHITESPACE
    ):
        start += 1
    while (
        end > start
        and normalized[end - 1].isspace()
        and normalized[end - 1] not in _LINE_BREAK_WHITESPACE
    ):
        end -= 1
    return text[start:end]


def _matches_prefix(text: str, prefix: str) -> bool:
    normalized_text = to_halfwidth(text)
    normalized_prefix = to_halfwidth(prefix)
    if not normalized_text.startswith(normalized_prefix):
        return False
    if len(normalized_text) == len(normalized_prefix):
        return True
    next_ch = normalized_text[len(normalized_prefix)]
    if next_ch in " \t":
        return True
    last = normalized_prefix[-1]
    return not (last.isalnum() and next_ch.isalnum())


def _strip_command_prefix(
    message_str: str, inp: TurnRouteInput
) -> tuple[str, str | None]:
    text = _strip_edges(message_str)
    prefix = longest_prefix_match(text, inp.command_prefixes)
    if prefix is None:
        return text, None
    return _strip_edges(text[len(prefix) :]), text[: len(prefix)]


def _prepare_command_text(
    text: str,
    catalog: CommandCatalog,
) -> tuple[str, CommandResolution]:
    """Normalize fullwidth command tokens and separators for resolution.

    ``to_halfwidth`` preserves string length, so spans measured on the
    normalized text still index the original string. Only the command header
    and its trailing separator are normalized; argument text stays verbatim.
    """
    normalized = to_halfwidth(text)
    resolution = catalog.resolve(normalized)
    span = resolution.command_span
    if resolution.kind is CommandResolutionKind.UNKNOWN_ROOT or span is None:
        return text, resolution
    end = span.end
    while end < len(normalized) and normalized[end] in " \t":
        end += 1
    return normalized[:end] + text[end:], resolution


def _first_mention_is_other(inp: TurnRouteInput) -> bool:
    if inp.is_private or not inp.messages:
        return False
    first = inp.messages[0]
    if not isinstance(first, Mention):
        return False
    return str(first.target) != str(inp.self_id)


def _llm_prefix_has_payload(
    inp: TurnRouteInput, blocked_by_other_mention: bool
) -> bool:
    if blocked_by_other_mention:
        return False
    text = _strip_edges(inp.message_str)
    prefix = longest_prefix_match(text, inp.llm_access.prefixes)
    if prefix is None:
        return False
    return bool(_strip_edges(text[len(prefix) :]))


def _llm_gate(
    inp: TurnRouteInput, blocked_by_other_mention: bool
) -> tuple[bool, set[str]]:
    if inp.has_open_window:
        return True, {"turn_continuation"}
    if inp.is_private:
        mode = inp.llm_access.private
        if mode == "open":
            return True, {"llm_open"}
        if mode == "off":
            return False, set()
        if _llm_prefix_has_payload(inp, False):
            return True, {"llm_prefix"}
        return False, set()

    reasons: set[str] = set()
    base = False
    mode = inp.llm_access.group
    prefix_hit = _llm_prefix_has_payload(inp, blocked_by_other_mention)
    if mode == "open":
        base = True
        reasons.add("llm_open")
    elif mode == "prefix":
        base = prefix_hit
        if prefix_hit:
            reasons.add("llm_prefix")
    if inp.llm_access.reply_to_bot and _reply_to_bot(inp):
        base = True
        reasons.add("reply_to_bot")
    return base, reasons


def _llm_payload(
    inp: TurnRouteInput, blocked_by_other_mention: bool
) -> tuple[str, set[str], str | None]:
    text = _strip_edges(inp.message_str)
    if blocked_by_other_mention:
        return text, set(), None
    prefix = longest_prefix_match(text, inp.llm_access.prefixes)
    if prefix is None:
        return text, set(), None
    return _strip_edges(text[len(prefix) :]), {"llm_prefix"}, text[: len(prefix)]


def _reply_to_bot(inp: TurnRouteInput) -> bool:
    for message in inp.messages:
        if isinstance(message, Reply) and str(
            getattr(message, "sender_id", "") or ""
        ) == str(inp.self_id):
            return True
    return False
