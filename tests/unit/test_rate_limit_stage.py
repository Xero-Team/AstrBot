import asyncio
import logging
from collections import deque
from datetime import timedelta
from time import monotonic
from unittest.mock import patch

import pytest

from astrbot.core.pipeline.rate_limit_check import stage as rate_limit_stage


class FakeEvent:
    """Minimal message event used by the rate-limit stage tests."""

    session_id = "test-session"
    unified_msg_origin = "test-platform:GroupMessage:test-session"

    def __init__(
        self,
        session_id: str = session_id,
        unified_msg_origin: str = unified_msg_origin,
        extras: dict | None = None,
    ) -> None:
        self.session_id = session_id
        self.unified_msg_origin = unified_msg_origin
        self.stopped = False
        self._extras = extras or {}

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)

    def stop_event(self) -> None:
        """Stop event propagation for discard-strategy compatibility."""
        self.stopped = True


@pytest.mark.asyncio
async def test_different_platforms_do_not_share_rate_limit_state():
    """Ensure identical session IDs remain isolated across platform instances."""
    limiter = rate_limit_stage.RateLimitStage()
    limiter.rate_limit_count = 1
    limiter.rate_limit_time = timedelta(seconds=60)
    limiter.rl_strategy = "discard"

    first_event = FakeEvent(
        session_id="same-session",
        unified_msg_origin="platform-a:GroupMessage:same-session",
    )
    second_event = FakeEvent(
        session_id="same-session",
        unified_msg_origin="platform-b:GroupMessage:same-session",
    )

    await limiter.process(first_event)
    await limiter.process(second_event)

    expected_keys = {
        first_event.unified_msg_origin,
        second_event.unified_msg_origin,
    }
    assert not first_event.stopped
    assert not second_event.stopped
    assert set(limiter.event_timestamps) == expected_keys
    first_lock = limiter._lock_for(first_event.unified_msg_origin)
    second_lock = limiter._lock_for(second_event.unified_msg_origin)
    assert first_lock is not second_lock


@pytest.mark.asyncio
async def test_passthrough_notice_events_bypass_rate_limit():
    limiter = rate_limit_stage.RateLimitStage()
    limiter.rate_limit_count = 1
    limiter.rate_limit_time = timedelta(seconds=60)
    limiter.rl_strategy = "discard"

    for _ in range(3):
        notice = FakeEvent(extras={"platform_notice_event": True})
        await limiter.process(notice)
        assert not notice.stopped

    real_event = FakeEvent()
    await limiter.process(real_event)
    assert not real_event.stopped
    assert set(limiter.event_timestamps) == {real_event.unified_msg_origin}


@pytest.mark.asyncio
async def test_cleanup_reclaims_idle_sessions_and_preserves_active_limits():
    """An expired session should be reclaimed even if it never sends again."""
    limiter = rate_limit_stage.RateLimitStage()
    limiter.rate_limit_count = 1
    limiter.rate_limit_time = timedelta(seconds=60)
    limiter.rl_strategy = "discard"
    with patch.object(rate_limit_stage, "monotonic", return_value=0.0) as clock:
        await limiter.process(FakeEvent(unified_msg_origin="idle"))
        clock.return_value = 45.0
        await limiter.process(FakeEvent())
        clock.return_value = 65.0
        repeated = FakeEvent()
        await limiter.process(repeated)

    assert repeated.stopped
    assert set(limiter.event_timestamps) == {FakeEvent.unified_msg_origin}
    assert "idle" not in limiter.locks


