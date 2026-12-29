import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_runtime.computer.booters.local import LocalShellComponent
from astrbot.core.astr_agent_runtime.tools.computer_tools import shell as shell_tools
from astrbot.core.astr_agent_runtime.tools.computer_tools.shell import (
    ExecuteShellTool,
    ShellSessionTool,
)
from astrbot.core.astr_agent_runtime.tools.computer_tools.util import (
    get_local_permission_policy,
)
from astrbot.core.astr_agent_runtime.tools.message_tools import SendMessageToUserTool
from astrbot.core.astr_agent_runtime.tools.web_search_tools import WEB_SEARCH_TOOL_NAMES
from astrbot.core.auth.models import Role
from astrbot.core.config.default import DEFAULT_SHELL_BLOCKLIST
from astrbot.core.tools import function_tool_manager as ftm
from astrbot.core.tools.function_tool_manager import FunctionToolManager
from astrbot.core.tools.web_search_router import WebFetchTool, WebSearchTool
from tests.fixtures.auth import attach_authorized_tool_context


class _MemoryPreferences:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}

    async def global_get(self, key: str, default: object = None) -> object:
        return self.values.get(key, default)

    async def global_put(self, key: str, value: object) -> None:
        self.values[key] = value


preferences = _MemoryPreferences()


def test_get_builtin_tool_by_class_returns_cached_instance():
    manager = FunctionToolManager()

    tool_by_class = manager.get_builtin_tool(SendMessageToUserTool)
    tool_by_name = manager.get_builtin_tool("send_message_to_user")

    assert tool_by_class is tool_by_name
    assert manager.get_tool("send_message_to_user") is tool_by_class
    assert tool_by_class.name == "send_message_to_user"


def test_knowledge_base_tool_config_status_tracks_grouped_key():
    manager = FunctionToolManager()

    statuses = manager.get_builtin_tool_config_statuses(
        "astr_kb_search",
        [
            {
                "conf_id": "default",
                "conf_name": "default",
                "config": {"knowledge_base": {"agentic_mode": True}},
            },
            {
                "conf_id": "disabled",
                "conf_name": "disabled",
                "config": {"knowledge_base": {"agentic_mode": False}},
            },
        ],
    )

    assert [status["enabled"] for status in statuses] == [True, False]
    assert statuses[1]["failed_conditions"][0]["key"] == "knowledge_base.agentic_mode"


def test_builtin_tool_discovery_is_scoped_to_each_manager_instance():
    """A previous runtime's discovery cannot populate another runtime's tools."""
    first = FunctionToolManager()
    second = FunctionToolManager()

    first.get_builtin_tool(SendMessageToUserTool)

    assert (
        first._builtin_tool_classes_by_name is not second._builtin_tool_classes_by_name
    )
    assert first.builtin_func_list
    assert second.builtin_func_list == {}

    second_tool = second.get_builtin_tool("send_message_to_user")

    assert second_tool is not first.get_builtin_tool("send_message_to_user")
    assert second_tool.name == "send_message_to_user"


def test_builtin_tool_ignores_inactivated_llm_tools():
    manager = FunctionToolManager()
    manager.bind_preferences(preferences)
    asyncio.run(
        preferences.global_put("inactivated_llm_tools", ["send_message_to_user"])
    )

    try:
        tool = manager.get_builtin_tool(SendMessageToUserTool)
        assert tool.active is True
    finally:
        asyncio.run(preferences.global_put("inactivated_llm_tools", []))


