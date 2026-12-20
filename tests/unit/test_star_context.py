from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.agent.message import TextPart
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.tool_image_cache import ToolImageCache
from astrbot.core.astr_agent_runtime.computer.computer_client import ComputerRuntime
from astrbot.core.astr_agent_runtime.tools.computer_tools.python import LocalPythonTool
from astrbot.core.astr_agent_runtime.tools.computer_tools.shell import (
    ExecuteShellTool,
    ShellSessionTool,
)
from astrbot.core.astr_agent_runtime.tools.computer_tools.util import (
    LOCAL_NETWORK_POLICY_NOTICE,
)
from astrbot.core.execution_context import CoreExecutionContext
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.send_result import PlatformSendResult
from astrbot.core.provider.provider import Provider
from astrbot.core.runtime_catalogs import RuntimeCatalogs
from astrbot.core.star.plugin_context import PluginContext, PreferenceCapability
from astrbot.core.star.star import StarMetadata


def make_context() -> CoreExecutionContext:
    context = CoreExecutionContext.__new__(CoreExecutionContext)
    context.catalogs = RuntimeCatalogs()
    return context


def make_initialized_context() -> CoreExecutionContext:
    from asyncio import Queue

    return CoreExecutionContext(
        event_queue=Queue(),
        config=MagicMock(),
        db=MagicMock(),
        provider_manager=MagicMock(),
        platform_manager=MagicMock(),
        conversation_manager=MagicMock(),
        message_history_manager=MagicMock(),
        prompt_manager=MagicMock(),
        astrbot_config_mgr=MagicMock(),
        knowledge_base_manager=MagicMock(),
        cron_manager=MagicMock(),
        preferences=MagicMock(),
        html_renderer=MagicMock(),
        file_token_service=MagicMock(),
        catalogs=RuntimeCatalogs(),
        computer_runtime=ComputerRuntime(),
        tool_image_cache=MagicMock(spec=ToolImageCache),
    )


def make_tool(name: str, module_path: str) -> FunctionTool:
    tool = FunctionTool(
        name=name,
        description="test tool",
        parameters={"type": "object", "properties": {}},
    )
    tool.__module__ = module_path
    return tool


def test_add_llm_tools_resolves_subdirectory_plugin_without_name_prefix():
    context = make_context()
    context.catalogs.plugins.publish(
        StarMetadata(
            name="Custom Plugin",
            root_dir_name="custom_plugin",
            module_path="data.plugins.custom_plugin.main",
        )
    )
    tool = make_tool("search", "custom_plugin.tools.search")

    context.add_llm_tools(tool)

    assert tool.handler_module_path == "data.plugins.custom_plugin.main"


def test_add_llm_tools_uses_registered_non_main_plugin_entrypoint():
    context = make_context()
    context.catalogs.plugins.publish(
        StarMetadata(
            name="Custom Plugin",
            module_path="data.plugins.custom_plugin.custom_plugin",
        )
    )
    tool = make_tool("search", "custom_plugin.tools.search")

    context.add_llm_tools(tool)

    assert tool.handler_module_path == "data.plugins.custom_plugin.custom_plugin"


def test_add_llm_tools_resolves_prefixed_subdirectory_tool_from_registry():
    context = make_context()
    context.catalogs.plugins.publish(
        StarMetadata(
            name="Custom Plugin",
            root_dir_name="custom_plugin",
            module_path="data.plugins.custom_plugin.custom_plugin",
        )
    )
    tool = make_tool("search", "data.plugins.custom_plugin.tools.search")

    context.add_llm_tools(tool)

    assert tool.handler_module_path == "data.plugins.custom_plugin.custom_plugin"


def test_add_llm_tools_does_not_treat_unknown_module_as_plugin():
    context = make_context()
    context.catalogs.plugins.publish(
        StarMetadata(
            name="Custom Plugin",
            root_dir_name="custom_plugin",
            module_path="data.plugins.custom_plugin.main",
        )
    )
    tool = make_tool("search", "external_package.tools.search")

    context.add_llm_tools(tool)

    assert tool.handler_module_path == "external_package.tools.search"


def test_add_llm_tools_handles_empty_tool_module_path():
    context = make_context()
    tool = make_tool("search", "")

    context.add_llm_tools(tool)

    assert tool.handler_module_path == ""


def test_context_mutable_state_is_not_shared_between_instances():
    first = make_initialized_context()
    second = make_initialized_context()

    first.register_task(SimpleNamespace(), "task")
    first._star_manager = object()

    assert second._register_tasks == []
    assert second._star_manager is None
    assert first.dashboard_extension_registry is not second.dashboard_extension_registry


