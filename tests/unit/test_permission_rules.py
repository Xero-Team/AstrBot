"""Tests for declarative sender-scoped permission rules."""

from __future__ import annotations

from types import SimpleNamespace

from astrbot.core.auth.models import AuthContext, Resource, Subject
from astrbot.core.auth.rules import (
    CONFIG_KEY,
    MAX_INHERIT_DEPTH,
    MAX_RATE_LIMITS_PER_RULE,
    MAX_RULES,
    MAX_WINDOW_S,
    PermissionPolicy,
    RuleFacts,
    condition_matches,
    inheritance_chain,
    parse_rate_limits,
    parse_rule_set,
    policy_for_event,
    resolve_config_policy,
)
from astrbot.core.auth.service import AuthorizationService


def _facts(
    sender_id: str = "user-1", group_id: str = "group-1", role: str = "member"
) -> RuleFacts:
    return RuleFacts(sender_id=sender_id, group_id=group_id, role=role)


def test_condition_matching_keys():
    facts = _facts()
    assert condition_matches("*", facts)
    assert condition_matches("group-1/user-1", facts)
    assert condition_matches("p_user-1", facts)
    assert condition_matches("g_group-1", facts)
    assert condition_matches("role:member", facts)
    assert not condition_matches("p_other", facts)
    assert not condition_matches("g_group-1/", facts)
    assert not condition_matches("role:admin", facts)
    assert not condition_matches("", facts)


def test_first_matching_enabled_rule_wins_and_disabled_is_skipped():
    rules = parse_rule_set(
        [
            {"id": "disabled", "enabled": False, "match": "*", "tools_deny": ["*"]},
            {"id": "first", "match": ["p_user-1"], "tools_deny": ["shell"]},
            {"id": "second", "match": "*", "tools_deny": ["python"]},
        ]
    )
    policy = rules.resolve(_facts())
    assert policy.rule_id == "first"
    assert policy.tools_deny == ("shell",)


def test_rule_without_match_conditions_is_only_a_template():
    rules = parse_rule_set(
        [
            {"id": "base", "tools_deny": ["shell"]},
            {"id": "user", "match": "p_user-1", "inherits": "base"},
        ]
    )
    assert rules.resolve(_facts(sender_id="other")).is_default
    policy = rules.resolve(_facts())
    assert policy.tools_deny == ("shell",)
    assert policy.chain == ("user", "base")


def test_inheritance_is_nearest_first_and_detects_cycles():
    rules = parse_rule_set(
        [
            {
                "id": "a",
                "match": "p_user-1",
                "inherits": "b",
                "tools_deny": ["a-tool"],
                "rate_limit": "inherit",
            },
            {
                "id": "b",
                "inherits": "c",
                "tools_deny": ["b-tool"],
                "tools_allow": ["*"],
                "cron_max_tasks": 5,
            },
            {"id": "c", "tools_deny": ["c-tool"], "cron_min_interval_hours": 2},
            {
                "id": "loop-1",
                "inherits": "loop-2",
                "match": "p_cycle",
                "tools_deny": ["l1"],
            },
            {"id": "loop-2", "inherits": "loop-1", "tools_deny": ["l2"]},
        ]
    )
    by_id = {rule["id"]: rule for rule in rules.rules}
    chain = inheritance_chain(by_id["a"], by_id)
    assert [rule["id"] for rule in chain] == ["a", "b", "c"]
    cycle_chain = inheritance_chain(by_id["loop-1"], by_id)
    assert [rule["id"] for rule in cycle_chain] == ["loop-1", "loop-2"]

    policy = rules.resolve(_facts())
    assert policy.rule_id == "a"
    # A field explicitly set on the rule wins over its ancestor.
    assert policy.tools_deny == ("a-tool",)
    # Unset fields come from the nearest ancestor that sets them.
    assert policy.tools_allow == ("*",)
    assert policy.cron_max_tasks == 5
    assert policy.cron_min_interval_s == 7200


