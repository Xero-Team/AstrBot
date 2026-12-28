"""Retention and progress updates on in-memory BTW sessions."""

from datetime import UTC, datetime, timedelta

import pytest

from astrbot.core.agent.btw import types, work_sessions
from astrbot.core.agent.btw.types import WorkDelegation, WorkSessionStatus
from astrbot.core.agent.btw.work_sessions import WorkSessionManager


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 1, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(work_sessions, "datetime", Clock)
    monkeypatch.setattr(types, "datetime", Clock)
    return Clock


@pytest.mark.asyncio
async def test_retention_follows_last_update_and_preserves_active_sessions(clock):
    manager = WorkSessionManager(max_age_seconds=60)
    finished = await manager.create("same", "done")
    clock.current += timedelta(seconds=30)
    await manager.update_status(finished.id, WorkSessionStatus.COMPLETED)
    active = await manager.create("same", "newer")
    await manager.update_status(active.id, WorkSessionStatus.RUNNING)
    pending = await manager.create("other", "queued")

    clock.current += timedelta(seconds=31)
    assert finished in await manager.list_sessions()
    clock.current += timedelta(seconds=30)
    assert finished not in await manager.list_sessions()
    assert await manager.get_by_id(finished.id) is None
    assert await manager.get_for_origin("same") is active
    assert await manager.get_by_id(pending.id) is pending


@pytest.mark.asyncio
async def test_shortening_retention_applies_on_next_operation(clock):
    manager = WorkSessionManager(max_age_seconds=3600)
    session = await manager.create("one", "work")
    await manager.cancel_if_pending(session.id)
    clock.current += timedelta(seconds=120)
    assert await manager.list_sessions() == [session]
    manager.set_max_age_seconds(60)
    assert await manager.list_sessions() == []
    assert await manager.get_for_origin("one") is None


@pytest.mark.asyncio
async def test_configured_retention_is_not_clamped(clock):
    retention = 2**32
    manager = WorkSessionManager(max_age_seconds=retention)
    session = await manager.create("one", "work")
    await manager.cancel_if_pending(session.id)
    clock.current += timedelta(seconds=retention - 1)
    assert await manager.list_sessions() == [session]
    clock.current += timedelta(seconds=2)
    assert await manager.list_sessions() == []


@pytest.mark.asyncio
async def test_progress_does_not_scan_all_sessions_before_expiry(clock, monkeypatch):
    class CountScans(dict):
        scans = 0

        def items(self):
            self.scans += 1
            return super().items()

    manager = WorkSessionManager(max_age_seconds=60)
    history = await manager.create("first", "done")
    await manager.update_status(history.id, WorkSessionStatus.COMPLETED)
    active = await manager.create("second", "run")
    await manager.update_status(active.id, WorkSessionStatus.RUNNING)
    await manager.start_delegation(active.id, WorkDelegation("run", "a", "a", "a", "a"))
    sessions = CountScans(manager._by_id)
    monkeypatch.setattr(manager, "_by_id", sessions)
    for _ in range(100):
        assert await manager.record_delegation_event(
            active.id, "run", event_type="progress", summary="working"
        )
    assert sessions.scans == 0
    clock.current += timedelta(seconds=61)
    assert await manager.get_by_id(active.id) is active
    assert await manager.get_by_id(active.id) is active
    assert history.id not in sessions
    assert sessions.scans == 1
