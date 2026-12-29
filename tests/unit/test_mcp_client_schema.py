import copy
import subprocess
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import Tool
from mcp.types.version import LATEST_PROTOCOL_VERSION

from astrbot.core.agent import mcp_client as mcp_client_module
from astrbot.core.agent.mcp_client import (
    MCPClient,
    MCPTool,
    MCPToolNameAllocationError,
    MCPToolNameAllocator,
    _normalize_mcp_input_schema,
)
from astrbot.core.agent.tool import get_tool_id
from astrbot.core.tools.function_tool_manager import FunctionToolManager

_REPO_ROOT = Path(__file__).resolve().parents[2]

_MCP_GATE_PROBE = """
import asyncio
import importlib.metadata
import sys

installed_version = {installed_version!r}
expected = {expected!r}


class _BlockMCP:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {{"mcp", "mcp_types"}} or fullname.startswith(
            ("mcp.", "mcp_types.")
        ):
            raise ModuleNotFoundError(f"blocked {{fullname}}")
        return None


sys.meta_path.insert(0, _BlockMCP())

_original_version = importlib.metadata.version


def _fake_version(name):
    if name != "mcp":
        return _original_version(name)
    if installed_version is None:
        raise importlib.metadata.PackageNotFoundError(name)
    return installed_version


importlib.metadata.version = _fake_version

from astrbot.core.agent import mcp_client
from astrbot.core.agent.mcp_wire_types import CallToolResult
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
from astrbot.dashboard.services.tools_service import ToolsService

assert ToolLoopAgentRunner is not None
assert FunctionToolExecutor is not None
assert ToolsService is not None
assert CallToolResult(content=[]).content == []
assert mcp_client._MCP_DEPENDENCY_ERROR is not None
assert expected in mcp_client._MCP_DEPENDENCY_ERROR

try:
    asyncio.run(
        mcp_client.MCPClient().connect_to_server(
            {{"command": "python"}}, "demo_server"
        )
    )
except RuntimeError as exc:
    assert expected in str(exc), str(exc)
else:
    raise AssertionError("connect_to_server did not raise the dependency gate")

print("GATE_OK")
"""


class TestNormalizeMcpInputSchema:
    def test_lifts_property_level_required_booleans_to_parent_required_array(self):
        schema = {
            "type": "object",
            "properties": {
                "stock_code": {"type": "string", "required": True},
                "market": {"type": "string", "required": False},
            },
        }

        normalized = _normalize_mcp_input_schema(schema)

        assert normalized["required"] == ["stock_code"]
        assert "required" not in normalized["properties"]["stock_code"]
        assert "required" not in normalized["properties"]["market"]
        assert schema["properties"]["stock_code"]["required"] is True

    def test_preserves_existing_required_arrays_while_fixing_nested_objects(self):
        schema = {
            "type": "object",
            "required": ["server"],
            "properties": {
                "server": {
                    "type": "object",
                    "required": ["transport"],
                    "properties": {
                        "transport": {"type": "string"},
                        "stock_code": {"type": "string", "required": True},
                        "market": {"type": "string", "required": False},
                    },
                }
            },
        }

        normalized = _normalize_mcp_input_schema(schema)

        assert normalized["required"] == ["server"]
        assert normalized["properties"]["server"]["required"] == [
            "transport",
            "stock_code",
        ]
        assert (
            "required"
            not in normalized["properties"]["server"]["properties"]["stock_code"]
        )
        assert (
            "required" not in normalized["properties"]["server"]["properties"]["market"]
        )

    def test_preserves_parent_required_flag_for_nested_object_properties(self):
        schema = {
            "type": "object",
            "properties": {
                "server": {
                    "type": "object",
                    "required": True,
                    "properties": {
                        "transport": {"type": "string", "required": True},
                    },
                }
            },
        }

        normalized = _normalize_mcp_input_schema(schema)

        assert normalized["required"] == ["server"]
        assert normalized["properties"]["server"]["required"] == ["transport"]
        assert (
            "required"
            not in normalized["properties"]["server"]["properties"]["transport"]
        )

    def test_preserves_literal_values_inside_a_property_named_default(self):
        literal = {"properties": {"mode": {"required": True}}}
        values = {
            "const": literal,
            "enum": [literal],
            "default": literal,
            "examples": [literal],
        }
        expected = copy.deepcopy(values)
        schema = {
            "type": "object",
            "properties": {
                "default": {
                    "type": "object",
                    "properties": {"payload": {"required": True, **values}},
                },
            },
        }

        normalized = _normalize_mcp_input_schema(schema)

        nested = normalized["properties"]["default"]
        assert nested["required"] == ["payload"]
        assert nested["properties"]["payload"] == expected

    def test_ignores_non_boolean_required_values_and_non_dict_properties(self):
        schema = {
            "type": "object",
            "properties": {
                "server": "invalid-property-schema",
                "market": {"type": "string", "required": "yes"},
                "stock_code": {"type": "string", "required": True},
            },
        }

        normalized = _normalize_mcp_input_schema(schema)

        assert normalized["required"] == ["stock_code"]
        assert normalized["properties"]["server"] == "invalid-property-schema"
        assert normalized["properties"]["market"]["required"] == "yes"
        assert "required" not in normalized["properties"]["stock_code"]
        assert schema["properties"]["server"] == "invalid-property-schema"
        assert schema["properties"]["market"]["required"] == "yes"