def test_context_commit_event_returns_false_when_queue_is_full():
    from asyncio import Queue

    context = make_initialized_context()
    context._event_queue = Queue(maxsize=1)
    context._event_queue.put_nowait(SimpleNamespace(unified_msg_origin="first"))

    result = context.commit_event(SimpleNamespace(unified_msg_origin="second"))

    assert result is False


@pytest.mark.asyncio
async def test_send_message_returns_platform_send_result():
    context = make_initialized_context()
    context._platform_manager.send_to_session = AsyncMock(
        return_value=PlatformSendResult(
            platform_id="telegram",
            success=True,
            target="chat-1",
            message_count=1,
        )
    )
    session = MessageSession.from_str("telegram:FriendMessage:chat-1")
    message_chain = MessageChain(chain=[Plain("hello")])

    result = await context.send_message(session, message_chain)

    assert result.success is True
    assert result.platform_id == "telegram"
    assert result.target == "chat-1"
    context._platform_manager.send_to_session.assert_awaited_once_with(
        session, message_chain
    )


@pytest.mark.asyncio
async def test_send_message_returns_failure_when_platform_missing():
    context = make_initialized_context()
    context._platform_manager.send_to_session = AsyncMock(
        return_value=PlatformSendResult(
            platform_id="telegram",
            success=False,
            target="chat-1",
            message_count=1,
            error_message="platform adapter not found",
        )
    )
    session = MessageSession.from_str("telegram:FriendMessage:chat-1")
    message_chain = MessageChain(chain=[Plain("hello")])

    result = await context.send_message(session, message_chain)

    assert result == PlatformSendResult(
        platform_id="telegram",
        success=False,
        target="chat-1",
        message_count=1,
        error_message="platform adapter not found",
    )
    context._platform_manager.send_to_session.assert_awaited_once_with(
        session, message_chain
    )


@pytest.mark.asyncio
async def test_send_message_returns_failure_when_adapter_rejects_payload():
    context = make_initialized_context()
    context._platform_manager.send_to_session = AsyncMock(
        return_value=PlatformSendResult(
            platform_id="telegram",
            success=False,
            target="chat-1",
            message_count=1,
            error_message="adapter rejected payload",
        )
    )
    session = MessageSession.from_str("telegram:FriendMessage:chat-1")
    message_chain = MessageChain(chain=[Plain("hello")])

    result = await context.send_message(session, message_chain)

    assert result == PlatformSendResult(
        platform_id="telegram",
        success=False,
        target="chat-1",
        message_count=1,
        error_message="adapter rejected payload",
    )
    context._platform_manager.send_to_session.assert_awaited_once_with(
        session, message_chain
    )


@pytest.mark.asyncio
async def test_context_invoke_platform_action_delegates_to_platform_manager():
    context = make_initialized_context()
    context._platform_manager.invoke_action = AsyncMock(
        return_value={"status": "ok", "data": {"done": True}}
    )

    result = await context.invoke_platform_action(
        "telegram",
        "send_poke",
        user_id="123456",
    )

    assert result == {"status": "ok", "data": {"done": True}}
    context._platform_manager.invoke_action.assert_awaited_once_with(
        "telegram",
        "send_poke",
        user_id="123456",
    )


@pytest.mark.asyncio
async def test_context_invoke_event_platform_action_uses_event_platform_id():
    context = make_initialized_context()
    context.invoke_platform_action = AsyncMock(
        return_value={"status": "ok", "data": {"done": True}}
    )
    event = MagicMock()
    event.get_platform_id.return_value = "telegram"

    result = await context.invoke_event_platform_action(
        event,
        "send_poke",
        user_id="123456",
    )

    assert result == {"status": "ok", "data": {"done": True}}
    context.invoke_platform_action.assert_awaited_once_with(
        "telegram",
        "send_poke",
        user_id="123456",
    )


def test_plugin_messages_create_event_prefers_platform_id_lookup():
    context = make_initialized_context()
    context.create_platform_event = MagicMock()
    plugin_context = PluginContext.from_execution_context(context)
    payload = MagicMock()

    plugin_context.messages.create_event("telegram", payload, is_wake=False)

    context.create_platform_event.assert_called_once_with(
        "telegram",
        payload,
        is_wake=False,
    )


def test_context_create_platform_event_delegates_to_platform_manager():
    context = make_initialized_context()
    context._platform_manager.create_event = MagicMock()
    payload = MagicMock()

    context.create_platform_event("telegram", payload, is_wake=True)

    context._platform_manager.create_event.assert_called_once_with(
        "telegram",
        payload,
        is_wake=True,
    )


def test_context_create_platform_event_propagates_platform_error():
    context = make_initialized_context()
    context._platform_manager.create_event = MagicMock(
        side_effect=ValueError("Platform not found: telegram")
    )

    with pytest.raises(ValueError, match="Platform not found: telegram"):
        context.create_platform_event("telegram", MagicMock())


