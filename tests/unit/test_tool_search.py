"""Tests for deferred tool discovery behind the ``tool_search`` tool."""

import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.mcp_client import MCPTool
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import ContextWrapper, FunctionTool, ToolSet
from astrbot.core.agent.tool_image_cache import ToolImageCache
from astrbot.core.auth import models as auth_models
from astrbot.core.auth import registry as auth_registry
from astrbot.core.config.migrations import CONFIG_SCHEMA_REVISION, migrate_config_dict
from astrbot.core.tools.tool_search import (
    TOOL_SEARCH_ACTION,
    TOOL_SEARCH_TOOL_NAME,
    DiscoveryState,
    ToolSearchCatalog,
    ToolSearchIndex,
    ToolSearchTool,
    assemble_discovery_tool_set,
    partition_tool_set,
    tokenize_search_text,
)


def _tool(name: str, description: str, **kwargs: Any) -> FunctionTool:
    return FunctionTool(
        name=name,
        description=description,
        parameters={"type": "object", "properties": {}},
        handler=AsyncMock(),
        **kwargs,
    )


def _plugin_tool(name: str, description: str, **kwargs: Any) -> FunctionTool:
    return _tool(
        name,
        description,
        handler_module_path=f"data.plugins.demo.main.{name}",
        **kwargs,
    )


def _builtin_tool(name: str, description: str, **kwargs: Any) -> FunctionTool:
    return _tool(name, description, **kwargs)


def _handoff_tool(name: str = "helper") -> HandoffTool:
    return HandoffTool(SimpleNamespace(name=name))


def _mcp_tool(name: str) -> MCPTool:
    mcp_tool = SimpleNamespace(
        name=name,
        description="Remote lookup",
        input_schema={"type": "object", "properties": {}},
        title=None,
        output_schema=None,
        annotations=None,
        icons=None,
        meta=None,
    )
    return MCPTool(mcp_tool, cast(Any, object()), "server", llm_tool_name="mcp_lookup")


def test_tokenize_search_text_keeps_words_and_cjk_bigrams():
    assert tokenize_search_text("Send Email_2") == ["send", "email", "2"]
    tokens = tokenize_search_text("读取天气")
    assert "读" in tokens
    assert "读取" in tokens
    assert "天气" in tokens


def test_tool_search_index_ranks_matches_and_respects_limit():
    weather = _plugin_tool("weather_lookup", "Get current weather forecast for a city")
    email = _plugin_tool("send_email", "Send an email message to recipients")
    index = ToolSearchIndex((weather, email))

    matches = index.search("weather forecast")
    assert [tool.name for tool, _ in matches] == ["weather_lookup"]

    limited = index.search("send weather", max_results=1)
    assert len(limited) == 1

    assert index.search("") == []
    assert index.search("weather", max_results=0) == []
    assert ToolSearchIndex(()).search("weather") == []


def test_discovery_state_tracks_unique_names_in_order():
    state = DiscoveryState()
    assert len(state) == 0
    assert state.add("b") is True
    assert state.add("a") is True
    assert state.add("b") is False
    assert state.names() == ("b", "a")
    assert "a" in state
    assert len(state) == 2


def test_partition_tool_set_classifies_core_and_deferred_tools():
    tool_set = ToolSet(
        tools=[
            _plugin_tool("plugin_tool", "plugin capability"),
            _builtin_tool("builtin_tool", "builtin capability"),
            _mcp_tool("remote_lookup"),
            _handoff_tool("helper"),
            _plugin_tool("inactive_tool", "disabled", active=False),
        ]
    )

    catalog = partition_tool_set(tool_set, threshold=1, auto_load_builtin=True)

    assert catalog is not None
    assert [tool.name for tool in catalog.core_tools] == [
        "builtin_tool",
        "transfer_to_helper",
    ]
    assert [tool.name for tool in catalog.deferred_tools] == [
        "mcp_lookup",
        "plugin_tool",
    ]
    assert catalog.get_tool("handoff") is None
    assert catalog.get_tool("transfer_to_helper") is catalog.core_tools[1]
    assert catalog.get_tool("plugin_tool") is catalog.deferred_tools[1]