def test_inheritance_depth_is_bounded():
    rules = [{"id": "r0"}]
    rules.extend(
        {"id": f"r{index}", "inherits": f"r{index - 1}"}
        for index in range(1, MAX_INHERIT_DEPTH + 5)
    )
    rules[-1]["match"] = "p_user-1"
    parsed = parse_rule_set(rules)
    by_id = {rule["id"]: rule for rule in parsed.rules}
    chain = inheritance_chain(by_id[f"r{MAX_INHERIT_DEPTH + 4}"], by_id)
    assert len(chain) == MAX_INHERIT_DEPTH


def test_rule_and_rate_limit_bounds():
    assert parse_rule_set("not-a-list").invalid is True
    assert parse_rule_set([{} for _ in range(MAX_RULES + 1)]).invalid is True
    assert parse_rule_set([{"id": "ok"}, "not-a-rule"]).invalid is True
    assert len(parse_rule_set([{} for _ in range(MAX_RULES)]).rules) == MAX_RULES

    limits = parse_rate_limits(
        [
            {"window": 60, "count": 5},
            {"window": MAX_WINDOW_S + 1, "count": 1},
            {"window": 0, "count": 1},
            {"window": 10, "count": -1},
            {"window": "bad", "count": 1},
            "not-a-dict",
        ]
    )
    assert limits == ((60, 5),)
    assert parse_rate_limits(None) is None
    assert parse_rate_limits("inherit") is None
    assert parse_rate_limits("unlimited") == ()
    assert (
        len(
            parse_rate_limits(
                [{"window": 60 + index, "count": 1} for index in range(20)]
            )
            or ()
        )
        == MAX_RATE_LIMITS_PER_RULE
    )


def test_invalid_configuration_fails_closed_and_reports_once(monkeypatch, caplog):
    import logging

    from astrbot.core.auth import rules as rules_module

    monkeypatch.setattr(rules_module, "_invalid_rule_logged", set())
    with caplog.at_level(logging.WARNING):
        first = parse_rule_set([{"id": "ok"}, "not-a-rule"])
        second = parse_rule_set([{"id": "ok"}, "not-a-rule"])

    assert first.invalid is True and second.invalid is True
    assert first.resolve(_facts()).tools_deny == ("*",)
    assert caplog.text.count("Invalid permission_rules configuration") == 1


def test_deny_wins_over_allow_for_tools_and_mcp():
    policy = PermissionPolicy(
        tools_allow=("shell*", "*"),
        tools_deny=("shell_exec",),
        mcp_allow=("docs*",),
        mcp_deny=("docs-delete",),
    )
    assert policy.allows_tool("shell_read")
    assert not policy.allows_tool("shell_exec")
    assert policy.allows_tool("docs_search", mcp_server="docs-search")
    assert not policy.allows_tool("docs_remove", mcp_server="docs-delete")
    assert not policy.allows_tool("other", mcp_server="unlisted")
    assert policy.allows_mcp_server("docs-search")
    assert not policy.allows_mcp_server("docs-delete")
    # An MCP server denied by the general tool list is also denied.
    assert not PermissionPolicy(tools_deny=("docs-delete",)).allows_mcp_server(
        "docs-delete"
    )


def test_cron_limits_default_to_member_limits_and_admins_are_unlimited():
    policy = PermissionPolicy()
    assert policy.cron_limits("member") == (1, 6 * 3600)
    assert policy.cron_limits("unknown") == (1, 6 * 3600)
    assert policy.cron_limits("admin") == (0, 0)
    assert policy.cron_limits("owner") == (0, 0)

    configured = PermissionPolicy(cron_max_tasks=0, cron_min_interval_s=3600)
    assert configured.cron_limits("member") == (0, 3600)


