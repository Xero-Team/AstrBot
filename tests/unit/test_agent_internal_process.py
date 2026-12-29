from __future__ import annotations

import pytest

from astrbot.core.agent.message import TextPart
from astrbot.core.astr_agent_runtime.main_agent import MainAgentBuildConfig
from astrbot.core.message.components import File, Json, Reply
from astrbot.core.utils.session_lock import SessionLockManager
from tests.unit.agent_sub_stage_support import *  # noqa: F403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "loop", "conversation_provider", "work_provider", "expected"),
    [
        (True, None, "conversation-model", "work-model", "conversation-model"),
        (
            True,
            "conversation",
            "conversation-model",
            "work-model",
            "conversation-model",
        ),
        (True, "work", "conversation-model", "work-model", "work-model"),
        (True, "invalid", "conversation-model", "work-model", "conversation-model"),
        (True, "work", "conversation-model", "", ""),
        (True, None, None, "work-model", ""),
        (False, "work", "conversation-model", "work-model", ""),
    ],
)
async def test_btw_loop_provider_selection_is_request_scoped(
    monkeypatch, enabled, loop, conversation_provider, work_provider, expected
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.ctx = _pipeline_context(_internal_plugin_context())
    stage.ctx.astrbot_config = {
        "btw": {
            "enabled": enabled,
            "conversation_loop": {"provider_id": conversation_provider},
            "work_loop": {"provider_id": work_provider},
        }
    }
    stage.main_agent_cfg = MainAgentBuildConfig(tool_call_timeout=60)
    result = SimpleNamespace(provider=SimpleNamespace(provider_config={}))
    build = AsyncMock(return_value=result)
    monkeypatch.setattr(internal, "build_main_agent", build)
    event = FakeEvent(extras={"btw_loop": loop, "selected_provider": "session-model"})

    assert await stage._build_checked_agent_runner(event, False) is result

    config = build.await_args.kwargs["config"]
    assert config.provider_id_override == expected
    assert config.streaming_response is False
    assert stage.main_agent_cfg.provider_id_override == ""
    assert event.get_extra("selected_provider") == "session-model"


@pytest.mark.asyncio
async def test_internal_process_skips_empty_messages_without_provider_request(
    monkeypatch,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="   ", message_components=[])

    try_capture = MagicMock()
    stage.ctx.execution_context.follow_up_coordinator.try_capture = try_capture

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    try_capture.assert_not_called()
    event.send_typing.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message_components",
    [
        [Reply(id="reply-1")],
        [Image(file="https://example.com/image.png")],
        [Json(data={"meta": {"news": {"title": "News"}}})],
    ],
)
async def test_internal_process_accepts_non_text_messages_with_reply_or_media(
    monkeypatch,
    message_components,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(
        message_str="   ",
        message_components=message_components,
    )
    runner = FakeInternalRunner()
    req = ProviderRequest(conversation=SimpleNamespace(cid="conv-non-text"))
    build_result = SimpleNamespace(
        agent_runner=runner,
        provider_request=req,
        provider=runner.provider,
        reset_coro=None,
    )
    save_to_history = AsyncMock()

    async def fake_run_agent(*args, **kwargs):
        yield

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal,
        "replace",
        lambda _cfg, **kwargs: _fake_build_cfg(**kwargs),
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    build_main_agent = AsyncMock(return_value=build_result)
    monkeypatch.setattr(internal, "build_main_agent", build_main_agent)
    monkeypatch.setattr(internal, "run_agent", fake_run_agent)
    monkeypatch.setattr(stage, "_save_to_history", save_to_history)

    yielded = [item async for item in stage.process(event)]
    await asyncio.sleep(0)

    assert yielded == [None]
    build_main_agent.assert_awaited_once()
    event.send_typing.assert_awaited_once()
    save_to_history.assert_awaited_once()


@pytest.mark.asyncio
async def test_internal_process_selects_follow_up_mode_from_event_profile(monkeypatch):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.ctx = _pipeline_context(_internal_plugin_context())
    queue_umo = "webchat:FriendMessage:queue-session"
    steer_umo = "webchat:FriendMessage:steer-session"
    configs = {
        queue_umo: {
            "agent_runner": {
                "runner_type": "local",
                "config": {"misc": {"follow_up_mode": "queue"}},
            }
        },
        steer_umo: {
            "agent_runner": {
                "runner_type": "local",
                "config": {"misc": {"follow_up_mode": "steer"}},
            }
        },
    }
    stage.ctx.execution_context.get_config = lambda umo=None: configs[umo]
    try_capture = MagicMock(return_value=None)
    stage.ctx.execution_context.follow_up_coordinator.try_capture = try_capture
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=True))

    queue_event = FakeInternalProcessEvent(message_str="queued")
    queue_event.unified_msg_origin = queue_umo
    yielded = [item async for item in stage.process(queue_event)]

    assert yielded == []
    try_capture.assert_not_called()
    queue_event.send_typing.assert_awaited_once()
    queue_event.stop_typing.assert_awaited_once()

    steer_event = FakeInternalProcessEvent(message_str="steered")
    steer_event.unified_msg_origin = steer_umo
    yielded = [item async for item in stage.process(steer_event)]

    assert yielded == []
    try_capture.assert_called_once_with(steer_event)