def test_partition_tool_set_moves_builtins_to_deferred_when_disabled():
    from astrbot.core.tool_catalog import TOOL_TASK_TOOL_NAME

    tool_set = ToolSet(
        tools=[
            _plugin_tool("plugin_tool", "plugin capability"),
            _builtin_tool("builtin_tool", "builtin capability"),
            _builtin_tool(TOOL_TASK_TOOL_NAME, "manage timed-out tools"),
            _handoff_tool("helper"),
        ]
    )

    catalog = partition_tool_set(tool_set, threshold=1, auto_load_builtin=False)

    assert catalog is not None
    assert [tool.name for tool in catalog.core_tools] == [
        TOOL_TASK_TOOL_NAME,
        "transfer_to_helper",
    ]
    assert [tool.name for tool in catalog.deferred_tools] == [
        "builtin_tool",
        "plugin_tool",
    ]


def test_partition_tool_set_skips_discovery_at_threshold_and_above():
    tools = [_plugin_tool(f"tool_{index}", "capability") for index in range(3)]
    tool_set = ToolSet(tools=tools)
    assert partition_tool_set(tool_set, threshold=3) is None
    assert partition_tool_set(tool_set, threshold=2) is not None


def test_partition_tool_set_skips_when_disabled_empty_or_colliding():
    tools = [_plugin_tool(f"tool_{index}", "capability") for index in range(3)]
    assert partition_tool_set(ToolSet(tools=tools), threshold=0) is None
    assert partition_tool_set(ToolSet(tools=tools), threshold=-5) is None
    assert partition_tool_set(None, threshold=1) is None

    only_core = ToolSet(
        tools=[
            _builtin_tool("builtin_a", "capability"),
            _builtin_tool("builtin_b", "capability"),
        ]
    )
    assert partition_tool_set(only_core, threshold=1) is None

    colliding = ToolSet(
        tools=[
            *tools,
            _builtin_tool(TOOL_SEARCH_TOOL_NAME, "existing search tool"),
        ]
    )
    assert partition_tool_set(colliding, threshold=1) is None


def test_assemble_discovery_tool_set_keeps_core_prefix_and_appends_discovered():
    tool_set = ToolSet(
        tools=[
            _plugin_tool("z_plugin", "capability"),
            _builtin_tool("alpha_builtin", "capability"),
            _plugin_tool("beta_plugin", "capability"),
            _handoff_tool("helper"),
        ]
    )
    catalog = partition_tool_set(tool_set, threshold=1)
    assert catalog is not None
    state = DiscoveryState()
    search_tool = ToolSearchTool(ToolSearchIndex(catalog.deferred_tools), state)

    initial = assemble_discovery_tool_set(catalog, state, search_tool)
    assert [tool.name for tool in initial.tools] == [
        "alpha_builtin",
        "transfer_to_helper",
        TOOL_SEARCH_TOOL_NAME,
    ]
    assert [tool.name for tool in initial.tools[:2]] == [
        tool.name for tool in catalog.core_tools
    ]

    state.add("beta_plugin")
    state.add("z_plugin")
    discovered = assemble_discovery_tool_set(catalog, state, search_tool)
    assert [tool.name for tool in discovered.tools] == [
        "alpha_builtin",
        "transfer_to_helper",
        TOOL_SEARCH_TOOL_NAME,
        "beta_plugin",
        "z_plugin",
    ]

    repeated = assemble_discovery_tool_set(catalog, state, search_tool)
    assert [tool.name for tool in repeated.tools] == [
        tool.name for tool in discovered.tools
    ]


def test_provider_schemas_preserve_discovery_order():
    catalog = ToolSearchCatalog(
        core_tools=(_builtin_tool("zeta_core", "capability"),),
        deferred_tools=(
            _plugin_tool("alpha_deferred", "capability"),
            _plugin_tool("beta_deferred", "capability"),
        ),
    )
    state = DiscoveryState()
    state.add("beta_deferred")
    state.add("alpha_deferred")
    search_tool = ToolSearchTool(ToolSearchIndex(catalog.deferred_tools), state)
    assembled = assemble_discovery_tool_set(catalog, state, search_tool)

    expected = [
        "zeta_core",
        TOOL_SEARCH_TOOL_NAME,
        "beta_deferred",
        "alpha_deferred",
    ]
    assert [tool.name for tool in assembled.tools] == expected
    assert [
        item["function"]["name"] for item in assembled.openai_chat_completions_schema()
    ] == expected
    assert [item["name"] for item in assembled.openai_responses_schema()] == expected
    assert [item["name"] for item in assembled.anthropic_schema()] == expected
    assert [
        item["name"] for item in assembled.google_schema()["function_declarations"]
    ] == expected


