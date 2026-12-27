"""Tests for synthetic cron event send accounting."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.send_result import DeliveryAttempt, PlatformSendResult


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