def test_policy_for_event_prefers_snapshot_and_config_failure_is_safe():
    snapshot = PermissionPolicy(rule_id="snap", tools_deny=("shell",))
    event = SimpleNamespace(
        get_sender_id=lambda: "user-1",
        get_group_id=lambda: "group-1",
        platform_member_role="member",
        auth_context=SimpleNamespace(permission_policy=snapshot),
    )
    assert policy_for_event(event, {CONFIG_KEY: [{"match": "*"}]}) is snapshot

    plain_event = SimpleNamespace(
        get_sender_id=lambda: "user-1",
        get_group_id=lambda: "",
        platform_member_role="member",
    )
    profile = {CONFIG_KEY: [{"id": "deep", "match": "p_user-1", "tools_deny": ["x"]}]}
    assert policy_for_event(plain_event, profile).rule_id == "deep"
    # Invalid configuration fails closed instead of becoming unrestricted.
    broken = resolve_config_policy({CONFIG_KEY: "broken"}, _facts())
    assert not broken.is_default
    assert broken.tools_deny == ("*",)
    assert broken.mcp_deny == ("*",)
    assert not broken.allows_tool("shell")
    assert not broken.allows_mcp_server("docs")
    assert resolve_config_policy(None, _facts()).is_default


def test_authorization_service_applies_rule_denial_to_tool_resources():
    subject = Subject.im(
        platform_instance="telegram", bot_account_id="bot", sender_id="user-1"
    )
    policy = PermissionPolicy(rule_id="r", tools_deny=("shell_exec",))
    context = AuthContext(
        subject=subject,
        source="im",
        config_id="default",
        authenticated=True,
        permission_policy=policy,
    )
    denied = AuthorizationService._permission_rule_denial(
        Resource.named("tool", "shell_exec", config_id="default"), context
    )
    assert denied == "permission_rule_denied"
    assert (
        AuthorizationService._permission_rule_denial(
            Resource.named("tool", "read_file", config_id="default"), context
        )
        is None
    )

    metadata_context = AuthContext(
        subject=subject,
        source="im",
        config_id="default",
        authenticated=True,
        permission_policy=PermissionPolicy(rule_id="r", mcp_allow=("docs-search",)),
        metadata={"tool_mcp_server": "docs-search"},
    )
    assert (
        AuthorizationService._permission_rule_denial(
            Resource.named("tool", "docs_query", config_id="default"),
            metadata_context,
        )
        is None
    )
    blocked_context = AuthContext(
        subject=subject,
        source="im",
        config_id="default",
        authenticated=True,
        permission_policy=PermissionPolicy(rule_id="r", mcp_allow=("docs-search",)),
        metadata={"tool_mcp_server": "other-server"},
    )
    assert (
        AuthorizationService._permission_rule_denial(
            Resource.named("tool", "other_query", config_id="default"),
            blocked_context,
        )
        == "permission_rule_denied"
    )


def test_tool_catalog_prunes_tools_denied_by_permission_rules():
    from astrbot.core.agent.tool import FunctionTool
    from astrbot.core.skills._skill_snapshot import SkillSnapshot
    from astrbot.core.tool_catalog import ToolCatalogInputs, assemble_tool_catalog_names

    class _McpTool(FunctionTool):
        mcp_server_name: str = "docs-search"

    registered = {
        "shell_exec": FunctionTool(
            name="shell_exec",
            description="shell",
            parameters={"type": "object", "properties": {}},
            required_actions=("tool.local_exec",),
        ),
        "read_file": FunctionTool(
            name="read_file",
            description="read",
            parameters={"type": "object", "properties": {}},
            required_actions=("session.read",),
        ),
        "docs_query": _McpTool(
            name="docs_query",
            description="docs",
            parameters={"type": "object", "properties": {}},
            required_actions=("tool.mcp_read",),
        ),
    }
    policy = PermissionPolicy(
        rule_id="restricted",
        tools_deny=("shell*",),
        mcp_allow=("other-server",),
    )
    names = assemble_tool_catalog_names(
        ToolCatalogInputs(
            snapshot=SkillSnapshot(skills=(), runtime="none"),
            prompt_tools=None,
            surface="im",
            computer_use_runtime="none",
            plugin_names=None,
            registered_tools=registered,
            session_tool_names=frozenset(registered),
            permission_policy=policy,
        )
    )
    assert "read_file" in names
    assert "shell_exec" not in names
    assert "docs_query" not in names