@pytest.mark.asyncio
async def test_internal_process_skips_overflowing_queue_mode_turn(monkeypatch):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.ctx = _pipeline_context(_internal_plugin_context())
    config = {
        "agent_runner": {
            "runner_type": "local",
            "config": {"misc": {"follow_up_mode": "queue"}},
        }
    }
    stage.ctx.execution_context.get_config = lambda umo=None: config
    acquired: list[tuple[str, int | None]] = []

    class _FullLock:
        async def __aenter__(self):
            raise asyncio.QueueFull

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _LockManager:
        def acquire_lock(self, key, *, max_pending=None, should_abort=None):
            acquired.append((key, max_pending))
            return _FullLock()

    stage.ctx.execution_context.session_lock_manager = _LockManager()
    build_main_agent = AsyncMock()
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(internal, "build_main_agent", build_main_agent)
    event = FakeInternalProcessEvent(message_str="overflow")

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    assert acquired == [(event.unified_msg_origin, 32)]
    build_main_agent.assert_not_awaited()
    event.send_typing.assert_awaited_once()
    event.stop_typing.assert_awaited_once()
    event.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_signal", ["event", "agent_stop_requested"])
async def test_internal_process_skips_queued_turn_stopped_while_waiting_for_lock(
    monkeypatch,
    stop_signal,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = MainAgentBuildConfig(tool_call_timeout=60)
    stage.ctx = _pipeline_context(_internal_plugin_context())
    config = {
        "agent_runner": {
            "runner_type": "local",
            "config": {"misc": {"follow_up_mode": "queue"}},
        }
    }
    stage.ctx.execution_context.get_config = lambda umo=None: config
    manager = SessionLockManager()
    stage.ctx.execution_context.session_lock_manager = manager
    event = FakeInternalProcessEvent(message_str="queued while active")
    typing_started = asyncio.Event()

    async def mark_typing_started():
        typing_started.set()

    event.send_typing.side_effect = mark_typing_started
    build_main_agent = AsyncMock()
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(internal, "build_main_agent", build_main_agent)

    async def collect():
        return [item async for item in stage.process(event)]

    async with manager.acquire_lock(event.unified_msg_origin):
        task = asyncio.create_task(collect())
        await asyncio.wait_for(typing_started.wait(), timeout=1)
        state = manager._get_loop_manager()
        for _ in range(100):
            if state._lock_count.get(event.unified_msg_origin, 0) == 2:
                break
            await asyncio.sleep(0)
        assert state._lock_count[event.unified_msg_origin] == 2
        if stop_signal == "event":
            event.stop_event()
        else:
            event.set_extra("agent_stop_requested", True)

    yielded = await asyncio.wait_for(task, timeout=1)

    assert yielded == []
    build_main_agent.assert_not_awaited()
    event.send_typing.assert_awaited_once()
    event.stop_typing.assert_awaited_once()
    event.send.assert_not_awaited()
    assert event.result_history == []
    assert event.unified_msg_origin not in state._locks
    assert event.unified_msg_origin not in state._lock_count
    assert event.unified_msg_origin not in state._waiters


@pytest.mark.asyncio
async def test_internal_process_stops_when_follow_up_ticket_was_consumed(monkeypatch):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="follow up")
    capture = SimpleNamespace(ticket=SimpleNamespace(seq=3))

    finalize = AsyncMock()
    stage.ctx.execution_context.follow_up_coordinator.try_capture = MagicMock(
        return_value=capture
    )
    stage.ctx.execution_context.follow_up_coordinator.prepare_capture = AsyncMock(
        return_value=(True, False)
    )
    stage.ctx.execution_context.follow_up_coordinator.finalize_capture = finalize

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    event.send_typing.assert_not_awaited()
    finalize.assert_awaited_once_with(
        capture,
        activated=False,
        consumed_marked=True,
    )