class TestMCPToolSchemaNormalization:
    def test_mcp_tool_accepts_property_level_required_booleans(self):
        mcp_tool = Tool(
            name="quote_lookup",
            description="Lookup a quote",
            inputSchema={
                "type": "object",
                "properties": {
                    "stock_code": {"type": "string", "required": True},
                    "market": {"type": "string", "required": False},
                },
            },
        )

        tool = MCPTool(mcp_tool, MagicMock(), "gf-securities")

        assert tool.parameters["required"] == ["stock_code"]
        assert "required" not in tool.parameters["properties"]["stock_code"]
        assert "required" not in tool.parameters["properties"]["market"]

    def test_mcp_tool_preserves_anyof_null_unions_in_parameters(self):
        category = {
            "anyOf": [{"type": "string"}, {"type": "null"}],
            "default": None,
        }
        mcp_tool = Tool(
            name="browse",
            description="Browse",
            inputSchema={
                "type": "object",
                "properties": {"category": category},
            },
        )

        tool = MCPTool(mcp_tool, MagicMock(), "browser")

        assert tool.parameters["properties"]["category"] == category
        assert tool.input_schema["properties"]["category"] == category

    def test_mcp_tool_keeps_sdk2_metadata_separate_from_input_schema(self):
        mcp_tool = Tool(
            name="report",
            title="Create report",
            description="Create a report",
            inputSchema={"type": "object", "properties": {}},
            outputSchema={
                "type": "object",
                "properties": {"url": {"type": "string"}},
            },
            _meta={"source": "test"},
        )

        tool = MCPTool(mcp_tool, MagicMock(), "reports")

        assert tool.title == "Create report"
        assert tool.input_schema == {"type": "object", "properties": {}}
        assert tool.output_schema == {
            "type": "object",
            "properties": {"url": {"type": "string"}},
        }
        assert tool.meta == {"source": "test"}
        assert "url" not in tool.parameters["properties"]

    def test_mcp_tool_uses_a_safe_name_and_keeps_original_call_name(self):
        mcp_tool = Tool(
            name="t_drive.create/doc",
            description="Create a doc",
            inputSchema={"type": "object", "properties": {}},
        )

        tool = MCPTool(mcp_tool, MagicMock(), "tencent-docs")

        assert len(tool.name) <= 64
        assert tool.name
        assert all(
            char.isascii() and (char.isalnum() or char in "_-") for char in tool.name
        )
        assert tool.mcp_tool_name == "t_drive.create/doc"
        assert get_tool_id(tool) == "mcp:tencent-docs:t_drive.create/doc"

    @pytest.mark.asyncio
    async def test_mcp_tool_calls_the_original_name(self):
        mcp_tool = Tool(
            name="t_drive.create/doc",
            description="Create a doc",
            inputSchema={"type": "object", "properties": {}},
        )
        client = SimpleNamespace(
            _interaction_coordinator=None,
            call_tool=AsyncMock(return_value="ok"),
        )
        tool = MCPTool(mcp_tool, client, "tencent-docs")

        result = await tool.call(SimpleNamespace(tool_call_timeout=7), title="A")

        assert result == "ok"
        client.call_tool.assert_awaited_once_with(
            "t_drive.create/doc", {"title": "A"}, 7
        )


