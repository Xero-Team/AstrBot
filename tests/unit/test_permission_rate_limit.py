"""Tests for the SQLite sliding-window permission rate limiter."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from astrbot.core.auth.models import AuthContext
from astrbot.core.auth.permission_rate_limit import (
    DEFAULT_REPLY,
    UNAVAILABLE_REPLY,
    RateLimiter,
    account_of,
    check_rate_limit,
    format_duration,
    format_limit,
    is_counted,
)
from astrbot.core.auth.rules import PermissionPolicy
from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.message_session import MessageSession


async def _db(tmp_path) -> SQLiteDatabase:
    db = SQLiteDatabase(str(tmp_path / "rate-limit.db"))
    await db.initialize()
    return db


async def _usage_rows(db: SQLiteDatabase) -> list[tuple[str, float]]:
    async with db.get_db() as session:
        rows = await session.execute(
            text("SELECT account, used_at FROM permission_usage ORDER BY id")
        )
        return [(row[0], row[1]) for row in rows.all()]


@pytest.mark.asyncio
async def test_sliding_window_counts_refuses_and_does_not_count_refusals(tmp_path):
    db = await _db(tmp_path)
    try:
        limiter = RateLimiter(db)
        limits = ((60, 2), (3600, 3))
        now = 1_000_000.0
        first, refused = await limiter.acquire("telegram:u1", limits, now=now)
        assert first is not None and refused is None
        second, refused = await limiter.acquire("telegram:u1", limits, now=now + 1)
        assert second is not None and refused is None
        use_id, refused = await limiter.acquire("telegram:u1", limits, now=now + 2)
        assert use_id is None and refused is not None
        wait, (window, count) = refused
        assert window == 60 and count == 2 and wait > 0

        # A refused request is not stored.
        assert len(await _usage_rows(db)) == 2

        # After the minute window frees a slot, a request is accepted again.
        use_id, refused = await limiter.acquire("telegram:u1", limits, now=now + 61)
        assert use_id is not None and refused is None
        # The daily window still holds at its third use.
        use_id, refused = await limiter.acquire("telegram:u1", limits, now=now + 62)
        assert use_id is None
        assert refused is not None and refused[1] == (3600, 3)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_acquire_is_atomic_under_concurrency(tmp_path):
    db = await _db(tmp_path)
    try:
        limiter = RateLimiter(db)
        limits = ((60, 3),)
        results = await asyncio.gather(
            *(limiter.acquire("telegram:u1", limits) for _ in range(12))
        )
        allowed = [use_id for use_id, refused in results if refused is None]
        refused = [entry for entry in results if entry[0] is None]
        assert len(allowed) == 3
        assert len(refused) == 9
        assert len(await _usage_rows(db)) == 3
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_acquire_prunes_uses_older_than_longest_window(tmp_path):
    db = await _db(tmp_path)
    try:
        limiter = RateLimiter(db)
        now = 2_000_000.0
        async with db.write_transaction() as session:
            await session.execute(
                text(
                    "INSERT INTO permission_usage (account, used_at) "
                    "VALUES (:account, :used_at)"
                ),
                {"account": "telegram:old", "used_at": now - 31 * 24 * 3600},
            )
        use_id, refused = await limiter.acquire("telegram:u1", ((60, 1),), now=now)
        assert use_id is not None and refused is None
        rows = await _usage_rows(db)
        assert [account for account, _ in rows] == ["telegram:u1"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_refund_removes_a_recorded_use(tmp_path):
    db = await _db(tmp_path)
    try:
        limiter = RateLimiter(db)
        use_id, refused = await limiter.acquire("telegram:u1", ((60, 1),))
        assert use_id is not None and refused is None
        await limiter.refund(use_id)
        assert await _usage_rows(db) == []
        use_id, refused = await limiter.acquire("telegram:u1", ((60, 1),))
        assert use_id is not None and refused is None
    finally:
        await db.close()


def test_should_notify_once_per_refusal_period():
    limiter = RateLimiter(object())
    limit = (60, 2)
    assert limiter.should_notify("telegram:u1", limit, 10.0, now=100.0)
    assert not limiter.should_notify("telegram:u1", limit, 10.0, now=105.0)
    assert limiter.should_notify("telegram:u1", limit, 10.0, now=111.0)
    # A separate limit or account is tracked independently.
    assert limiter.should_notify("telegram:u1", (3600, 3), 10.0, now=105.0)
    assert limiter.should_notify("telegram:u2", limit, 10.0, now=105.0)


def test_format_helpers():
    assert format_duration(0) == "1 秒"
    assert format_duration(60) == "1 分钟"
    assert format_duration(3600) == "1 小时"
    assert format_duration(90000) == "1 天 1 小时"
    assert format_limit(60, 5) == "每 1 分钟 5 次"


def _event(sender_id: str = "u1", *, policy: PermissionPolicy | None = None):
    auth_context = AuthContext(
        subject=None,  # type: ignore[arg-type]
        source="im",
        config_id="default",
        authenticated=True,
        permission_policy=policy,
    )
    return SimpleNamespace(
        get_sender_id=lambda: sender_id,
        get_platform_id=lambda: "telegram",
        auth_context=auth_context,
    )


@pytest.mark.asyncio
async def test_check_rate_limit_refuses_and_notifies_once(tmp_path):
    db = await _db(tmp_path)
    try:
        limiter = RateLimiter(db)
        policy = PermissionPolicy(rule_id="limited", rate_limits=((60, 1),))
        event = _event(policy=policy)
        allowed, reply = await check_rate_limit(event, {}, limiter)
        assert allowed is True and reply == ""
        allowed, reply = await check_rate_limit(event, {}, limiter)
        assert allowed is False
        assert reply == DEFAULT_REPLY.format(wait="1 分钟", limit=format_limit(60, 1))
        allowed, reply = await check_rate_limit(event, {}, limiter)
        assert allowed is False and reply == ""
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_check_rate_limit_uses_custom_reply_and_skips_unlimited(tmp_path):
    db = await _db(tmp_path)
    try:
        limiter = RateLimiter(db)
        unlimited = _event(policy=PermissionPolicy(tools_deny=("shell",)))
        assert await check_rate_limit(unlimited, {}, limiter) == (True, "")

        custom = PermissionPolicy(
            rule_id="limited",
            rate_limits=((3600, 1),),
            rate_limit_reply="slow down: {wait} / {limit}",
        )
        event = _event(policy=custom)
        assert (await check_rate_limit(event, {}, limiter)) == (True, "")
        allowed, reply = await check_rate_limit(event, {}, limiter)
        assert allowed is False
        assert reply == f"slow down: {format_duration(3600)} / {format_limit(3600, 1)}"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_check_rate_limit_fails_closed_on_counter_failure():
    class BrokenLimiter:
        async def acquire(self, *args, **kwargs):
            raise RuntimeError("database unavailable")

    event = _event(policy=PermissionPolicy(rate_limits=((60, 1),)))
    assert await check_rate_limit(event, {}, BrokenLimiter()) == (
        False,
        UNAVAILABLE_REPLY,
    )


@pytest.mark.asyncio
async def test_check_rate_limit_fails_closed_without_limiter():
    limited = _event(policy=PermissionPolicy(rate_limits=((60, 1),)))
    assert await check_rate_limit(limited, {}, None) == (False, UNAVAILABLE_REPLY)

    unlimited = _event(policy=PermissionPolicy(tools_deny=("shell",)))
    assert await check_rate_limit(unlimited, {}, None) == (True, "")


def test_account_is_platform_and_sender_and_cron_events_are_not_counted():
    event = SimpleNamespace(
        get_sender_id=lambda: "u1", get_platform_id=lambda: "telegram"
    )
    assert account_of(event) == "telegram:u1"
    assert account_of(SimpleNamespace(get_sender_id=lambda: "")) == ""

    cron_event = CronMessageEvent(
        context=SimpleNamespace(send_message=None),
        session=MessageSession.from_str("telegram:FriendMessage:u1"),
        message="task",
    )
    assert is_counted(cron_event) is False
    assert is_counted(event) is True


@pytest.mark.asyncio
async def test_database_migration_records_permission_usage(tmp_path):
    db = await _db(tmp_path)
    try:
        async with db.engine.connect() as conn:
            rows = await conn.exec_driver_sql(
                "SELECT revision FROM _schema_migrations WHERE store = 'main' "
                "ORDER BY revision"
            )
            revisions = [row[0] for row in rows.fetchall()]
            table = await conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name = 'permission_usage'"
            )
            assert table.scalar_one() == "permission_usage"
        assert 8 in revisions
    finally:
        await db.close()
