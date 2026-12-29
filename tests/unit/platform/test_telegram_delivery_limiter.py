import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, NetworkError, RetryAfter

from astrbot.core.platform.sources.telegram.rate_limit import (
    LimitedTelegramClient,
    TelegramDeliveryLimiter,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def time(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += delay
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_limiter_reserves_global_and_chat_slots_for_concurrent_chats():
    clock = FakeClock()
    limiter = TelegramDeliveryLimiter(
        global_interval=1.0,
        chat_interval=0.0,
        clock=clock.time,
        sleep=clock.sleep,
    )
    calls: list[tuple[str, float]] = []

    async def deliver(chat: str) -> None:
        await limiter.call(
            chat, lambda: _record(calls, chat, clock.now), retryable=False
        )

    async def _run() -> None:
        await asyncio.gather(deliver("one"), deliver("two"))

    async def _record(target: list[tuple[str, float]], chat: str, now: float) -> None:
        target.append((chat, now))

    await _run()
    assert calls == [("one", 0.0), ("two", 1.0)]


@pytest.mark.asyncio
async def test_limiter_retries_retry_after_within_budget():
    clock = FakeClock()
    limiter = TelegramDeliveryLimiter(
        global_interval=0.0,
        chat_interval=0.0,
        max_retries=2,
        retry_budget=5.0,
        clock=clock.time,
        sleep=clock.sleep,
    )
    attempts = 0

    async def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RetryAfter(2)
        return "ok"

    assert await limiter.call("chat", operation, retryable=True) == "ok"
    assert attempts == 2
    assert clock.now == 2
    assert limiter.diagnostics["retried"] == 1


@pytest.mark.asyncio
async def test_limiter_retries_timedelta_retry_after():
    clock = FakeClock()
    limiter = TelegramDeliveryLimiter(
        global_interval=0.0,
        chat_interval=0.0,
        max_retries=1,
        retry_budget=5.0,
        clock=clock.time,
        sleep=clock.sleep,
    )
    attempts = 0

    async def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RetryAfter(timedelta(seconds=2))
        return "ok"

    assert await limiter.call("chat", operation, retryable=True) == "ok"
    assert attempts == 2
    assert clock.now == 2


@pytest.mark.asyncio
async def test_limiter_does_not_retry_ambiguous_send():
    clock = FakeClock()
    limiter = TelegramDeliveryLimiter(
        global_interval=0.0,
        chat_interval=0.0,
        clock=clock.time,
        sleep=clock.sleep,
    )
    operation = 0

    async def send() -> None:
        nonlocal operation
        operation += 1
        raise RetryAfter(1)

    with pytest.raises(RetryAfter):
        await limiter.call("chat", send, retryable=False)
    assert operation == 1
    assert clock.now == 0


@pytest.mark.asyncio
async def test_limiter_retries_idempotent_edit_after_network_error():
    clock = FakeClock()
    limiter = TelegramDeliveryLimiter(
        global_interval=0.0,
        chat_interval=0.0,
        max_retries=2,
        retry_budget=5.0,
        clock=clock.time,
        sleep=clock.sleep,
    )
    attempts = 0

    async def edit() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise NetworkError("offline")
        return "ok"

    assert await limiter.call("chat", edit, retryable=True) == "ok"
    assert attempts == 3
    assert clock.now == 1.5
    assert limiter.diagnostics["retried"] == 2
    assert limiter.diagnostics["network_error"] == 2


@pytest.mark.asyncio
async def test_limiter_does_not_retry_rejected_or_ambiguous_network_failures():
    clock = FakeClock()
    limiter = TelegramDeliveryLimiter(
        global_interval=0.0,
        chat_interval=0.0,
        max_retries=2,
        retry_budget=5.0,
        clock=clock.time,
        sleep=clock.sleep,
    )
    attempts = 0

    async def rejected() -> None:
        nonlocal attempts
        attempts += 1
        raise BadRequest("Message is not modified")

    with pytest.raises(BadRequest):
        await limiter.call("chat", rejected, retryable=True)
    assert attempts == 1
    assert clock.now == 0

    attempts = 0

    async def send() -> None:
        nonlocal attempts
        attempts += 1
        raise NetworkError("ambiguous send")

    with pytest.raises(NetworkError):
        await limiter.call("chat", send, retryable=False)
    assert attempts == 1
    assert clock.now == 0
    assert limiter.diagnostics["retry_exhausted"] == 1


@pytest.mark.asyncio
async def test_limiter_wait_is_cancellation_aware():
    started = asyncio.Event()
    release = asyncio.Event()

    async def sleep(_: float) -> None:
        started.set()
        await release.wait()

    limiter = TelegramDeliveryLimiter(
        global_interval=1.0,
        chat_interval=0.0,
        sleep=sleep,
    )
    await limiter.call("chat", _noop, retryable=False)
    task = asyncio.create_task(limiter.call("chat", _noop, retryable=False))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task)


@pytest.mark.asyncio
async def test_limited_client_routes_media_groups_through_limiter():
    clock = FakeClock()
    limiter = TelegramDeliveryLimiter(
        global_interval=0.0,
        chat_interval=0.0,
        clock=clock.time,
        sleep=clock.sleep,
    )
    client = type("FakeTelegramClient", (), {})()
    client.send_media_group = AsyncMock(return_value=["sent"])
    limited_client = LimitedTelegramClient(client, limiter)

    result = await limited_client.send_media_group(
        chat_id="chat",
        media=["media-1", "media-2"],
    )

    assert result == ["sent"]
    client.send_media_group.assert_awaited_once_with(
        chat_id="chat",
        media=["media-1", "media-2"],
    )
    assert limiter.diagnostics["sent"] == 1


async def _noop() -> None:
    return None


@pytest.mark.asyncio
async def test_limited_client_routes_location_venue_and_dice_through_limiter():
    clock = FakeClock()
    limiter = TelegramDeliveryLimiter(
        global_interval=0.0,
        chat_interval=0.0,
        clock=clock.time,
        sleep=clock.sleep,
    )
    client = type("FakeTelegramClient", (), {})()
    for name in ("send_location", "send_venue", "send_dice"):
        setattr(client, name, AsyncMock(return_value="sent"))
    limited_client = LimitedTelegramClient(client, limiter)

    for name in ("send_location", "send_venue", "send_dice"):
        assert await getattr(limited_client, name)(chat_id="chat") == "sent"
        getattr(client, name).assert_awaited_once_with(chat_id="chat")
        assert name in LimitedTelegramClient._METHODS
        assert name not in LimitedTelegramClient._RETRYABLE
    assert limiter.diagnostics["sent"] == 3


@pytest.mark.asyncio
async def test_limiter_does_not_retry_dice_delivery():
    clock = FakeClock()
    limiter = TelegramDeliveryLimiter(
        global_interval=0.0,
        chat_interval=0.0,
        max_retries=2,
        retry_budget=5.0,
        clock=clock.time,
        sleep=clock.sleep,
    )
    client = type("FakeTelegramClient", (), {})()
    client.send_dice = AsyncMock(side_effect=RetryAfter(1))
    limited_client = LimitedTelegramClient(client, limiter)

    with pytest.raises(RetryAfter):
        await limited_client.send_dice(chat_id="chat")

    assert client.send_dice.await_count == 1
    assert clock.now == 0


@pytest.mark.asyncio
async def test_limiter_releases_coalesce_state_after_call():
    limiter = TelegramDeliveryLimiter(global_interval=0.0, chat_interval=0.0)
    limiter.supersede("draft:chat:1")

    await limiter.call(
        "chat",
        _noop,
        retryable=False,
        coalesce_key="draft:chat:1",
    )

    assert limiter._generations == {}
    assert limiter._coalesce_active == {}