def test_computer_tools_are_registered_as_builtin_tools():
    manager = FunctionToolManager()

    tool = manager.get_builtin_tool(ExecuteShellTool)

    assert tool.name == "astrbot_execute_shell"
    assert tool.parameters["properties"]["background"]["default"] is False
    assert manager.is_builtin_tool("astrbot_execute_shell") is True
    assert manager.is_builtin_tool("astrbot_shell_session") is True


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("echo '#'", False),
        ("echo '&'", False),
        ("echo foo#bar &", True),
        ("echo 'unterminated", False),
        ("firefox & # already detached", True),
        ("nohup firefox >/tmp/astrbot-firefox.log 2>&1 &", True),
        ("firefox", False),
    ],
)
def test_is_self_detached_command_handles_quotes_and_comments(command, expected):
    from astrbot.core.astr_agent_runtime.tools.computer_tools.shell import (
        _is_self_detached_command,
    )

    assert _is_self_detached_command(command) is expected


def test_web_search_tools_are_registered_as_builtin_tools():
    manager = FunctionToolManager()

    search_tool = manager.get_builtin_tool(WebSearchTool)
    fetch_tool = manager.get_builtin_tool(WebFetchTool)

    assert search_tool.name == "web_search"
    assert fetch_tool.name == "web_fetch"
    assert manager.is_builtin_tool("web_search") is True
    assert manager.is_builtin_tool("web_fetch") is True
    assert "web_fetch" in WEB_SEARCH_TOOL_NAMES
    for legacy_name in (
        "tavily_extract_web_page",
        "firecrawl_extract_web_page",
        "exa_get_contents",
        "deepseek_fetch_web_page",
    ):
        assert manager.is_builtin_tool(legacy_name) is False
        assert legacy_name not in WEB_SEARCH_TOOL_NAMES


@pytest.mark.asyncio
async def test_mcp_connection_test_uses_initial_catalog_without_subscription(
    monkeypatch,
):
    seen = {}

    async def fake_connect(self, config, name, *, watch_catalog=True):
        seen["watch_catalog"] = watch_catalog
        self.tools = [SimpleNamespace(name="demo")]

    async def fake_cleanup(self):
        return None

    monkeypatch.setattr(ftm.MCPClient, "connect_to_server", fake_connect)
    monkeypatch.setattr(ftm.MCPClient, "cleanup", fake_cleanup)

    result = await FunctionToolManager.test_mcp_server_connection(
        {"url": "https://example.com/mcp"}
    )

    assert result == ["demo"]
    assert seen == {"watch_catalog": False}


@pytest.mark.asyncio
async def test_mcp_shutdown_cleanup_runs_in_lifecycle_task(monkeypatch):
    """Disabling an MCP server must clean up in the task that connected.

    anyio cancel scopes entered in connect_to_server() can only be exited
    from the same task, otherwise the scope state is corrupted and its
    cancellation loop spins at 100% CPU (#9068).
    """
    manager = FunctionToolManager()
    seen = {}

    async def fake_connect(self, config, name):
        seen["connect_task"] = asyncio.current_task()

    async def fake_list_tools(self):
        self.tools = []

    async def fake_cleanup(self):
        seen["cleanup_task"] = asyncio.current_task()

    monkeypatch.setattr(ftm.MCPClient, "connect_to_server", fake_connect)
    monkeypatch.setattr(ftm.MCPClient, "list_tools_and_save", fake_list_tools)
    monkeypatch.setattr(ftm.MCPClient, "cleanup", fake_cleanup)

    await manager.enable_mcp_server("dummy", {"command": "python"}, timeout=5)
    await manager.disable_mcp_server("dummy", timeout=5)

    assert seen["cleanup_task"] is seen["connect_task"]
    assert "dummy" not in manager.mcp_server_runtime_view
    assert not hasattr(manager, "mcp_client_dict")


