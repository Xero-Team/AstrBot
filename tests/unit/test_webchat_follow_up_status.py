from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.message.components import Plain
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


def _segmented_reply_context() -> SimpleNamespace:
    config = deepcopy(DEFAULT_CONFIG)
    config["platform_settings"]["segmented_reply"].update(enable=True, interval="0,0")
    return SimpleNamespace(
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        pytest.param("爱你。假的。", ["爱你", "假的"], id="group-chat"),
        pytest.param("你完了（我也是。）", ["你完了（我也是。）"], id="paired-tail"),
        pytest.param(
            "她说“等一下。再确认。”。我在这里。",
            ["她说“等一下。再确认。”", "我在这里"],
            id="curly-quotes",
        ),
        pytest.param(
            "记得看[第一项。第二项]。「CI炸了。」。",
            ["记得看[第一项。第二项]", "「CI炸了。」"],
            id="brackets-and-corner-quotes",
        ),
        pytest.param("收到。你呢？我到了！", ["收到", "你呢？我到了！"], id="tone"),
        pytest.param(
            "AstrBot插件快乐版本v4.30.0。\nAll good.  \n",
            ["AstrBot插件快乐版本v4.30.0", "All good"],
            id="whitespace",
        ),
        pytest.param(
            "看[这里。下一条。", ["看[这里", "下一条"], id="unmatched-bracket"
        ),
    ],
)
async def test_default_reply_segmentation(reply: str, expected: list[str]):
    queue_manager = WebChatQueueManager()
    event = _event("segmented-reply", queue_manager)
    event.set_result(
        MessageEventResult()
        .message(reply)
        .set_result_content_type(ResultContentType.LLM_RESULT)
    )
    decorate = ResultDecorateStage()
    await decorate.initialize(_segmented_reply_context())

    async for _ in decorate.process(event):
        pass

    result = event.get_result()
    assert result is not None
    assert result.chain == [Plain(text) for text in expected]


@pytest.mark.asyncio
async def test_segmented_reply_with_multiple_capture_groups():
    queue_manager = WebChatQueueManager()
    event = _event("regex-groups", queue_manager)
    event.set_result(
        MessageEventResult()
        .message("1、收到。2、你呢？还有一条")
        .set_result_content_type(ResultContentType.LLM_RESULT)
    )
    context = _segmented_reply_context()
    # The optional list marker belongs to the match but neither capture.
    context.astrbot_config["platform_settings"]["segmented_reply"]["regex"] = (
        r"(?:\d+、)?([^。！？]+)([。！？]|$)"
    )
    decorate = ResultDecorateStage()
    await decorate.initialize(context)

    async for _ in decorate.process(event):
        pass

    result = event.get_result()
    assert result is not None
    assert result.chain == [Plain("1、收到"), Plain("2、你呢？"), Plain("还有一条")]


@pytest.mark.asyncio
async def test_nonstream_reasoning_is_delivered_once_before_the_reply():
    queue_manager = WebChatQueueManager()
    event = _event("reasoning-request", queue_manager)
    event.set_extra("enable_reasoning", True)
    event.set_extra("_llm_reasoning_content", "Thinking")
    event.set_result(
        MessageEventResult()
        .message("First。Second。")
        .set_result_content_type(ResultContentType.LLM_RESULT)
    )
    context = _segmented_reply_context()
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
            (None, "First"),
            (None, "Second"),
        ]
    finally:
        queue_manager.remove_back_queue("reasoning-request")