@pytest.mark.asyncio
async def test_plugin_platform_actions_use_context_boundary():
    context = make_initialized_context()
    context.invoke_platform_action = AsyncMock(
        return_value={"status": "ok", "data": {"done": True}}
    )

    plugin_context = PluginContext.from_execution_context(context)
    result = await plugin_context.platform_actions.invoke(
        "telegram",
        "send_poke",
        user_id="123456",
    )

    assert result == {"status": "ok", "data": {"done": True}}
    context.invoke_platform_action.assert_awaited_once_with(
        "telegram",
        "send_poke",
        user_id="123456",
    )


@pytest.mark.asyncio
async def test_plugin_event_platform_actions_use_context_boundary():
    context = make_initialized_context()
    context.invoke_event_platform_action = AsyncMock(
        return_value={"status": "ok", "data": {"done": True}}
    )
    event = MagicMock()

    plugin_context = PluginContext.from_execution_context(context)
    result = await plugin_context.platform_actions.invoke_for_event(
        event,
        "send_poke",
        user_id="123456",
    )

    assert result == {"status": "ok", "data": {"done": True}}
    context.invoke_event_platform_action.assert_awaited_once_with(
        event,
        "send_poke",
        user_id="123456",
    )


def test_plugin_context_exposes_capabilities_not_core_managers():
    context = make_initialized_context()
    plugin_context = PluginContext.from_execution_context(context)

    assert plugin_context.messages is not None
    assert plugin_context.models is not None
    assert plugin_context.tools is not None
    assert plugin_context.storage is not None
    assert plugin_context.config is not None
    assert plugin_context.cron is not None
    assert plugin_context.knowledge is not None
    assert plugin_context.platform_actions is not None
    assert plugin_context.onebot is not None
    assert plugin_context.dashboard_extensions is not None
    assert plugin_context.runtime_info is not None
    for forbidden in (
        "database",
        "provider_manager",
        "platform_manager",
        "catalogs",
        "get_db",
        "get_config",
        "send_message",
    ):
        assert not hasattr(plugin_context, forbidden)


@pytest.mark.asyncio
async def test_preference_capability_sender_get_and_put_delegate():
    preferences = SimpleNamespace(
        sender_get=AsyncMock(return_value={"blocked": True}),
        sender_put=AsyncMock(),
    )
    capability = PreferenceCapability(preferences)

    assert await capability.sender_get(
        "im:napcat:bot:99",
        "session_service_config",
        {},
    ) == {"blocked": True}
    await capability.sender_put(
        "im:napcat:bot:99",
        "session_service_config",
        {"llm_enabled": True},
    )

    preferences.sender_get.assert_awaited_once_with(
        "im:napcat:bot:99",
        "session_service_config",
        {},
    )
    preferences.sender_put.assert_awaited_once_with(
        "im:napcat:bot:99",
        "session_service_config",
        {"llm_enabled": True},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_class", [ExecuteShellTool, LocalPythonTool, ShellSessionTool]
)
@pytest.mark.parametrize("isolation_status", ["detected", "unavailable"])
@pytest.mark.parametrize(
    ("runtime", "allow_network", "tool_state", "existing_notice", "expected_count"),
    [
        ("local", False, "active", False, 1),
        ("local", False, "active", True, 1),
        ("local", True, "active", False, 0),
        ("local", False, "missing", False, 0),
        ("local", False, "inactive", False, 0),
        ("sandbox", False, "active", False, 0),
        ("none", False, "active", False, 0),
    ],
)
async def test_tool_loop_agent_adds_network_policy_to_system_prompt(
    monkeypatch,
    runtime,
    allow_network,
    tool_state,
    existing_notice,
    expected_count,
    tool_class,
    isolation_status,
):
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_process_sandbox_status",
        lambda: {"status": isolation_status},
    )

    async def finished_steps(_max_steps):
        for response in ():
            yield response

    async def passthrough_provider_request(request, **_kwargs):
        return request

    runner = MagicMock()
    runner.reset = AsyncMock()
    runner.step_until_done = finished_steps
    runner.get_final_llm_resp = MagicMock(return_value=object())
    monkeypatch.setattr(
        "astrbot.core.execution_context.ToolLoopAgentRunner", lambda *_a, **_k: runner
    )
    monkeypatch.setattr(
        "astrbot.core.agent_media.prepare_event_attachments",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "astrbot.core.agent.request_preparation.prepare_provider_request",
        passthrough_provider_request,
    )

    context = SimpleNamespace(
        provider_manager=SimpleNamespace(
            get_provider_by_id=AsyncMock(return_value=MagicMock(spec=Provider))
        ),
        get_config=MagicMock(
            return_value={"provider_settings": {"computer_use_runtime": "local"}}
        ),
        tool_image_cache=MagicMock(),
    )
    agent_config = SimpleNamespace(
        get_config=MagicMock(
            return_value={
                "provider_settings": {
                    "computer_use_runtime": runtime,
                    "computer_use_local_permissions": {
                        "member": {
                            "allow_execution": True,
                            "filesystem_scope": "workspace",
                            "network": {
                                "mode": "unrestricted" if allow_network else "off",
                                "allowed_domains": [],
                                "denied_domains": [],
                                "allow_private_network": allow_network,
                                "allow_loopback": allow_network,
                            },
                            "filesystem": {"deny_read": [], "deny_write": []},
                            "unix_sockets": {
                                "mode": "allow_all" if allow_network else "deny",
                                "allowed_paths": [],
                            },
                        }
                    },
                }
            }
        )
    )
    event = SimpleNamespace(role="admin", unified_msg_origin="caller-test")
    agent_event = SimpleNamespace(
        role="member",
        unified_msg_origin="agent-test",
        _computer_permission_role="member",
    )
    tools = ToolSet()
    if tool_state != "missing":
        tools.add_tool(tool_class(active=tool_state == "active"))
    system_prompt = "Agent instructions."
    if existing_notice:
        system_prompt += f"\n{LOCAL_NETWORK_POLICY_NOTICE}"

    await CoreExecutionContext.tool_loop_agent(
        context,
        event=event,
        chat_provider_id="test",
        tools=tools,
        system_prompt=system_prompt,
        agent_context=SimpleNamespace(context=agent_config, event=agent_event),
    )

    request = runner.reset.await_args.kwargs["request"]
    assert request.system_prompt.startswith("Agent instructions.")
    if isolation_status != "detected" and not existing_notice:
        expected_count = 0
    assert request.system_prompt.count(LOCAL_NETWORK_POLICY_NOTICE) == expected_count
    if tool_state == "active":
        agent_config.get_config.assert_called_with(umo="agent-test")
    else:
        agent_config.get_config.assert_not_called()