@pytest.mark.asyncio
async def test_mcp_shutdown_propagates_cancellation(monkeypatch):
    """Cancellation is not swallowed while a client is being closed."""
    manager = FunctionToolManager()
    cleanup_calls = []

    async def fake_connect(self, config, name):
        pass

    async def fake_list_tools(self):
        self.tools = []

    async def fake_cleanup(self):
        cleanup_calls.append(asyncio.current_task())
        if len(cleanup_calls) == 1:
            raise asyncio.CancelledError()

    monkeypatch.setattr(ftm.MCPClient, "connect_to_server", fake_connect)
    monkeypatch.setattr(ftm.MCPClient, "list_tools_and_save", fake_list_tools)
    monkeypatch.setattr(ftm.MCPClient, "cleanup", fake_cleanup)

    await manager.enable_mcp_server("dummy", {"command": "python"}, timeout=5)
    with pytest.raises(asyncio.CancelledError):
        await manager.disable_mcp_server("dummy", timeout=5)

    assert len(cleanup_calls) == 1
    assert "dummy" not in manager.mcp_server_runtime_view


@pytest.mark.asyncio
async def test_mcp_registration_error_surfaces_instead_of_timeout(monkeypatch):
    """A tool that cannot be registered must fail fast with the real error.

    Registration happens after the handshake succeeded, so an exception raised
    there used to kill the lifecycle task silently and resurface as an
    initialization timeout long after the connection was actually usable.
    """

    def mcp_tool(name: str):
        return SimpleNamespace(
            name=name,
            description="",
            input_schema={},
            title=None,
            output_schema=None,
            annotations=None,
            icons=None,
            meta=None,
        )

    manager = FunctionToolManager()
    cleanup_calls = []
    previous_tool = ftm.MCPTool(
        mcp_tool=mcp_tool("previous_tool"),
        mcp_client=SimpleNamespace(),
        mcp_server_name="dummy",
    )
    manager.func_list.append(previous_tool)

    async def fake_connect(self, config, name):
        # A tool without an input_schema cannot be wrapped as an MCPTool.
        self.tools = [SimpleNamespace(name="new_tool", description="")]

    async def fake_list_tools(self):
        self.tools = []

    async def fake_cleanup(self):
        cleanup_calls.append(self)

    monkeypatch.setattr(ftm.MCPClient, "connect_to_server", fake_connect)
    monkeypatch.setattr(ftm.MCPClient, "list_tools_and_save", fake_list_tools)
    monkeypatch.setattr(ftm.MCPClient, "cleanup", fake_cleanup)

    start = asyncio.get_running_loop().time()
    with pytest.raises(AttributeError, match="input_schema"):
        await manager.enable_mcp_server("dummy", {"command": "python"}, timeout=5)
    elapsed = asyncio.get_running_loop().time() - start

    assert elapsed < 2, "registration errors must not wait for the timeout"
    assert len(cleanup_calls) == 1
    assert "dummy" not in manager.mcp_server_runtime_view
    assert manager.func_list == [previous_tool], (
        "failed registration must not touch func_list"
    )


@pytest.mark.asyncio
async def test_modelscope_sync_enables_only_synced_servers(monkeypatch):
    class FakeResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def json(self):
            return {
                "data": {
                    "mcp_server_list": [
                        {
                            "name": "valid",
                            "operational_urls": [
                                {
                                    "url": "https://example.com/mcp",
                                    "transport": "streamable_http",
                                }
                            ],
                        },
                        {"name": "missing-url", "operational_urls": []},
                        {"name": "empty-url", "operational_urls": [{}]},
                        {"operational_urls": [{"url": "https://example.com/no-name"}]},
                    ]
                }
            }

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, *_args, **_kwargs):
            return FakeResponse()

    saved_configs = []
    enabled_servers = []
    default_config = {"mcpServers": {}}
    manager = FunctionToolManager()

    async def fake_enable_mcp_server(name, config):
        enabled_servers.append((name, config))

    monkeypatch.setattr(ftm.aiohttp, "ClientSession", lambda **kwargs: FakeSession())
    monkeypatch.setattr(manager, "load_mcp_config", lambda: default_config)
    monkeypatch.setattr(manager, "save_mcp_config", saved_configs.append)
    monkeypatch.setattr(manager, "enable_mcp_server", fake_enable_mcp_server)
    monkeypatch.setattr(
        manager,
        "test_mcp_server_connection",
        AsyncMock(return_value=["demo"]),
    )

    await manager.sync_modelscope_mcp_servers("token")

    assert default_config == {"mcpServers": {}}
    assert saved_configs == [
        {
            "mcpServers": {
                "valid": {
                    "url": "https://example.com/mcp",
                    "transport": "streamable_http",
                    "active": True,
                }
            }
        }
    ]
    assert enabled_servers == [
        (
            "valid",
            {
                "url": "https://example.com/mcp",
                "transport": "streamable_http",
                "active": True,
            },
        )
    ]