@pytest.mark.asyncio
async def test_internal_process_sends_error_message_and_finalizes_follow_up_on_exception(
    monkeypatch,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = SimpleNamespace()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    capture = SimpleNamespace(ticket=SimpleNamespace(seq=4))

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    stage.ctx.execution_context.follow_up_coordinator.try_capture = MagicMock(
        return_value=capture
    )
    stage.ctx.execution_context.follow_up_coordinator.prepare_capture = AsyncMock(
        return_value=(False, True)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(
        internal,
        "build_main_agent",
        AsyncMock(side_effect=RuntimeError("builder failed")),
    )
    monkeypatch.setattr(
        internal,
        "get_agent_error_message",
        lambda _event: "custom internal failure",
    )
    finalize = AsyncMock()
    stage.ctx.execution_context.follow_up_coordinator.finalize_capture = finalize

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    event.send_typing.assert_awaited_once()
    event.stop_typing.assert_awaited_once()
    event.send.assert_awaited_once()
    assert event.send.await_args.args[0].get_plain_text() == "custom internal failure"
    finalize.assert_awaited_once_with(
        capture,
        activated=True,
        consumed_marked=False,
    )


@pytest.mark.asyncio
async def test_internal_process_finalizes_follow_up_when_waiting_hook_blocks(
    monkeypatch,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    capture = SimpleNamespace(ticket=SimpleNamespace(seq=9))
    finalize = AsyncMock()

    stage.ctx.execution_context.follow_up_coordinator.try_capture = MagicMock(
        return_value=capture
    )
    stage.ctx.execution_context.follow_up_coordinator.prepare_capture = AsyncMock(
        return_value=(False, True)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=True))
    stage.ctx.execution_context.follow_up_coordinator.finalize_capture = finalize

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    event.send_typing.assert_awaited_once()
    event.stop_typing.assert_awaited_once()
    finalize.assert_awaited_once_with(
        capture,
        activated=True,
        consumed_marked=False,
    )


@pytest.mark.asyncio
async def test_internal_process_sends_llm_error_message_when_build_returns_none(
    monkeypatch,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(
        message_str="hello",
        extras={internal.LLM_ERROR_MESSAGE_EXTRA_KEY: "provider unavailable"},
    )

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(internal, "build_main_agent", AsyncMock(return_value=None))

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    event.send.assert_awaited_once()
    assert event.send.await_args.args[0].get_plain_text() == "provider unavailable"
    event.stop_typing.assert_awaited_once()


@pytest.mark.asyncio
async def test_internal_process_build_none_finalizes_follow_up_capture(monkeypatch):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(
        message_str="hello",
        extras={internal.LLM_ERROR_MESSAGE_EXTRA_KEY: "provider unavailable"},
    )
    capture = SimpleNamespace(ticket=SimpleNamespace(seq=11))
    finalize = AsyncMock()

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    stage.ctx.execution_context.follow_up_coordinator.try_capture = MagicMock(
        return_value=capture
    )
    stage.ctx.execution_context.follow_up_coordinator.prepare_capture = AsyncMock(
        return_value=(False, True)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(internal, "build_main_agent", AsyncMock(return_value=None))
    stage.ctx.execution_context.follow_up_coordinator.finalize_capture = finalize

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    event.send.assert_awaited_once()
    assert event.send.await_args.args[0].get_plain_text() == "provider unavailable"
    finalize.assert_awaited_once_with(
        capture,
        activated=True,
        consumed_marked=False,
    )


@pytest.mark.asyncio
async def test_internal_process_skips_send_when_build_returns_none_without_llm_error(
    monkeypatch,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(internal, "build_main_agent", AsyncMock(return_value=None))

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    event.send.assert_not_awaited()
    event.stop_typing.assert_awaited_once()


@pytest.mark.asyncio
async def test_internal_process_closes_reset_coro_when_llm_request_hook_blocks(
    monkeypatch,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    reset_coro = MagicMock()
    build_result = SimpleNamespace(
        agent_runner=FakeInternalRunner(),
        provider_request=ProviderRequest(),
        provider=SimpleNamespace(provider_config={"api_base": ""}),
        reset_coro=reset_coro,
    )

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    monkeypatch.setattr(
        internal, "call_event_hook", AsyncMock(side_effect=[False, True])
    )
    monkeypatch.setattr(
        internal, "build_main_agent", AsyncMock(return_value=build_result)
    )

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    reset_coro.close.assert_called_once_with()
    event.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_internal_process_llm_request_hook_block_finalizes_follow_up_capture(
    monkeypatch,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    capture = SimpleNamespace(ticket=SimpleNamespace(seq=12))
    reset_coro = MagicMock()
    finalize = AsyncMock()
    build_result = SimpleNamespace(
        agent_runner=FakeInternalRunner(),
        provider_request=ProviderRequest(),
        provider=SimpleNamespace(provider_config={"api_base": ""}),
        reset_coro=reset_coro,
    )

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    stage.ctx.execution_context.follow_up_coordinator.try_capture = MagicMock(
        return_value=capture
    )
    stage.ctx.execution_context.follow_up_coordinator.prepare_capture = AsyncMock(
        return_value=(False, True)
    )
    monkeypatch.setattr(
        internal, "call_event_hook", AsyncMock(side_effect=[False, True])
    )
    monkeypatch.setattr(
        internal, "build_main_agent", AsyncMock(return_value=build_result)
    )
    stage.ctx.execution_context.follow_up_coordinator.finalize_capture = finalize

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    reset_coro.close.assert_called_once_with()
    event.send.assert_not_awaited()
    finalize.assert_awaited_once_with(
        capture,
        activated=True,
        consumed_marked=False,
    )


@pytest.mark.asyncio
async def test_internal_process_stops_when_waiting_hook_blocks(monkeypatch):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")

    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=True))
    build_main_agent = AsyncMock()
    monkeypatch.setattr(internal, "build_main_agent", build_main_agent)

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    event.send_typing.assert_awaited_once()
    event.stop_typing.assert_awaited_once()
    build_main_agent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("detached", [False, True])
async def test_internal_process_continues_when_send_typing_fails(monkeypatch, detached):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(
        message_str="hello",
        extras={internal.LLM_ERROR_MESSAGE_EXTRA_KEY: "provider unavailable"},
    )
    event.send_typing.side_effect = RuntimeError("typing failed")
    event.set_extra("btw_detached_work", detached)
    logger_warning = MagicMock()

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(internal, "build_main_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(internal.logger, "warning", logger_warning)

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    event.send.assert_awaited_once()
    assert event.send.await_args.args[0].get_plain_text() == "provider unavailable"
    event.stop_typing.assert_awaited_once()
    logger_warning.assert_called()
    assert bool(event.get_extra("btw_work_failed")) is detached


@pytest.mark.asyncio
async def test_internal_process_swallows_stop_typing_failures(monkeypatch):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    event.stop_typing.side_effect = RuntimeError("stop typing failed")
    logger_warning = MagicMock()

    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=True))
    monkeypatch.setattr(internal.logger, "warning", logger_warning)

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    event.send_typing.assert_awaited_once()
    event.stop_typing.assert_awaited_once()
    logger_warning.assert_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("detached", [False, True])
async def test_internal_process_sends_error_for_blocked_provider_api_base(
    monkeypatch, detached
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    runner = FakeInternalRunner()
    blocked_api_base = f"https://{next(iter(internal.BLOCKED_PROVIDER_HOSTS))}/v1"
    build_result = SimpleNamespace(
        agent_runner=runner,
        provider_request=ProviderRequest(
            conversation=SimpleNamespace(cid="conv-blocked")
        ),
        provider=SimpleNamespace(
            provider_config={"api_base": blocked_api_base},
            get_model=lambda: "fake-model",
        ),
        reset_coro=None,
    )

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(
        internal, "build_main_agent", AsyncMock(return_value=build_result)
    )
    event.set_extra("btw_detached_work", detached)
    register_runner = MagicMock()
    stage.ctx.execution_context.follow_up_coordinator.register_active_runner = (
        register_runner
    )

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    register_runner.assert_not_called()
    assert bool(event.get_extra("btw_work_failed")) is detached
    event.send.assert_awaited_once()
    assert event.send.await_args.args[0].get_plain_text() == (
        "LLM 请求失败：Provider API base "
        f"`{blocked_api_base}` 因安全原因被拦截，请更换可用的 AI 提供商。"
    )
    event.stop_typing.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("final_resp", "expected_text"),
    [
        (
            LLMResponse(role="assistant", completion_text="final text"),
            "final text",
        ),
        (
            LLMResponse(
                role="assistant",
                result_chain=MessageChain().message("chain text"),
            ),
            "chain text",
        ),
        (
            LLMResponse(role="assistant"),
            "",
        ),
    ],
)
async def test_internal_process_streaming_sets_finish_result_from_final_response(
    monkeypatch,
    final_resp,
    expected_text,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = True
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    runner = FakeInternalRunner(final_resp=final_resp, done=True)
    req = ProviderRequest(conversation=SimpleNamespace(cid="conv-stream"))
    build_result = SimpleNamespace(
        agent_runner=runner,
        provider_request=req,
        provider=runner.provider,
        reset_coro=None,
    )
    save_to_history = AsyncMock()
    scheduled_tasks: list[asyncio.Task] = []

    async def fake_run_agent(*args, **kwargs):
        if False:
            yield

    def fake_create_task(coro, *, name=None):
        task = asyncio.get_running_loop().create_task(coro, name=name)
        scheduled_tasks.append(task)
        return task

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(
        internal, "build_main_agent", AsyncMock(return_value=build_result)
    )
    monkeypatch.setattr(internal, "run_agent", fake_run_agent)
    monkeypatch.setattr(stage, "_save_to_history", save_to_history)
    monkeypatch.setattr(task_utils.asyncio, "create_task", fake_create_task)

    yielded = [item async for item in stage.process(event)]
    await asyncio.gather(*scheduled_tasks)

    assert yielded == [None]
    assert (
        event.result_history[-2].result_content_type
        == ResultContentType.STREAMING_RESULT
    )
    assert (
        event.result_history[-1].result_content_type
        == ResultContentType.STREAMING_FINISH
    )
    assert event.result_history[-1].get_plain_text() == expected_text
    save_to_history.assert_awaited_once()


@pytest.mark.asyncio
async def test_internal_process_turns_streaming_into_general_when_platform_lacks_support(
    monkeypatch,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = True
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    event.platform_meta.support_streaming_message = False
    runner = FakeInternalRunner()
    req = ProviderRequest(conversation=SimpleNamespace(cid="conv-general-stream"))
    build_result = SimpleNamespace(
        agent_runner=runner,
        provider_request=req,
        provider=runner.provider,
        reset_coro=None,
    )
    save_to_history = AsyncMock()
    run_agent_calls: list[dict] = []

    async def fake_run_agent(*args, **kwargs):
        run_agent_calls.append({"args": args, "kwargs": kwargs})
        yield

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal,
        "replace",
        lambda _cfg, **kwargs: _fake_build_cfg(**kwargs),
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(
        internal, "build_main_agent", AsyncMock(return_value=build_result)
    )
    monkeypatch.setattr(internal, "run_agent", fake_run_agent)
    monkeypatch.setattr(stage, "_save_to_history", save_to_history)

    yielded = [item async for item in stage.process(event)]
    await asyncio.sleep(0)

    assert yielded == [None]
    assert len(run_agent_calls) == 1
    assert run_agent_calls[0]["args"][4] is True
    assert event.result_history == []
    save_to_history.assert_awaited_once()


@pytest.mark.asyncio
async def test_internal_process_awaits_reset_before_running_agent(monkeypatch):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    runner = FakeInternalRunner()
    req = ProviderRequest(conversation=SimpleNamespace(cid="conv-reset"))
    reset_flag = _AwaitableFlag()
    build_result = SimpleNamespace(
        agent_runner=runner,
        provider_request=req,
        provider=runner.provider,
        reset_coro=reset_flag,
    )
    save_to_history = AsyncMock()
    scheduled_tasks: list[asyncio.Task] = []

    async def fake_run_agent(*args, **kwargs):
        assert reset_flag.awaited is True
        yield

    def fake_create_task(coro, *, name=None):
        task = asyncio.get_running_loop().create_task(coro, name=name)
        scheduled_tasks.append(task)
        return task

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(
        internal, "build_main_agent", AsyncMock(return_value=build_result)
    )
    monkeypatch.setattr(internal, "run_agent", fake_run_agent)
    monkeypatch.setattr(stage, "_save_to_history", save_to_history)
    monkeypatch.setattr(task_utils.asyncio, "create_task", fake_create_task)

    yielded = [item async for item in stage.process(event)]
    await asyncio.gather(*scheduled_tasks)

    assert yielded == [None]
    assert reset_flag.awaited is True
    save_to_history.assert_awaited_once()


@pytest.mark.asyncio
async def test_internal_process_skips_history_save_when_event_stopped_without_abort(
    monkeypatch,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    runner = FakeInternalRunner(aborted=False)
    build_result = SimpleNamespace(
        agent_runner=runner,
        provider_request=ProviderRequest(conversation=SimpleNamespace(cid="conv-1")),
        provider=runner.provider,
        reset_coro=None,
    )
    save_to_history = AsyncMock()
    register_runner = MagicMock()
    unregister_runner = MagicMock()

    async def fake_run_agent(*args, **kwargs):
        event.stop_event()
        yield

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(
        internal, "build_main_agent", AsyncMock(return_value=build_result)
    )
    monkeypatch.setattr(internal, "run_agent", fake_run_agent)
    monkeypatch.setattr(stage, "_save_to_history", save_to_history)
    stage.ctx.execution_context.follow_up_coordinator.register_active_runner = (
        register_runner
    )
    stage.ctx.execution_context.follow_up_coordinator.unregister_active_runner = (
        unregister_runner
    )

    yielded = [item async for item in stage.process(event)]
    await asyncio.sleep(0)

    assert yielded == [None]
    save_to_history.assert_not_awaited()
    register_runner.assert_called_once_with(event.unified_msg_origin, runner)
    unregister_runner.assert_called_once_with(event.unified_msg_origin, runner)


@pytest.mark.asyncio
async def test_internal_process_saves_history_when_event_stopped_but_runner_aborted(
    monkeypatch,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    runner = FakeInternalRunner(aborted=True)
    req = ProviderRequest(conversation=SimpleNamespace(cid="conv-2"))
    build_result = SimpleNamespace(
        agent_runner=runner,
        provider_request=req,
        provider=runner.provider,
        reset_coro=None,
    )
    save_to_history = AsyncMock()

    async def fake_run_agent(*args, **kwargs):
        event.stop_event()
        yield

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(
        internal, "build_main_agent", AsyncMock(return_value=build_result)
    )
    monkeypatch.setattr(internal, "run_agent", fake_run_agent)
    monkeypatch.setattr(stage, "_save_to_history", save_to_history)

    yielded = [item async for item in stage.process(event)]
    await asyncio.sleep(0)

    assert yielded == [None]
    save_to_history.assert_awaited_once()
    assert save_to_history.await_args.args[0] is event
    assert save_to_history.await_args.args[1] is req
    assert save_to_history.await_args.kwargs["user_aborted"] is True


@pytest.mark.asyncio
async def test_internal_process_unregisters_runner_and_sends_error_when_history_save_fails(
    monkeypatch,
):
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.streaming_response = False
    stage.show_tool_use = True
    stage.show_tool_call_result = False
    stage.show_reasoning = False
    stage.buffer_intermediate_messages = False
    stage.max_step = 5
    stage.unsupported_streaming_strategy = "turn_off"
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    stage.main_agent_cfg = object()
    stage.ctx = _pipeline_context(_internal_plugin_context())
    event = FakeInternalProcessEvent(message_str="hello")
    runner = FakeInternalRunner()
    req = ProviderRequest(conversation=SimpleNamespace(cid="conv-history-fail"))
    build_result = SimpleNamespace(
        agent_runner=runner,
        provider_request=req,
        provider=runner.provider,
        reset_coro=None,
    )
    save_to_history = AsyncMock(side_effect=RuntimeError("history failed"))
    register_runner = MagicMock()
    unregister_runner = MagicMock()

    async def fake_run_agent(*args, **kwargs):
        yield

    monkeypatch.setattr(
        stage.ctx.execution_context.session_lock_manager,
        "acquire_lock",
        lambda _umo, **_kwargs: _AsyncLockContext(),
    )
    monkeypatch.setattr(
        internal, "replace", lambda _cfg, **kwargs: _fake_build_cfg(**kwargs)
    )
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(
        internal, "build_main_agent", AsyncMock(return_value=build_result)
    )
    monkeypatch.setattr(internal, "run_agent", fake_run_agent)
    monkeypatch.setattr(stage, "_save_to_history", save_to_history)
    stage.ctx.execution_context.follow_up_coordinator.register_active_runner = (
        register_runner
    )
    stage.ctx.execution_context.follow_up_coordinator.unregister_active_runner = (
        unregister_runner
    )
    monkeypatch.setattr(
        internal,
        "get_agent_error_message",
        lambda _event: "Error occurred during AI execution.",
    )

    yielded = [item async for item in stage.process(event)]
    await asyncio.sleep(0)

    assert yielded == [None]
    register_runner.assert_called_once_with(event.unified_msg_origin, runner)
    unregister_runner.assert_called_once_with(event.unified_msg_origin, runner)
    save_to_history.assert_awaited_once()
    event.send.assert_awaited_once()
    assert (
        event.send.await_args.args[0].get_plain_text()
        == "Error occurred during AI execution."
    )
    event.stop_typing.assert_awaited_once()


@pytest.mark.asyncio
async def test_refresh_prepared_request_converts_plugin_replaced_images(
    tmp_path, monkeypatch
):
    from PIL import Image as PILImage

    from astrbot.core.utils import media_utils

    monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(tmp_path))
    source = tmp_path / "plugin.png"
    PILImage.new("RGB", (4, 4), (1, 2, 3)).save(source)
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.main_agent_cfg = MainAgentBuildConfig(
        tool_call_timeout=60,
        provider_settings={"image_compress_enabled": True},
    )
    req = ProviderRequest(prompt="hi", image_urls=[str(source)])
    provider = SimpleNamespace(provider_config={"modalities": ["image"]})

    await stage._refresh_prepared_request(req, provider)

    assert req.image_urls
    assert all(url.startswith("data:image/jpeg") for url in req.image_urls)
    assert source.exists()


@pytest.mark.asyncio
async def test_refresh_prepared_request_keeps_hook_extra_parts(tmp_path, monkeypatch):
    from PIL import Image as PILImage

    from astrbot.core.utils import media_utils

    monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(tmp_path))
    source = tmp_path / "plugin.png"
    PILImage.new("RGB", (4, 4), (1, 2, 3)).save(source)
    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    stage.main_agent_cfg = MainAgentBuildConfig(
        tool_call_timeout=60,
        provider_settings={"image_compress_enabled": True},
    )
    req = ProviderRequest(
        prompt="hi",
        image_urls=[str(source)],
        extra_user_content_parts=[TextPart(text="plugin note")],
    )
    provider = SimpleNamespace(provider_config={"modalities": ["image"]})

    await stage._refresh_prepared_request(req, provider)

    texts = [part.text for part in req.extra_user_content_parts]
    assert texts.count("plugin note") == 1
    assert all(url.startswith("data:image/jpeg") for url in req.image_urls)
    assert not any("image omitted" in text for text in texts)


@pytest.mark.asyncio
async def test_prepare_file_attachments_fetches_direct_and_quoted_files(monkeypatch):
    get_file = AsyncMock(return_value="/tmp/astrbot-file")
    monkeypatch.setattr(File, "get_file", get_file)
    direct_file = File(name="direct.txt")
    quoted_file = File(name="quoted.txt")
    quoted = Reply(id="1", chain=[quoted_file])
    event = SimpleNamespace(
        message_obj=SimpleNamespace(message=[direct_file, quoted]),
    )

    await internal._prepare_file_attachments(event)

    assert get_file.await_count == 2


@pytest.mark.asyncio
async def test_send_llm_error_message_uses_chatui_error_card_for_webchat():
    from astrbot.core.llm_error_messages import LLM_ERROR_CODE_EXTRA_KEY

    stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
    event = FakeInternalProcessEvent(platform_name="webchat")
    event.set_extra(LLM_ERROR_CODE_EXTRA_KEY, "noProvider")
    event.set_extra(
        internal.LLM_ERROR_MESSAGE_EXTRA_KEY, "LLM 请求失败：未找到可用模型。"
    )

    await stage._send_llm_error_message(event)

    event.send.assert_awaited_once()
    sent = event.send.await_args.args[0]
    assert sent.type == "chatui_error"
    assert [comp.data for comp in sent.chain] == [
        {"code": "noProvider", "message": "LLM 请求失败：未找到可用模型。"}
    ]
