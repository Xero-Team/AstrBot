"""Declarative, inheritable permission rules for sender-scoped restrictions.

Rules live in the ``permission_rules`` configuration key. They are a policy
input for ``AuthorizationService.authorize()`` and never grant authority on
their own: the role policy and API-key capabilities stay the only grant
paths, while a rule can only narrow the tools and MCP servers an actor may
use, how often it may reach the agent, and how many scheduled tasks it may
keep.

A rule is a permission group. Rules are evaluated in declaration order and
the first enabled rule with a matching condition wins. Matching syntax:

- ``<group_id>/<sender_id>``: that sender in that group
- ``p_<sender_id>``: that sender anywhere
- ``g_<group_id>``: everyone in that group
- ``role:<member role>``: by the trusted platform member role
- ``*``: everyone

A rule may inherit from the rule named by its ``inherits`` id. Every field it
leaves unset (an empty list, an empty reply string, an unset switch or rate
limit, an unset scheduled-task limit) comes from the nearest ancestor that
sets it. Match conditions and the enabled switch are never inherited, so a
rule without match conditions still serves as a template.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from astrbot import logger

CONFIG_KEY = "permission_rules"
# The trusted request metadata key carrying an MCP tool's server name.
MCP_SERVER_METADATA_KEY = "tool_mcp_server"

# Resource bounds: parsed rules, inheritance chain, rate-limit windows.
MAX_RULES = 128
MAX_INHERIT_DEPTH = 16
MAX_RATE_LIMITS_PER_RULE = 8
# Longest allowed rate-limit window, in seconds (30 days).
MAX_WINDOW_S = 30 * 24 * 3600
MAX_LIST_ITEMS = 64
MAX_PATTERN_LENGTH = 128

# Default scheduled-task limits for a member whose rules leave them unset.
MEMBER_CRON_MAX_TASKS = 1
MEMBER_CRON_MIN_INTERVAL_S = 6 * 3600
# Platform member roles that are not limited by the member defaults.
ADMIN_MEMBER_ROLES = frozenset({"owner", "admin"})
# Distinct invalid-configuration shapes that have already been reported.
_INVALID_RULE_LOG_LIMIT = 8
_invalid_rule_logged: set[str] = set()


class PermissionRuleEvent(Protocol):
    """Inbound event surface consumed by permission rule evaluation."""

    platform_member_role: str

    def get_sender_id(self) -> str: ...

    def get_group_id(self) -> str: ...


@dataclass(frozen=True, slots=True)
class RuleFacts:
    """Trusted matching facts of the current request actor."""

    sender_id: str
    group_id: str
    role: str


@dataclass(frozen=True, slots=True)
class PermissionPolicy:
    """The resolved restriction policy of the rule that matched a sender."""

    rule_id: str = ""
    tools_allow: tuple[str, ...] = ()
    tools_deny: tuple[str, ...] = ()
    mcp_allow: tuple[str, ...] = ()
    mcp_deny: tuple[str, ...] = ()
    rate_limits: tuple[tuple[int, int], ...] = ()
    rate_limit_reply: str = ""
    # Scheduled-task limits: None for the role default, 0 for no limit.
    cron_max_tasks: int | None = None
    cron_min_interval_s: int | None = None
    # Ids of the matched rule and the rules it inherited from, in order.
    chain: tuple[str, ...] = ()

    @property
    def is_default(self) -> bool:
        """Whether this policy restricts nothing."""
        return not (
            self.tools_allow
            or self.tools_deny
            or self.mcp_allow
            or self.mcp_deny
            or self.rate_limits
            or self.cron_max_tasks is not None
            or self.cron_min_interval_s is not None
        )

    def allows_tool(self, tool_name: str, mcp_server: str | None = None) -> bool:
        """Return whether the policy allows calling a tool.

        Deny lists always win. MCP tools are decided by the MCP lists when
        either is set; otherwise, like every other tool, by the tool lists.

        Args:
            tool_name: Registered LLM-facing tool name.
            mcp_server: MCP server name when the tool belongs to an MCP server.

        Returns:
            False only when a deny list or a non-matching allow list excludes it.
        """
        if any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in self.tools_deny):
            return False
        if mcp_server and (self.mcp_allow or self.mcp_deny):
            if any(
                fnmatch.fnmatchcase(mcp_server, pattern) for pattern in self.mcp_deny
            ):
                return False
            if self.mcp_allow:
                return any(
                    fnmatch.fnmatchcase(mcp_server, pattern)
                    for pattern in self.mcp_allow
                )
            return True
        if self.tools_allow:
            return any(
                fnmatch.fnmatchcase(tool_name, pattern) for pattern in self.tools_allow
            )
        return True

    def allows_mcp_server(self, server_name: str) -> bool:
        """Return whether the policy allows an MCP server identified by name."""
        if any(
            fnmatch.fnmatchcase(server_name, pattern)
            for pattern in self.mcp_deny + self.tools_deny
        ):
            return False
        if self.mcp_allow:
            return any(
                fnmatch.fnmatchcase(server_name, pattern) for pattern in self.mcp_allow
            )
        return True

    def cron_limits(self, role: str) -> tuple[int, int]:
        """Return the sender's scheduled-task limits.

        Args:
            role: The trusted platform member role of the sender.

        Returns:
            (most tasks the sender may keep, least seconds between two runs of
            a recurring task); 0 means no limit.
        """
        admin = role in ADMIN_MEMBER_ROLES
        tasks = self.cron_max_tasks
        if tasks is None:
            tasks = 0 if admin else MEMBER_CRON_MAX_TASKS
        interval = self.cron_min_interval_s
        if interval is None:
            interval = 0 if admin else MEMBER_CRON_MIN_INTERVAL_S
        return tasks, interval


DEFAULT_POLICY = PermissionPolicy()
# A structurally invalid configuration must not turn tool and MCP denials
# into an unrestricted default, so it denies every restricted surface.
INVALID_CONFIG_POLICY = PermissionPolicy(
    rule_id="invalid-config",
    tools_deny=("*",),
    mcp_deny=("*",),
)


@dataclass(frozen=True, slots=True)
class PermissionRuleSet:
    """A bounded, validated list of permission rules."""

    rules: tuple[dict[str, Any], ...] = ()
    invalid: bool = False

    def resolve(self, facts: RuleFacts) -> PermissionPolicy:
        """Return the effective policy of the first matching enabled rule."""
        if self.invalid:
            return INVALID_CONFIG_POLICY
        by_id: dict[str, dict[str, Any]] = {}
        for rule in self.rules:
            identifier = _rule_id(rule)
            if identifier:
                by_id.setdefault(identifier, rule)
        for rule in self.rules:
            if not _enabled(rule):
                continue
            conditions = _as_list(rule.get("match"))
            if not any(condition_matches(condition, facts) for condition in conditions):
                continue
            return _policy_from_rule(rule, by_id)
        return DEFAULT_POLICY


def _warn_invalid_rule_set(signature: str) -> None:
    if signature in _invalid_rule_logged:
        return
    if len(_invalid_rule_logged) >= _INVALID_RULE_LOG_LIMIT:
        _invalid_rule_logged.clear()
    _invalid_rule_logged.add(signature)
    logger.warning(
        "Invalid permission_rules configuration (%s); denying tools and MCP "
        "servers until fixed.",
        signature,
    )


def parse_rule_set(raw: object) -> PermissionRuleSet:
    """Parse the configured permission rules within the resource bounds.

    A structurally invalid configuration (not a list, more than ``MAX_RULES``
    entries, or a non-object rule) is reported and resolved fail-closed: the
    returned set denies the restricted surfaces instead of silently collapsing
    to the unrestricted default.

    Args:
        raw: The raw value of the ``permission_rules`` configuration key.

    Returns:
        A bounded rule set, marked invalid when the configuration is unusable.
    """
    if raw is None:
        return PermissionRuleSet()
    if not isinstance(raw, (list, tuple)):
        _warn_invalid_rule_set(f"type={type(raw).__name__}")
        return PermissionRuleSet(invalid=True)
    if len(raw) > MAX_RULES:
        _warn_invalid_rule_set(f"entries={len(raw)}>{MAX_RULES}")
        return PermissionRuleSet(invalid=True)
    if any(not isinstance(rule, dict) for rule in raw):
        _warn_invalid_rule_set("non-object rule entry")
        return PermissionRuleSet(invalid=True)
    return PermissionRuleSet(rules=tuple(raw))


def resolve_config_policy(config: object, facts: RuleFacts) -> PermissionPolicy:
    """Resolve a config profile's rules for the given facts."""
    raw = config.get(CONFIG_KEY) if isinstance(config, Mapping) else None
    return parse_rule_set(raw).resolve(facts)