def test_log_safe_mcp_debug_config_redacts_command_and_url():
    manager = FunctionToolManager()
    manager._log_safe_mcp_debug_config(
        {"command": ["uv", "run", "secret-token"], "args": ["--token", "abc"]}
    )
    manager._log_safe_mcp_debug_config(
        {"url": "https://user:pass@example.com:8080/mcp?token=1"}
    )
    manager._log_safe_mcp_debug_config({"url": "not a url"})


def test_shell_session_schema_supports_line_writes():
    from astrbot.core.astr_agent_runtime.tools.computer_tools import ShellSessionTool

    tool = ShellSessionTool()
    assert "write_line" in tool.parameters["properties"]["action"]["enum"]
    assert tool.parameters["properties"]["yield_time_ms"]["maximum"] == 300_000


def _local_shell_tool_context(
    monkeypatch,
    tmp_path,
    *,
    network_mode: str,
    admin_extra: dict | None = None,
):
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_process_sandbox_status",
        lambda: {"status": "detected"},
    )
    monkeypatch.setattr(shell_tools, "workspace_root", lambda _umo: tmp_path / "ws")
    shell_component = LocalShellComponent()
    event = SimpleNamespace(
        unified_msg_origin="onebot:FriendMessage:user123",
        role="admin",
        get_sender_id=lambda: "test-user",
        get_platform_name=lambda: "onebot",
    )
    runtime = SimpleNamespace(
        get_config=lambda **_kwargs: {
            "provider_settings": {
                "computer_use_runtime": "local",
                "computer_use_local_permissions": {
                    "admin": {
                        "allow_execution": True,
                        "filesystem_scope": "workspace",
                        "network": {
                            "mode": network_mode,
                            "allowed_domains": [],
                            "denied_domains": [],
                            "allow_private_network": False,
                            "allow_loopback": False,
                        },
                        "filesystem": {"deny_read": [], "deny_write": []},
                        "unix_sockets": {"mode": "deny", "allowed_paths": []},
                        **(admin_extra or {}),
                    }
                },
            }
        },
        computer_runtime=SimpleNamespace(
            get_local_booter=lambda: SimpleNamespace(shell=shell_component)
        ),
    )
    attach_authorized_tool_context(
        event,
        runtime,
        "tool.local_exec",
        effective_role=Role.INSTANCE_OPERATOR,
    )
    context = ContextWrapper(
        context=SimpleNamespace(event=event, context=runtime),
        tool_call_timeout=60,
    )
    return context, shell_component


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("network_mode", "exit_code", "expect_notice"),
    [
        ("off", 0, False),
        ("off", 1, True),
        ("allowlist", 1, True),
        ("unrestricted", 1, True),
    ],
)
async def test_execute_shell_reports_network_policy_only_on_failure(
    monkeypatch, tmp_path, network_mode, exit_code, expect_notice
):
    context, shell_component = _local_shell_tool_context(
        monkeypatch, tmp_path, network_mode=network_mode
    )
    result = {
        "session_id": "sh_test",
        "status": "completed",
        "exit_code": exit_code,
        "stdout": "done",
        "stderr": "",
        "cursor": 1,
        "has_more": False,
        "session_closed": True,
    }
    monkeypatch.setattr(
        LocalShellComponent, "exec_managed", AsyncMock(return_value=result)
    )

    success = json.loads(
        await ExecuteShellTool().call(context, command="echo done", timeout=10)
    )
    exec_kwargs = LocalShellComponent.exec_managed.await_args.kwargs
    assert exec_kwargs["command_mode"] == "blocklist"
    assert exec_kwargs["commands"] == tuple(DEFAULT_SHELL_BLOCKLIST)
    policy = get_local_permission_policy(context)
    assert policy.requires_sandbox
    notice = policy.network_notice
    assert success["exit_code"] == exit_code
    if expect_notice:
        assert success["policy_notice"] == notice
    else:
        assert "policy_notice" not in success

    monkeypatch.setattr(
        LocalShellComponent, "exec_managed", AsyncMock(side_effect=RuntimeError("boom"))
    )
    error = await ExecuteShellTool().call(context, command="echo done", timeout=10)
    assert error == f"Error executing command: boom\n{notice}"