@pytest.mark.asyncio
async def test_stalled_concurrent_events_use_current_time_after_lock(monkeypatch):
    """Ensure queued events do not reuse timestamps captured before lock waits."""
    virtual_seconds = 0.0
    sleep_durations: list[float] = []
    real_sleep = asyncio.sleep
    limiter = rate_limit_stage.RateLimitStage()
    limiter.rate_limit_count = 2
    limiter.rate_limit_time = timedelta(seconds=60)
    limiter.rl_strategy = "stall"
    umo = FakeEvent.unified_msg_origin

    async def fake_sleep(duration: float) -> None:
        """Advance virtual time after allowing concurrent tasks to queue."""
        nonlocal virtual_seconds
        sleep_durations.append(duration)
        lock = limiter.locks.get(umo)
        timestamps = limiter.event_timestamps.get(umo)
        assert lock is not None and lock.locked()
        assert timestamps == deque([virtual_seconds] * 2)
        target_time = virtual_seconds + duration
        await real_sleep(0)
        virtual_seconds = target_time
        # Trigger cleanup while this session still has queued requests.
        await limiter.process(FakeEvent(unified_msg_origin="other"))
        assert limiter.locks.get(umo) is lock
        assert limiter.event_timestamps.get(umo) is timestamps

    monkeypatch.setattr(rate_limit_stage, "monotonic", lambda: virtual_seconds)
    monkeypatch.setattr(rate_limit_stage.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(rate_limit_stage.logger, "info", lambda *args, **kwargs: None)

    await asyncio.gather(*(limiter.process(FakeEvent()) for _ in range(5)))

    margin = 0.3
    expected_stall = limiter.rate_limit_time.total_seconds() + margin
    assert sleep_durations == pytest.approx([expected_stall, expected_stall])
    assert limiter.event_timestamps.get(umo) == deque([2 * expected_stall])


def test_initialize_normalizes_invalid_strategy(caplog):
    limiter = rate_limit_stage.RateLimitStage()
    import types

    ctx = types.SimpleNamespace(
        astrbot_config={
            "platform_settings": {
                "rate_limit": {
                    "count": 1,
                    "time": 60,
                    "strategy": "STALL",
                    "max_sessions": 10,
                }
            }
        }
    )
    asyncio.run(limiter.initialize(ctx))

    assert limiter.rl_strategy == "stall"
    assert "无效的限流策略" in caplog.text


@pytest.mark.asyncio
async def test_invalid_runtime_strategy_does_not_busy_loop(caplog):
    limiter = rate_limit_stage.RateLimitStage()
    limiter.rate_limit_count = 1
    limiter.rate_limit_time = timedelta(seconds=60)
    limiter.rl_strategy = "bogus"
    limiter.max_sessions = 10
    event = FakeEvent()
    limiter.event_timestamps[event.unified_msg_origin].append(monotonic())

    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(limiter.process(event), timeout=0.5)

    assert event.stopped is False
    assert "无效的限流策略" in caplog.text


def test_idle_session_locks_are_released():
    limiter = rate_limit_stage.RateLimitStage()

    lock = limiter._lock_for("session-a")
    assert "session-a" in limiter.locks

    del lock

    assert "session-a" not in limiter.locks


@pytest.mark.asyncio
async def test_prune_keeps_state_for_a_session_holding_its_lock():
    limiter = rate_limit_stage.RateLimitStage()
    limiter.event_timestamps["busy"]  # Create the empty queue other sessions prune.

    async with limiter._lock_for("busy"):
        limiter._prune_idle_sessions(
            0.0,
            active_session_id="other",
        )
        assert "busy" in limiter.event_timestamps


class RuleEvent(FakeEvent):
    """Event with the fields the permission-rule limiter reads."""

    def __init__(
        self,
        *,
        sender_id: str = "member-1",
        platform_id: str = "telegram",
        group_id: str = "group-1",
    ) -> None:
        super().__init__()
        self.sender_id = sender_id
        self.platform_id = platform_id
        self.group_id = group_id
        self.platform_member_role = "member"
        self.auth_context = None
        self.result = None
        self.sent = []

    def get_sender_id(self) -> str:
        return self.sender_id

    def get_platform_id(self) -> str:
        return self.platform_id

    def get_group_id(self) -> str:
        return self.group_id

    def set_result(self, result) -> None:
        self.result = result

    def clear_result(self) -> None:
        self.result = None

    async def send(self, result) -> None:
        self.sent.append(result)


@pytest.mark.asyncio
async def test_permission_rule_limit_runs_before_session_window(tmp_path):
    """Sender rules refuse and notify once even when fixed-window is disabled."""
    from types import SimpleNamespace

    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(str(tmp_path / "rules.db"))
    await db.initialize()
    try:
        limiter = rate_limit_stage.RateLimitStage()
        ctx = SimpleNamespace(
            astrbot_config={
                "platform_settings": {
                    "rate_limit": {
                        "count": 0,
                        "time": 60,
                        "strategy": "discard",
                        "max_sessions": 10,
                    }
                },
                "permission_rules": [
                    {
                        "id": "member-limit",
                        "match": "group-1/member-1",
                        "rate_limit": [{"window": 60, "count": 1}],
                    }
                ],
            },
            execution_context=SimpleNamespace(database=db),
        )
        await limiter.initialize(ctx)

        first = RuleEvent()
        await limiter.process(first)
        assert first.stopped is False
        assert first.sent == []

        second = RuleEvent()
        await limiter.process(second)
        assert second.stopped is True
        assert len(second.sent) == 1
        assert second.result is None

        third = RuleEvent()
        await limiter.process(third)
        assert third.stopped is True
        assert third.sent == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_permission_rule_limit_fails_closed_without_database():
    from types import SimpleNamespace

    from astrbot.core.auth.permission_rate_limit import UNAVAILABLE_REPLY

    limiter = rate_limit_stage.RateLimitStage()
    ctx = SimpleNamespace(
        astrbot_config={
            "platform_settings": {
                "rate_limit": {
                    "count": 0,
                    "time": 60,
                    "strategy": "discard",
                    "max_sessions": 10,
                }
            },
            "permission_rules": [
                {
                    "id": "all",
                    "match": "*",
                    "rate_limit": [{"window": 60, "count": 1}],
                }
            ],
        },
        execution_context=SimpleNamespace(database=None),
    )
    await limiter.initialize(ctx)

    event = RuleEvent()
    await limiter.process(event)

    assert event.stopped is True
    assert len(event.sent) == 1
    assert event.result is None
    assert UNAVAILABLE_REPLY in event.sent[0].get_plain_text()


@pytest.mark.asyncio
async def test_permission_rule_limit_fails_closed_without_context_uses_snapshot():
    from astrbot.core.auth.models import AuthContext, PermissionPolicy
    from astrbot.core.auth.permission_rate_limit import UNAVAILABLE_REPLY

    limiter = rate_limit_stage.RateLimitStage()
    event = RuleEvent()
    event.auth_context = AuthContext(
        subject=None,  # type: ignore[arg-type]
        source="im",
        config_id="default",
        authenticated=True,
        permission_policy=PermissionPolicy(rate_limits=((60, 1),)),
    )

    await limiter.process(event)

    assert event.stopped is True
    assert len(event.sent) == 1
    assert UNAVAILABLE_REPLY in event.sent[0].get_plain_text()
