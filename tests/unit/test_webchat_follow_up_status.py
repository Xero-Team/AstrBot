from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.message.message_event_result import (
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.respond.stage import RespondStage
from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.webchat.webchat_event import WebChatMessageEvent
from astrbot.core.webchat.queue_manager import WebChatQueueManager


def _event(
    message_id: str,
    queue_manager: WebChatQueueManager,
) -> WebChatMessageEvent:
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.self_id = "webchat"
    message.session_id = "session-1"
    message.message_id = message_id
    message.sender = MessageMember("alice", "Alice")
    message.message = []
    message.message_str = "hello"
    return WebChatMessageEvent(
        "hello",
        message,
        PlatformMetadata(name="webchat", description="webchat", id="webchat"),
        "webchat!alice!session-1",
        queue_manager,
        Path("unused-attachments"),
    )


@pytest.mark.asyncio
async def test_webchat_emits_run_started_before_response():
    queue_manager = WebChatQueueManager()
    event = _event("request-1", queue_manager)
    queue = queue_manager.get_or_create_back_queue("request-1")

    try:
        await event.send_typing()
        await event.send(None)

        assert await queue.get() == {
            "type": "run_started",
            "data": {"run_id": "request-1"},
            "streaming": False,
            "message_id": "request-1",
        }
        assert (await queue.get())["type"] == "end"
    finally:
        queue_manager.remove_back_queue("request-1")


@pytest.mark.asyncio
async def test_webchat_emits_follow_up_capture_status():
    queue_manager = WebChatQueueManager()
    event = _event("follow-up-request", queue_manager)
    queue = queue_manager.get_or_create_back_queue("follow-up-request")

    try:
        event.set_extra("_follow_up_captured", {"target_run_id": "original-run"})
        await event.send(None)

        assert await queue.get() == {
            "type": "follow_up_captured",
            "data": {"target_run_id": "original-run"},
            "streaming": False,
            "message_id": "follow-up-request",
        }
        assert (await queue.get())["type"] == "end"
    finally:
        queue_manager.remove_back_queue("follow-up-request")


@pytest.mark.asyncio
async def test_nonstream_reasoning_is_delivered_once_before_the_reply():
    queue_manager = WebChatQueueManager()
    event = _event("reasoning-request", queue_manager)
    config = deepcopy(DEFAULT_CONFIG)
    config["platform_settings"]["segmented_reply"].update(enable=True, interval="0,0")
    event.set_extra("enable_reasoning", True)
    event.set_extra("_llm_reasoning_content", "Thinking")
    event.set_result(
        MessageEventResult()
        .message("First。Second。")
        .set_result_content_type(ResultContentType.LLM_RESULT)
    )
    context = SimpleNamespace(
        astrbot_config=config,
        preferences=SimpleNamespace(),
        file_token_service=SimpleNamespace(
            register_file=AsyncMock(),
            register_owned_file=AsyncMock(),
        ),
        html_renderer=SimpleNamespace(render_t2i=AsyncMock()),
        handlers=SimpleNamespace(
            get_handlers_by_event_type=lambda *_args, **_kwargs: []
        ),
        plugins=SimpleNamespace(get_by_module=lambda _module: None),
        execution_context=SimpleNamespace(
            persist_accepted_group_response=AsyncMock(),
        ),
    )
    decorate = ResultDecorateStage()
    respond = RespondStage()
    await decorate.initialize(context)
    await respond.initialize(context)
    queue = queue_manager.get_or_create_back_queue("reasoning-request")
    try:
        async for _ in decorate.process(event):
            pass
        await respond.process(event)
        frames = []
        while not queue.empty():
            frame = queue.get_nowait()
            frames.append((frame["chain_type"], frame["data"]))
        assert frames == [
            ("reasoning", "Thinking"),
            (None, "First。"),
            (None, "Second。"),
        ]
    finally:
        queue_manager.remove_back_queue("reasoning-request")