def _mcp_tool(name: str):
    return Tool(
        name=name,
        description="Test MCP tool",
        inputSchema={"type": "object", "properties": {}},
    )


def test_mcp_name_allocator_avoids_illegal_character_and_server_collisions():
    allocator = MCPToolNameAllocator()

    dotted = allocator.allocate("alpha", "a.b")
    underscored = allocator.allocate("alpha", "a_b")
    other_server = allocator.allocate("beta", "a.b")
    long_name = allocator.allocate("alpha", "x" * 300)

    assert len({dotted, underscored, other_server, long_name}) == 4
    for name in (dotted, underscored, other_server, long_name):
        assert 1 <= len(name) <= 64
        assert all(char.isascii() and (char.isalnum() or char in "_-") for char in name)


def test_mcp_name_allocator_reuses_a_mapping_across_reconnect_order():
    allocator = MCPToolNameAllocator()
    first = allocator.allocate("first", "a.b")
    second = allocator.allocate("second", "a.b")

    assert allocator.allocate("second", "a.b") == second
    assert allocator.allocate("first", "a.b") == first


def test_mcp_name_allocator_rejects_an_ambiguous_candidate():
    allocator = MCPToolNameAllocator(lambda _server, _tool: "mcp_fixed")
    assert allocator.allocate("first", "one") == "mcp_fixed"

    with pytest.raises(MCPToolNameAllocationError, match="collision"):
        allocator.allocate("second", "two")


@pytest.mark.asyncio
async def test_mcp_tool_registration_is_stable_and_refuses_empty_names():
    manager = FunctionToolManager()
    client = MagicMock()
    client.tools = [_mcp_tool("a.b"), _mcp_tool("a_b"), _mcp_tool("")]

    first_registered = await manager._register_mcp_tools("alpha", client)
    first_names = [tool.name for tool in first_registered]
    assert len(first_names) == 2
    assert [tool.mcp_tool_name for tool in first_registered] == ["a.b", "a_b"]

    client.tools = list(reversed(client.tools[:-1]))
    second_registered = await manager._register_mcp_tools("alpha", client)
    assert {tool.mcp_tool_name: tool.name for tool in second_registered} == {
        tool.mcp_tool_name: tool.name for tool in first_registered
    }


@pytest.mark.asyncio
async def test_mcp_tool_registration_applies_saved_inactive_state():
    class _Preferences:
        async def global_get(self, key: str, default=None):
            if key == "inactivated_llm_tools":
                return [inactive_name]
            return default

    inactive_name = MCPToolNameAllocator().allocate("alpha", "disabled.tool")
    manager = FunctionToolManager()
    manager.bind_preferences(_Preferences())
    client = MagicMock()
    client.tools = [_mcp_tool("disabled.tool"), _mcp_tool("enabled.tool")]

    registered = await manager._register_mcp_tools("alpha", client)

    assert {tool.mcp_tool_name: tool.active for tool in registered} == {
        "disabled.tool": False,
        "enabled.tool": True,
    }