def test_assemble_discovery_tool_set_ignores_core_and_unknown_discovered_names():
    catalog = ToolSearchCatalog(
        core_tools=(_builtin_tool("core", "capability"),),
        deferred_tools=(_plugin_tool("deferred", "capability"),),
    )
    state = DiscoveryState()
    state.add("core")
    state.add("missing")
    state.add("deferred")
    search_tool = ToolSearchTool(ToolSearchIndex(catalog.deferred_tools), state)

    assembled = assemble_discovery_tool_set(catalog, state, search_tool)

    assert [tool.name for tool in assembled.tools] == [
        "core",
        TOOL_SEARCH_TOOL_NAME,
        "deferred",
    ]


@pytest.mark.asyncio
async def test_tool_search_tool_reports_matches_and_records_discovery():
    deferred = (
        _plugin_tool("weather_lookup", "Get current weather forecast for a city"),
        _plugin_tool("send_email", "Send an email message to recipients"),
    )
    state = DiscoveryState()
    tool = ToolSearchTool(ToolSearchIndex(deferred), state, max_results=1)
    assert tool.required_actions == (TOOL_SEARCH_ACTION,)

    payload = json.loads(await tool.call(None, query="weather forecast"))
    assert payload["query"] == "weather forecast"
    assert payload["total_found"] == 1
    assert [match["name"] for match in payload["matches"]] == ["weather_lookup"]
    assert state.names() == ("weather_lookup",)

    empty = json.loads(await tool.call(None, query="   "))
    assert empty["error"] == "Query parameter is empty."
    assert empty["matches"] == []
    assert empty["total_found"] == 0

    unrelated = json.loads(await tool.call(None, query="quantum entanglement"))
    assert unrelated["matches"] == []


def test_tool_search_action_is_registered_for_authorization():
    assert TOOL_SEARCH_ACTION in auth_models.ACTIONS
    grants = auth_registry.ACTION_ROLE_GRANTS[TOOL_SEARCH_ACTION]
    assert auth_registry.Role.MEMBER in grants
    assert auth_registry.Role.ROOT in grants


class _NoopHooks(BaseAgentRunHooks):
    pass


class _NoopExecutor:
    @classmethod
    def execute(cls, tool, run_context, **tool_args):
        del tool, run_context, tool_args

        async def generator():
            if False:
                yield None

        return generator()


def _make_runner(tmp_path) -> ToolLoopAgentRunner:
    return ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))


async def _reset_runner(
    runner: ToolLoopAgentRunner,
    tool_set: ToolSet,
    *,
    tool_schema_mode: str = "full",
    threshold: int = 25,
    max_results: int = 5,
    auto_load_builtin: bool = True,
) -> ProviderRequest:
    request = ProviderRequest(prompt=None, func_tool=tool_set, contexts=[])
    provider = SimpleNamespace(provider_config={})
    run_context = ContextWrapper(context=SimpleNamespace(event=SimpleNamespace()))
    await runner.reset(
        provider=cast(Any, provider),
        request=request,
        run_context=run_context,
        tool_executor=cast(Any, _NoopExecutor()),
        agent_hooks=_NoopHooks(),
        tool_schema_mode=tool_schema_mode,
        tool_search_threshold=threshold,
        tool_search_max_results=max_results,
        tool_search_auto_load_builtin=auto_load_builtin,
    )
    return request


@pytest.mark.asyncio
async def test_runner_defers_plugin_tools_behind_tool_search(tmp_path):
    tool_set = ToolSet(
        tools=[
            _plugin_tool("weather_lookup", "Get current weather forecast for a city"),
            _plugin_tool("send_email", "Send an email message to recipients"),
            _builtin_tool("alpha_builtin", "Builtin capability"),
        ]
    )
    runner = _make_runner(tmp_path)
    request = await _reset_runner(runner, tool_set, threshold=1)

    provider_tools = runner._func_tool_for_provider()
    assert provider_tools is not None
    assert [tool.name for tool in provider_tools.tools] == [
        "alpha_builtin",
        TOOL_SEARCH_TOOL_NAME,
    ]
    search_tool = provider_tools.get_tool(TOOL_SEARCH_TOOL_NAME)
    assert search_tool is not None
    assert request.func_tool is not tool_set
    assert tool_set.get_tool(TOOL_SEARCH_TOOL_NAME) is None
    assert request.func_tool.get_tool("weather_lookup") is not None
    assert request.func_tool.get_tool(TOOL_SEARCH_TOOL_NAME) is search_tool
    assert runner.run_context.tools is request.func_tool

    await search_tool.call(None, query="weather forecast")

    after_discovery = runner._func_tool_for_provider()
    assert after_discovery is not None
    assert [tool.name for tool in after_discovery.tools] == [
        "alpha_builtin",
        TOOL_SEARCH_TOOL_NAME,
        "weather_lookup",
    ]

    runner.run_context.messages = []
    after_compaction = runner._func_tool_for_provider()
    assert after_compaction is not None
    assert [tool.name for tool in after_compaction.tools] == [
        "alpha_builtin",
        TOOL_SEARCH_TOOL_NAME,
        "weather_lookup",
    ]