def rule_facts_from_event(event: PermissionRuleEvent) -> RuleFacts:
    """Return trusted matching facts for an inbound event."""
    sender = getattr(event, "get_sender_id", None)
    sender_id = str(sender() or "") if callable(sender) else ""
    group = getattr(event, "get_group_id", None)
    group_id = str(group() or "") if callable(group) else ""
    role = str(getattr(event, "platform_member_role", "") or "unknown")
    return RuleFacts(sender_id=sender_id, group_id=group_id, role=role)


def policy_for_event(
    event: PermissionRuleEvent, config: object | None = None
) -> PermissionPolicy:
    """Return the policy snapshot carried by the event, or resolve it now.

    Waking check snapshots the policy onto the request's ``AuthContext`` so a
    concurrent configuration change cannot shift a turn mid-flight. Events
    without that snapshot (tests and synthetic events) fall back to resolving
    the given config profile with the event's own facts.
    """
    auth_context = getattr(event, "auth_context", None)
    snapshot = getattr(auth_context, "permission_policy", None)
    if isinstance(snapshot, PermissionPolicy):
        return snapshot
    if config is None:
        return DEFAULT_POLICY
    return resolve_config_policy(config, rule_facts_from_event(event))


def condition_matches(condition: str, facts: RuleFacts) -> bool:
    """Return whether one match condition selects the actor."""
    text = condition.strip()
    if not text:
        return False
    if text == "*":
        return True
    if text.startswith("role:"):
        return facts.role == text[len("role:") :]
    if text.startswith("p_"):
        return bool(facts.sender_id) and facts.sender_id == text[2:]
    if text.startswith("g_"):
        return bool(facts.group_id) and facts.group_id == text[2:]
    if "/" in text:
        group, sender = text.split("/", 1)
        return facts.group_id == group and facts.sender_id == sender
    return False