@pytest.mark.asyncio
async def test_streamable_http_connection_uses_sdk2_client_without_initialize(
    monkeypatch,
):
    client = mcp_client_module.MCPClient()
    client._server_name = "demo"
    calls: list[dict] = []

    class FakeClient:
        protocol_version = "2026-07-28"
        server_capabilities = SimpleNamespace(model_dump=lambda **_kwargs: {})

        def __init__(self, transport, **kwargs):
            calls.append({"transport": transport, **kwargs})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(mcp_client_module, "Client", FakeClient)
    import ipaddress

    monkeypatch.setattr(
        "astrbot.core.utils.outbound_http.resolve_host_addresses",
        lambda hostname, port: [ipaddress.ip_address("93.184.216.34")],
    )

    stack = AsyncExitStack()
    opened = await client._open_client(
        stack,
        {
            "url": "https://example.com/mcp",
            "transport": "streamable_http",
            "headers": {"X-Test": "1"},
            "connect_timeout_seconds": 12,
            "read_timeout_seconds": 56,
            "terminate_on_close": False,
        },
        "demo",
    )

    assert opened.protocol_version == "2026-07-28"
    assert calls[0]["mode"] == "2026-07-28"
    assert not hasattr(opened, "initialize")
    await stack.aclose()


@pytest.mark.asyncio
async def test_sdk2_in_memory_server_uses_modern_client_without_initialize():
    server = MCPServer("modern-test")

    @server.tool()
    def echo(value: str) -> str:
        return value

    async with Client(server, mode=LATEST_PROTOCOL_VERSION) as sdk_client:
        assert sdk_client.protocol_version == "2026-07-28"
        assert [tool.name for tool in (await sdk_client.list_tools()).tools] == ["echo"]
        result = await sdk_client.call_tool("echo", {"value": "hello"})

    assert result.structured_content == {"result": "hello"}


@pytest.mark.asyncio
async def test_mcp_catalog_pagination_is_atomic_and_rejects_repeated_cursors():
    class PagedClient:
        def __init__(self):
            self.cursors: list[str | None] = []

        async def list_tools(self, *, cursor=None):
            self.cursors.append(cursor)
            if cursor is None:
                return SimpleNamespace(
                    tools=[Tool(name="one", inputSchema={})], next_cursor="next"
                )
            return SimpleNamespace(
                tools=[Tool(name="two", inputSchema={})], next_cursor=None
            )

    client = MCPClient()
    client.client = PagedClient()  # type: ignore[assignment]

    assert [tool.name for tool in await client.list_tools_and_save()] == ["one", "two"]
    assert client.client.cursors == [None, "next"]  # type: ignore[union-attr]

    class RepeatingClient:
        async def list_tools(self, *, cursor=None):
            return SimpleNamespace(
                tools=[Tool(name="bad", inputSchema={})], next_cursor="same"
            )

    old_tools = client.tools
    client.client = RepeatingClient()  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="repeated"):
        await client.list_tools_and_save()
    assert client.tools is old_tools


@pytest.mark.asyncio
async def test_catalog_subscription_limit_does_not_reconnect_healthy_client():
    class RejectedSubscription:
        async def __aenter__(self):
            raise MCPError(-32603, "Subscription limit reached")

        async def __aexit__(self, *_args):
            return False

    class RejectingClient:
        def listen(self, **_kwargs):
            return RejectedSubscription()

    client = MCPClient()
    client._server_name = "context7"

    await client._watch_catalog(RejectingClient())  # type: ignore[arg-type]

    assert not client._reconnect_event.is_set()


@pytest.mark.parametrize("version", ["3.0.0", "1.9.0"])
def test_mcp_dependency_error_rejects_unsupported_major(version):
    message = mcp_client_module._mcp_dependency_error(version)

    assert message is not None
    assert f"mcp {version}" in message
    assert "mcp>=2.4.1,<3" in message


def test_mcp_dependency_error_accepts_supported_major():
    assert mcp_client_module._mcp_dependency_error("2.3.0") is None


