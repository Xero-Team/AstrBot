"""Tests for synthetic cron event send accounting."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.message.message_event_result import (
    MessageChain,
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.respond.stage import RespondStage
from astrbot.core.platform.astr_message_event import STREAMING_DELIVERY_ATTEMPTS_EXTRA
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.send_result import (
    DeliveryAttempt,
    DeliveryReceipt,
    PlatformSendResult,
)


def _result(success: bool) -> PlatformSendResult:
    return PlatformSendResult(
        platform_id="test",
        success=success,
        target="session-1",
        message_count=1,
    )


@pytest.fixture
def cron_event():
    """Create a real event with controlled transport.

    Returns:
        Event and its transport mock.
    """
    send = AsyncMock(return_value=_result(True))
    event = CronMessageEvent(
        context=SimpleNamespace(send_message=send),
        session=MessageSession.from_str("test:FriendMessage:session-1"),
        message="scheduled task",
    )
    return event, send


@pytest.mark.asyncio
async def test_successful_send_records_send_oper(cron_event):
    event, send = cron_event

    result = await event.send(MessageChain().message("result"))
    await asyncio.sleep(0)

    assert result.success is True
    assert event._has_send_oper is True
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_send_does_not_record_send_oper(cron_event):
    event, send = cron_event
    send.return_value = _result(False)

    result = await event.send(MessageChain().message("result"))
    await asyncio.sleep(0)

    assert result.success is False
    assert event._has_send_oper is False
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_targetless_event_does_not_send():
    send = AsyncMock(return_value=_result(True))
    event = CronMessageEvent(
        context=SimpleNamespace(send_message=send),
        session=MessageSession.from_str("cron:OtherMessage:job-1"),
        message="scheduled task",
        targetless=True,
    )

    result = await event.send(MessageChain().message("result"))
    await asyncio.sleep(0)

    assert result.success is True
    assert event._has_send_oper is False
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_none_message_does_not_send(cron_event):
    event, send = cron_event

    await event.send(None)
    await asyncio.sleep(0)

    assert event._has_send_oper is False
    send.assert_not_awaited()


def test_cron_event_source_defaults_to_cron(cron_event):
    event, _send = cron_event

    assert event.source == "cron"


def test_cron_event_records_explicit_source():
    event = CronMessageEvent(
        context=SimpleNamespace(send_message=AsyncMock()),
        session=MessageSession.from_str("test:FriendMessage:session-1"),
        message="background task finished",
        source="background_task",
    )

    assert event.source == "background_task"


def test_cron_event_uses_sender_identity_for_the_sender(cron_event):
    event, _send = cron_event

    assert event.get_self_id() == ""
    assert event.get_sender_id() == "astrbot"


@pytest.mark.asyncio
async def test_streaming_preserves_detailed_attempts_and_transport_errors(cron_event):
    event, send = cron_event
    split = PlatformSendResult.from_delivery_attempts(
        [
            DeliveryAttempt(
                status="accepted",
                message_count=1,
                message_ids=("first",),
                semantic_text="a",
            ),
            DeliveryAttempt(status="failed", semantic_text="b"),
        ],
        platform_id="test",
        target="session-1",
    )
    skipped = PlatformSendResult(
        platform_id="test", target="session-1", success=False, status="skipped"
    )
    send.side_effect = [split, OSError("offline"), skipped, _result(True)]

    async def fragments():
        for text in ("ab", "c", "d", "e"):
            yield MessageChain().message(text)

    result = await event.send_streaming(fragments())
    assert result.status == "partial"
    assert not result.success
    assert result.message_count == 2
    assert result.message_ids == ("first",)
    assert [(part.status, part.semantic_text) for part in result.delivery_attempts] == [
        ("accepted", "a"),
        ("failed", "b"),
        ("unknown", "c"),
        ("skipped", "d"),
        ("accepted", "e"),
    ]
    assert send.await_count == 4


@pytest.mark.asyncio
async def test_streaming_control_chunks_are_not_platform_acceptances(cron_event):
    event, send = cron_event

    async def controls():
        yield None
        yield MessageChain()
        yield MessageChain(type="break")

    result = await event.send_streaming(controls())
    assert result.status == "skipped"
    assert not result.delivery_attempts
    assert not event._has_send_oper
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_streaming_does_not_store_reasoning_or_tool_status_as_history(cron_event):
    event, send = cron_event
    send.return_value = PlatformSendResult.from_delivery_attempts(
        [DeliveryAttempt(status="accepted", semantic_text="internal")],
        platform_id="test",
        target="session-1",
    )

    async def metadata():
        yield MessageChain(type="reasoning").message("thinking")
        yield MessageChain(type="tool_call").message("working")

    result = await event.send_streaming(metadata())
    assert result.status == "accepted"
    assert [part.semantic_text for part in result.delivery_attempts] == ["", ""]


@pytest.mark.asyncio
async def test_streaming_propagates_cancellation(cron_event):
    event, send = cron_event
    send.side_effect = asyncio.CancelledError()

    async def fragments():
        yield MessageChain().message("a")
        yield MessageChain().message("b")

    with pytest.raises(asyncio.CancelledError):
        await event.send_streaming(fragments())
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_streaming_fills_missing_attempt_history_text(cron_event):
    event, send = cron_event
    send.return_value = PlatformSendResult.from_delivery_attempts(
        [
            DeliveryAttempt(status="accepted", message_count=1, message_ids=("first",)),
            DeliveryAttempt(status="failed"),
        ],
        platform_id="test",
        target="session-1",
    )

    async def fragments():
        yield MessageChain().message("body")

    result = await event.send_streaming(fragments())
    assert result.status == "partial"
    assert [part.semantic_text for part in result.delivery_attempts] == [
        "body",
        "body",
    ]
    assert DeliveryReceipt.aggregate(result.delivery_attempts).history_text == "body"


@pytest.mark.asyncio
async def test_streaming_abort_preserves_accepted_attempts(cron_event):
    event, send = cron_event
    send.return_value = _result(True)

    async def fragments():
        yield MessageChain().message("accepted")
        raise RuntimeError("stream failed")

    result = await event.send_streaming(fragments())
    assert result.status == "partial"
    assert [(part.status, part.semantic_text) for part in result.delivery_attempts] == [
        ("accepted", "accepted"),
        ("unknown", ""),
    ]


@pytest.mark.asyncio
async def test_streaming_abort_before_sending_is_unconfirmed(cron_event):
    event, _send = cron_event

    async def fragments():
        raise RuntimeError("stream failed")
        yield MessageChain().message("never")

    result = await event.send_streaming(fragments())
    assert result.status == "unknown"
    assert len(result.delivery_attempts) == 1


@pytest.mark.asyncio
async def test_streaming_logs_redacted_send_errors(cron_event, caplog):
    event, send = cron_event
    send.side_effect = RuntimeError("https://example.test/hook?token=secret-token")

    async def fragments():
        yield MessageChain().message("body")

    with caplog.at_level(logging.ERROR):
        result = await event.send_streaming(fragments())
    attempt = result.delivery_attempts[0]
    assert result.status == attempt.status == "unknown"
    assert "Cron streaming send failed" in caplog.text
    assert "secret-token" not in caplog.text
    assert "secret-token" not in (attempt.error_summary or "")
    assert "[REDACTED_URL]" in (attempt.error_summary or "")


@pytest.mark.asyncio
async def test_streaming_cancellation_persists_accepted_attempts(cron_event):
    event, send = cron_event
    send.side_effect = [_result(True), asyncio.CancelledError()]

    async def fragments():
        yield MessageChain().message("accepted")
        yield MessageChain().message("cancelled")

    with pytest.raises(asyncio.CancelledError):
        await event.send_streaming(fragments())
    attempts = event.get_extra(STREAMING_DELIVERY_ATTEMPTS_EXTRA)
    assert [(part.status, part.semantic_text) for part in attempts] == [
        ("accepted", "accepted"),
        ("unknown", "cancelled"),
    ]


@pytest.mark.asyncio
async def test_response_records_partial_receipt_when_stream_is_cancelled(cron_event):
    event, send = cron_event
    send.side_effect = [_result(True), asyncio.CancelledError()]

    async def fragments():
        yield MessageChain().message("accepted")
        yield MessageChain().message("cancelled")

    event.set_result(
        MessageEventResult()
        .set_result_content_type(ResultContentType.STREAMING_RESULT)
        .set_async_stream(fragments())
    )
    stage = RespondStage()
    stage.config = {"provider_settings": {}}
    stage.platform_settings = {"path_mapping": []}
    stage.enable_seg = False
    stage.ctx = SimpleNamespace(
        astrbot_config={},
        file_token_service=MagicMock(),
        handlers=SimpleNamespace(
            get_handlers_by_event_type=lambda *_args, **_kwargs: []
        ),
        plugins=SimpleNamespace(),
        execution_context=SimpleNamespace(persist_accepted_group_response=AsyncMock()),
    )

    with pytest.raises(asyncio.CancelledError):
        await stage.process(event)
    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "partial"
    assert receipt.history_text == "accepted"


def test_cron_event_carries_group_id_for_rule_matching():
    event = CronMessageEvent(
        context=SimpleNamespace(send_message=AsyncMock()),
        session=MessageSession.from_str("telegram:GroupMessage:group-1"),
        message="scheduled task",
        group_id="group-1",
    )

    assert event.get_group_id() == "group-1"
    assert event.message_obj.group_id == "group-1"


def test_cron_event_group_id_defaults_empty():
    event = CronMessageEvent(
        context=SimpleNamespace(send_message=AsyncMock()),
        session=MessageSession.from_str("test:FriendMessage:session-1"),
        message="scheduled task",
    )

    assert event.get_group_id() == ""