def parse_rate_limits(value: object) -> tuple[tuple[int, int], ...] | None:
    """Parse a rule's rate limits.

    Returns:
        None to inherit from the parent rule, () for no limit, or the bounded
        (window seconds, max requests) pairs. Malformed or out-of-range
        entries are skipped.
    """
    if value is None or value == "inherit":
        return None
    if value == "unlimited" or not isinstance(value, list):
        return ()
    limits: list[tuple[int, int]] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        window_number = _as_opt_number(item.get("window"))
        count_number = _as_opt_number(item.get("count"))
        if window_number is None or count_number is None:
            continue
        window = int(window_number)
        count = int(count_number)
        if 0 < window <= MAX_WINDOW_S and count > 0:
            limits.append((window, count))
    return tuple(sorted(set(limits))[:MAX_RATE_LIMITS_PER_RULE])


def _rule_id(rule: Mapping[str, Any]) -> str:
    value = rule.get("id")
    return str(value).strip() if value is not None else ""


def _enabled(rule: Mapping[str, Any]) -> bool:
    return _as_opt_bool(rule.get("enabled", True)) is not False


def _as_list(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        raw_items: list[Any] = value.replace(",", "\n").splitlines()
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        return ()
    items: list[str] = []
    for item in raw_items[:MAX_LIST_ITEMS]:
        text = str(item).strip()[:MAX_PATTERN_LENGTH]
        if text:
            items.append(text)
    return tuple(items)


def _as_opt_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    return None


def _as_opt_number(value: object) -> float | None:
    if not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except ValueError, OverflowError:
        return None
    return number if 0 <= number < float("inf") else None


def inheritance_chain(
    rule: Mapping[str, Any], by_id: Mapping[str, Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    """Return the rule followed by its ancestors, nearest first.

    A missing parent ends the chain, a repeated id is cut where the cycle
    closes, and the chain never exceeds ``MAX_INHERIT_DEPTH`` rules.
    """
    chain: list[Mapping[str, Any]] = [rule]
    seen: set[int] = {id(rule)}
    current = rule
    while len(chain) < MAX_INHERIT_DEPTH:
        parent_id = current.get("inherits")
        parent = by_id.get(str(parent_id).strip()) if parent_id is not None else None
        if parent is None or id(parent) in seen:
            break
        chain.append(parent)
        seen.add(id(parent))
        current = parent
    return chain


def _nearest(chain: list[Mapping[str, Any]], parse: Any, unset: Any) -> Any:
    for rule in chain:
        value = parse(rule)
        if value is not None and value != unset:
            return value
    return unset


def _policy_from_rule(
    rule: Mapping[str, Any], by_id: Mapping[str, Mapping[str, Any]]
) -> PermissionPolicy:
    chain = inheritance_chain(rule, by_id)

    def names(key: str) -> tuple[str, ...]:
        return _nearest(chain, lambda r: _as_list(r.get(key)), ())

    def text(key: str) -> str:
        return _nearest(chain, lambda r: str(r.get(key) or "").strip(), "")

    max_tasks = _nearest(chain, lambda r: _as_opt_number(r.get("cron_max_tasks")), None)
    interval_hours = _nearest(
        chain,
        lambda r: _as_opt_number(r.get("cron_min_interval_hours")),
        None,
    )
    return PermissionPolicy(
        rule_id=_rule_id(rule),
        tools_allow=names("tools_allow"),
        tools_deny=names("tools_deny"),
        mcp_allow=names("mcp_allow"),
        mcp_deny=names("mcp_deny"),
        rate_limits=_nearest(
            chain, lambda r: parse_rate_limits(r.get("rate_limit")), None
        )
        or (),
        rate_limit_reply=text("rate_limit_reply"),
        cron_max_tasks=None if max_tasks is None else int(max_tasks),
        cron_min_interval_s=(
            None if interval_hours is None else round(interval_hours * 3600)
        ),
        chain=tuple(_rule_id(r) for r in chain if _rule_id(r)),
    )


__all__ = [
    "ADMIN_MEMBER_ROLES",
    "CONFIG_KEY",
    "DEFAULT_POLICY",
    "INVALID_CONFIG_POLICY",
    "MAX_INHERIT_DEPTH",
    "MAX_RATE_LIMITS_PER_RULE",
    "MAX_RULES",
    "MAX_WINDOW_S",
    "MCP_SERVER_METADATA_KEY",
    "MEMBER_CRON_MAX_TASKS",
    "MEMBER_CRON_MIN_INTERVAL_S",
    "PermissionPolicy",
    "PermissionRuleEvent",
    "PermissionRuleSet",
    "RuleFacts",
    "condition_matches",
    "inheritance_chain",
    "parse_rate_limits",
    "parse_rule_set",
    "policy_for_event",
    "resolve_config_policy",
    "rule_facts_from_event",
]