@pytest.mark.asyncio
async def test_execute_shell_passes_role_shell_filter(monkeypatch, tmp_path):
    context, _ = _local_shell_tool_context(
        monkeypatch,
        tmp_path,
        network_mode="off",
        admin_extra={
            "shell_command_mode": "allowlist",
            "shell_command_allowlist": ["echo allowed"],
        },
    )
    result = {
        "session_id": "sh_test",
        "status": "completed",
        "exit_code": 0,
        "stdout": "allowed",
        "stderr": "",
        "cursor": 1,
        "has_more": False,
        "session_closed": True,
    }
    monkeypatch.setattr(
        LocalShellComponent, "exec_managed", AsyncMock(return_value=result)
    )

    await ExecuteShellTool().call(context, command="echo allowed", timeout=10)

    exec_kwargs = LocalShellComponent.exec_managed.await_args.kwargs
    assert exec_kwargs["command_mode"] == "allowlist"
    assert exec_kwargs["commands"] == ("echo allowed",)


@pytest.mark.asyncio
async def test_execute_shell_invalid_filter_fails_closed(monkeypatch, tmp_path):
    context, _ = _local_shell_tool_context(
        monkeypatch,
        tmp_path,
        network_mode="off",
        admin_extra={"shell_command_mode": "invalid"},
    )
    exec_mock = AsyncMock()
    monkeypatch.setattr(LocalShellComponent, "exec_managed", exec_mock)

    error = await ExecuteShellTool().call(context, command="echo done", timeout=10)

    assert "invalid" in error.lower()
    assert "shell_command_mode" in error
    exec_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("network_mode", "status", "exit_code", "expect_notice"),
    [
        ("off", "completed", 0, False),
        ("off", "failed", 1, True),
        ("allowlist", "failed", 1, True),
        ("unrestricted", "failed", 1, True),
    ],
)
async def test_shell_session_reports_network_policy_only_on_failure(
    monkeypatch, tmp_path, network_mode, status, exit_code, expect_notice
):
    context, _ = _local_shell_tool_context(
        monkeypatch, tmp_path, network_mode=network_mode
    )
    monkeypatch.setattr(
        LocalShellComponent,
        "poll_session",
        AsyncMock(
            return_value={
                "session_id": "sh_test",
                "status": status,
                "exit_code": exit_code,
            }
        ),
    )

    payload = json.loads(
        await ShellSessionTool().call(
            context, action="poll", session_id="sh_test", yield_time_ms=0
        )
    )
    policy = get_local_permission_policy(context)
    assert policy.requires_sandbox
    notice = policy.network_notice
    if expect_notice:
        assert payload["policy_notice"] == notice
    else:
        assert "policy_notice" not in payload

    monkeypatch.setattr(
        LocalShellComponent,
        "poll_session",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    error = await ShellSessionTool().call(
        context, action="poll", session_id="sh_test", yield_time_ms=0
    )
    assert error == f"Error managing shell session: boom\n{notice}"