def test_mcp_dependency_error_reports_missing_distribution():
    message = mcp_client_module._mcp_dependency_error(None)

    assert message is not None
    assert "not installed" in message


@pytest.mark.parametrize(
    ("installed_version", "expected"),
    [
        (None, "MCP Python SDK is not installed"),
        ("1.9.0", "Unsupported MCP SDK version: mcp 1.9.0 is installed"),
    ],
)
def test_unsupported_mcp_distribution_keeps_gate_importable(
    installed_version, expected
):
    script = _MCP_GATE_PROBE.format(
        installed_version=installed_version,
        expected=expected,
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "GATE_OK" in result.stdout


@pytest.mark.parametrize("version", ["3.0.0", "1.9.0"])
@pytest.mark.asyncio
async def test_connect_to_server_rejects_unsupported_mcp_major(monkeypatch, version):
    monkeypatch.setattr(
        mcp_client_module,
        "_MCP_DEPENDENCY_ERROR",
        mcp_client_module._mcp_dependency_error(version),
    )
    client = mcp_client_module.MCPClient()

    with pytest.raises(RuntimeError, match=rf"mcp {version}"):
        await client.connect_to_server({"command": "bash"}, "demo_server")

    assert client._connection_task is None


@pytest.mark.asyncio
async def test_stdio_connect_closes_log_pipe_on_teardown(monkeypatch):
    from contextlib import asynccontextmanager

    pipes = []

    @asynccontextmanager
    async def fake_stdio(_params, errlog=None):
        pipes.append(errlog)
        raise RuntimeError("boom")
        yield

    async def fake_sleep(_delay):
        return None

    monkeypatch.setattr(mcp_client_module, "stdio_client", fake_stdio)
    monkeypatch.setattr(mcp_client_module.asyncio, "sleep", fake_sleep)
    client = mcp_client_module.MCPClient()
    with pytest.raises(RuntimeError, match="boom"):
        await client.connect_to_server({"command": "python"}, "demo")
    await client.cleanup()
    assert pipes and all(
        (p.join(timeout=2) or not p.is_alive()) and p.fd_write is None for p in pipes
    )


@pytest.mark.asyncio
async def test_connect_to_server_retries_initial_connection_once(monkeypatch):
    client = mcp_client_module.MCPClient()
    calls: list[str] = []

    async def fake_run_connection(ready, *, watch_catalog=True):
        calls.append("attempt")
        if len(calls) == 1:
            ready.set_exception(RuntimeError("transient failure"))
            return
        client.connection_status = "connected"
        ready.set_result(None)

    async def fake_sleep(_delay):
        calls.append("sleep")

    monkeypatch.setattr(client, "_run_connection", fake_run_connection)
    monkeypatch.setattr(mcp_client_module.asyncio, "sleep", fake_sleep)

    await client.connect_to_server(
        {"command": "python", "args": ["-m", "demo_mcp_server"]}, "demo_server"
    )

    assert calls == ["attempt", "sleep", "attempt"]
    assert client.connection_status == "connected"
    await client.cleanup()


@pytest.mark.asyncio
async def test_connect_to_server_reports_failure_after_single_retry(monkeypatch):
    client = mcp_client_module.MCPClient()
    attempts = 0

    async def fake_run_connection(ready, *, watch_catalog=True):
        nonlocal attempts
        attempts += 1
        ready.set_exception(RuntimeError(f"failure {attempts}"))

    async def fake_sleep(_delay):
        return None

    monkeypatch.setattr(client, "_run_connection", fake_run_connection)
    monkeypatch.setattr(mcp_client_module.asyncio, "sleep", fake_sleep)

    with pytest.raises(RuntimeError, match="failure 2"):
        await client.connect_to_server(
            {"command": "python", "args": ["-m", "demo_mcp_server"]}, "demo_server"
        )

    assert attempts == 2
    assert client._connection_task is None
