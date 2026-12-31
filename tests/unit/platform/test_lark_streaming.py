import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from astrbot.api.message_components import File, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.lark.lark_event import LarkMessageEvent


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["file-only", "mixed", "card-fallback"])
async def test_streaming_preserves_file_attachments(mode, monkeypatch):
    metrics = SimpleNamespace(record_platform_event=AsyncMock())
    bot = MagicMock()
    bot.im.v1.message.areply = AsyncMock()
    bot.im.v1.message.areply.return_value.success = lambda: True
    monkeypatch.setattr(
        LarkMessageEvent, "_upload_lark_file", AsyncMock(return_value="file_test")
    )
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.message_id = "om_inbound"
    message.sender = MessageMember(user_id="ou_user", nickname="User")
    event = LarkMessageEvent(
        "send a file",
        message,
        PlatformMetadata(name="lark", description="Lark", id="lark-test"),
        "ou_user",
        bot,
    )
    event.bind_metrics(metrics)
    card_ids = [None] if mode == "card-fallback" else ["card_1", "card_2"]
    monkeypatch.setattr(
        event, "_create_streaming_card", AsyncMock(side_effect=card_ids)
    )
    card_text = {}

    async def update_text(card_id, content, sequence):
        card_text[card_id] = content
        return True

    monkeypatch.setattr(event, "_update_streaming_text", update_text)
    monkeypatch.setattr(event, "_close_streaming_mode", AsyncMock())
    attachment = File(file="report.txt", name="report.txt")

    async def chunks():
        if mode == "file-only":
            yield MessageChain([attachment])
        else:
            yield MessageChain([Plain("Report:"), attachment, Plain("See ")])
            yield MessageChain([Plain("page 2.")])

    await event.send_streaming(chunks())
    await asyncio.sleep(0)

    delivered = []
    for call in bot.im.v1.message.areply.await_args_list:
        body = call.args[0].request_body
        content = json.loads(body.content)
        if body.msg_type == "file":
            delivered.append(content["file_key"])
        elif mode == "mixed":
            assert body.msg_type == "interactive"
            delivered.append(card_text[content["data"]["card_id"]])
        else:
            assert body.msg_type == "post"
            delivered.append(content["zh_cn"]["content"][0][0]["text"])

    expected = (
        ["file_test"]
        if mode == "file-only"
        else ["Report:", "file_test", "See page 2."]
    )
    assert delivered == expected
    metrics.record_platform_event.assert_awaited_once()


def _streaming_event(bot=None) -> LarkMessageEvent:
    if bot is None:
        bot = MagicMock()
        bot.im.v1.message.areply = AsyncMock(
            return_value=SimpleNamespace(success=lambda: True, code=0, msg="ok")
        )
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.message_id = "om_inbound"
    message.sender = MessageMember(user_id="ou_user", nickname="User")
    event = LarkMessageEvent(
        "send",
        message,
        PlatformMetadata(name="lark", description="Lark", id="lark-test"),
        "ou_user",
        bot,
    )
    event.bind_metrics(SimpleNamespace(record_platform_event=AsyncMock()))
    return event


@pytest.mark.asyncio
async def test_streaming_final_update_failure_sends_unsent_text(monkeypatch):
    import astrbot.core.platform.sources.lark.lark_event as lark_event_module

    event = _streaming_event()
    event._create_streaming_card = AsyncMock(return_value="card_1")
    event._send_card_message = AsyncMock(return_value=True)
    event._update_streaming_text = AsyncMock(return_value=False)
    event._close_streaming_mode = AsyncMock(return_value=True)
    event._send_reply = AsyncMock()
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_event_module.logger, "warning", logger_warning)

    async def chunks():
        yield MessageChain([Plain("hello")])

    result = await event.send_streaming(chunks())

    assert result.success
    event._send_card_message.assert_awaited_once()
    event._close_streaming_mode.assert_awaited_once()
    event._send_reply.assert_awaited_once()
    fallback_chain = event._send_reply.await_args.args[0]
    assert [component.text for component in fallback_chain.chain] == ["hello"]
    assert logger_warning.called