@pytest.mark.asyncio
async def test_runner_trusted_usage_includes_discovered_schema_delta(tmp_path):
    tool_set = ToolSet(
        tools=[
            _plugin_tool("tool_1", "First capability"),
            _plugin_tool("tool_2", "Second capability"),
            _plugin_tool("tool_3", "Third capability"),
            _builtin_tool("alpha_builtin", "Builtin capability"),
        ]
    )
    runner = _make_runner(tmp_path)
    request = await _reset_runner(runner, tool_set, threshold=1)
    request.conversation = SimpleNamespace(token_usage=100)
    runner._usage_prefix_length = 0
    before = runner._trusted_token_usage()
    provider_tools = runner._func_tool_for_provider()
    assert provider_tools is not None
    search_tool = provider_tools.get_tool(TOOL_SEARCH_TOOL_NAME)
    assert search_tool is not None

    await search_tool.call(None, query="first capability")

    after = runner._trusted_token_usage()
    assert before > 0
    assert after > before


@pytest.mark.asyncio
async def test_runner_reuses_caller_tool_set_across_runs(tmp_path):
    tool_set = ToolSet(
        tools=[
            _plugin_tool("weather_lookup", "Get current weather forecast for a city"),
            _plugin_tool("send_email", "Send an email message to recipients"),
            _builtin_tool("alpha_builtin", "Builtin capability"),
        ]
    )
    for _ in range(2):
        runner = _make_runner(tmp_path)
        request = await _reset_runner(runner, tool_set, threshold=1)
        assert runner._tool_search_catalog is not None
        assert request.func_tool.get_tool(TOOL_SEARCH_TOOL_NAME) is not None
        provider_tools = runner._func_tool_for_provider()
        assert provider_tools is not None
        assert [tool.name for tool in provider_tools.tools] == [
            "alpha_builtin",
            TOOL_SEARCH_TOOL_NAME,
        ]
    assert tool_set.get_tool(TOOL_SEARCH_TOOL_NAME) is None


@pytest.mark.asyncio
async def test_runner_skips_discovery_when_disabled_or_not_full_mode(tmp_path):
    tools = [_plugin_tool(f"tool_{index}", "Deferred capability") for index in range(4)]
    disabled_runner = _make_runner(tmp_path)
    await _reset_runner(disabled_runner, ToolSet(tools=list(tools)), threshold=0)
    disabled_provider_tools = disabled_runner._func_tool_for_provider()
    assert disabled_provider_tools is not None
    assert sorted(tool.name for tool in disabled_provider_tools.tools) == [
        f"tool_{index}" for index in range(4)
    ]
    assert disabled_provider_tools.get_tool(TOOL_SEARCH_TOOL_NAME) is None
    assert disabled_runner._tool_search_catalog is None

    light_runner = _make_runner(tmp_path)
    await _reset_runner(
        light_runner,
        ToolSet(tools=list(tools)),
        threshold=1,
        tool_schema_mode="skills_like",
    )
    assert light_runner._tool_search_catalog is None
    assert light_runner._func_tool_for_provider() is not None


def test_revision_fourteen_materializes_tool_search_defaults():
    conf = {
        "schema_revision": 13,
        "agent_runner": {
            "runner_type": "local",
            "config": {
                "misc": {
                    "tool_search_threshold": 40,
                    "unrelated": True,
                }
            },
        },
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["agent_runner"]["config"]["misc"] == {
        "tool_search_threshold": 40,
        "tool_search_max_results": 5,
        "tool_search_auto_load_builtin": True,
        "unrelated": True,
    }
    snapshot = json.dumps(conf, sort_keys=True)
    assert migrate_config_dict(conf) is False
    assert json.dumps(conf, sort_keys=True) == snapshot


def test_revision_fourteen_skips_third_party_and_malformed_runners():
    third_party = {
        "schema_revision": 13,
        "agent_runner": {"runner_type": "dify", "config": {}},
    }
    assert migrate_config_dict(third_party) is True
    assert "misc" not in third_party["agent_runner"]["config"]

    missing_config = {
        "schema_revision": 13,
        "agent_runner": {"runner_type": "local"},
    }
    assert migrate_config_dict(missing_config) is True
    assert "config" not in missing_config["agent_runner"]