@pytest.mark.asyncio
async def test_tool_loop_agent_forwards_extra_user_content_parts(monkeypatch):
    async def finished_steps(_max_steps):
        for response in ():
            yield response

    async def passthrough_provider_request(request, **_kwargs):
        return request

    runner = MagicMock()
    runner.reset = AsyncMock()
    runner.step_until_done = finished_steps
    runner.get_final_llm_resp = MagicMock(return_value=object())
    monkeypatch.setattr(
        "astrbot.core.execution_context.ToolLoopAgentRunner", lambda *_a, **_k: runner
    )
    monkeypatch.setattr(
        "astrbot.core.agent_media.prepare_event_attachments",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "astrbot.core.agent.request_preparation.prepare_provider_request",
        passthrough_provider_request,
    )

    context = SimpleNamespace(
        provider_manager=SimpleNamespace(
            get_provider_by_id=AsyncMock(return_value=MagicMock(spec=Provider))
        ),
        get_config=MagicMock(return_value={"provider_settings": {}}),
        tool_image_cache=MagicMock(),
    )
    event = SimpleNamespace(role="admin", unified_msg_origin="caller-test")
    parts = [TextPart(text="ephemeral")]

    await CoreExecutionContext.tool_loop_agent(
        context,
        event=event,
        chat_provider_id="test",
        extra_user_content_parts=parts,
        agent_context=SimpleNamespace(context=context, event=event),
    )

    request = runner.reset.await_args.kwargs["request"]
    assert request.extra_user_content_parts == parts


def test_model_capability_exposes_rerank_providers():
    context = make_initialized_context()
    rerank = SimpleNamespace(name="rerank")
    context.provider_manager.rerank_provider_insts = [rerank]
    plugin_context = PluginContext.from_execution_context(context)

    assert context.get_all_rerank_providers() == [rerank]
    assert plugin_context.models.rerank() == (rerank,)


@pytest.mark.asyncio
async def test_runtime_info_reload_plugin_delegates_to_lifecycle_control():
    from astrbot.core.star.plugin_context import RuntimeInfoCapability

    control = MagicMock()
    control.reload = AsyncMock(return_value=(True, None))
    capability = RuntimeInfoCapability(MagicMock(), MagicMock(), demo_mode=False)
    capability._bind_plugin_control(control)

    assert await capability.reload_plugin("") == (False, "A plugin name is required.")
    control.reload.assert_not_awaited()
    assert await capability.reload_plugin("demo") == (True, None)
    control.reload.assert_awaited_once_with("demo", load_if_missing=True)