@pytest.mark.asyncio
async def test_streaming_final_update_timeout_does_not_resend_text(monkeypatch):
    import astrbot.core.platform.sources.lark.lark_event as lark_event_module

    event = _streaming_event()
    event._create_streaming_card = AsyncMock(return_value="card_1")
    event._send_card_message = AsyncMock(return_value=True)
    event._update_streaming_text = AsyncMock(return_value=None)
    event._close_streaming_mode = AsyncMock(return_value=True)
    event._send_reply = AsyncMock()
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_event_module.logger, "warning", logger_warning)

    async def chunks():
        yield MessageChain([Plain("hello")])

    result = await event.send_streaming(chunks())

    assert result.success
    event._close_streaming_mode.assert_awaited_once()
    event._send_reply.assert_not_awaited()
    assert logger_warning.called


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ReadTimeout("uncertain update"), None),
        (httpx.ConnectTimeout("definite failure"), False),
    ],
)
async def test_update_streaming_text_classifies_transport_errors(error, expected):
    bot = MagicMock()
    bot.cardkit.v1.card_element.acontent = AsyncMock(side_effect=error)
    event = _streaming_event(bot)

    result = await event._update_streaming_text("card_1", "hello", 1)

    assert result is expected


@pytest.mark.asyncio
async def test_close_streaming_mode_retries_finitely(monkeypatch):
    import astrbot.core.platform.sources.lark.lark_event as lark_event_module

    asettings = AsyncMock(side_effect=RuntimeError("boom"))
    bot = MagicMock()
    bot.cardkit.v1.card.asettings = asettings
    event = _streaming_event(bot)
    monkeypatch.setattr(lark_event_module, "_STREAMING_CLOSE_RETRY_DELAY_SECONDS", 0)
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_event_module.logger, "warning", logger_warning)

    result = await event._close_streaming_mode("card_1", 2)

    assert result is False
    assert asettings.await_count == 3
    logger_warning.assert_called_once()


@pytest.mark.asyncio
async def test_streaming_card_send_failure_falls_back_without_holding_card(monkeypatch):
    import astrbot.core.platform.sources.lark.lark_event as lark_event_module

    event = _streaming_event()
    event._create_streaming_card = AsyncMock(return_value="card_1")
    event._send_card_message = AsyncMock(return_value=False)
    event._update_streaming_text = AsyncMock(return_value=True)
    event._close_streaming_mode = AsyncMock()
    event._send_reply = AsyncMock()
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_event_module.logger, "warning", logger_warning)

    async def chunks():
        yield MessageChain([Plain("hello")])

    result = await event.send_streaming(chunks())

    assert result.success
    event._send_card_message.assert_awaited_once()
    event._update_streaming_text.assert_not_awaited()
    event._close_streaming_mode.assert_not_awaited()
    event._send_reply.assert_awaited_once()
    fallback_chain = event._send_reply.await_args.args[0]
    assert [component.text for component in fallback_chain.chain] == ["hello"]
    assert logger_warning.called


@pytest.mark.asyncio
async def test_streaming_uncertain_card_send_error_propagates_without_fallback(
    monkeypatch,
):
    import astrbot.core.platform.sources.lark.lark_event as lark_event_module

    event = _streaming_event()
    event._create_streaming_card = AsyncMock(return_value="card_1")
    event._send_card_message = AsyncMock(
        side_effect=httpx.ReadTimeout("uncertain delivery")
    )
    event._update_streaming_text = AsyncMock(return_value=True)
    event._close_streaming_mode = AsyncMock()
    event._send_reply = AsyncMock()
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_event_module.logger, "warning", logger_warning)

    async def chunks():
        yield MessageChain([Plain("hello")])

    with pytest.raises(httpx.ReadTimeout):
        await event.send_streaming(chunks())

    event._send_card_message.assert_awaited_once()
    event._update_streaming_text.assert_not_awaited()
    event._close_streaming_mode.assert_not_awaited()
    event._send_reply.assert_not_awaited()
    logger_warning.assert_not_called()


@pytest.mark.asyncio
async def test_streaming_proactive_card_send_exception_falls_back(monkeypatch):
    import astrbot.core.platform.sources.lark.lark_event as lark_event_module

    event = _streaming_event()
    event._create_streaming_card = AsyncMock(return_value="card_1")
    event._send_card_message = AsyncMock(
        side_effect=RuntimeError("[Lark] Message send failed (230001): denied")
    )
    event._update_streaming_text = AsyncMock(return_value=True)
    event._close_streaming_mode = AsyncMock()
    event._send_reply = AsyncMock()
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_event_module.logger, "warning", logger_warning)

    async def chunks():
        yield MessageChain([Plain("hello")])

    result = await event.send_streaming(chunks())

    assert result.success
    event._send_card_message.assert_awaited_once()
    event._update_streaming_text.assert_not_awaited()
    event._close_streaming_mode.assert_not_awaited()
    event._send_reply.assert_awaited_once()
    fallback_chain = event._send_reply.await_args.args[0]
    assert [component.text for component in fallback_chain.chain] == ["hello"]
    assert logger_warning.called
