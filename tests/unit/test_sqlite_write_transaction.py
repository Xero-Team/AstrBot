"""Regression tests for SQLite write serialization and bounded lock retries."""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.orm import Session
from sqlmodel import select

from astrbot.core.db import sqlite
from astrbot.core.db.po import PlatformMessageHistory, PlatformStat, UmoAlias
from astrbot.core.db.sqlite import SQLiteDatabase

pytestmark = pytest.mark.asyncio


class _ObservedLock(asyncio.Lock):
    def __init__(self):
        super().__init__()
        self.waiters: asyncio.Queue[None] = asyncio.Queue()

    async def acquire(self):
        if self.locked():
            self.waiters.put_nowait(None)
        return await super().acquire()


async def test_local_writers_serialize_and_allow_concurrent_reads(
    temp_db: SQLiteDatabase,
):
    await temp_db.initialize()
    lock = temp_db._write_lock = _ObservedLock()
    engine = temp_db.engine.sync_engine
    checked_out = {"count": 0}

    @event.listens_for(engine, "checkout")
    def _count_checkout(*_args):
        checked_out["count"] += 1

    @event.listens_for(engine, "checkin")
    def _count_checkin(*_args):
        checked_out["count"] -= 1

    @event.listens_for(engine, "handle_error")
    def reject_contention(context):
        code = getattr(context.original_exception, "sqlite_errorcode", 0)
        if (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            pytest.fail("Local writers contended in SQLite")

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with temp_db.write_transaction():
            tasks.create_task(temp_db.insert_platform_stats("bot", "test", count=7))
            tasks.create_task(
                temp_db.insert_platform_message_history(
                    "bot", "owner", {"type": "user"}
                )
            )
            tasks.create_task(temp_db.upsert_umo_alias("owner", "sender", "auto", None))
            cancelled = asyncio.create_task(temp_db.insert_platform_stats("bot", "x"))
            for _ in range(4):
                await lock.waiters.get()
            assert checked_out["count"] == 1
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            assert lock.locked()
            async with temp_db.get_db() as session:
                assert await session.scalar(select(PlatformStat)) is None

    assert checked_out["count"] == 0
    async with temp_db.get_db() as session:
        assert (await session.scalars(select(PlatformStat))).one().count == 7
        assert (
            await session.scalars(select(PlatformMessageHistory))
        ).one().user_id == "owner"
        assert (await session.scalars(select(UmoAlias))).one().umo == "owner"


async def test_external_busy_retries_and_times_out_cleanly(
    temp_db: SQLiteDatabase, monkeypatch
):
    await temp_db.initialize()
    engine = temp_db.engine.sync_engine
    busy = []

    with closing(sqlite3.connect(Path(temp_db.db_path), timeout=0)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")

        @event.listens_for(engine, "handle_error")
        def on_error(context):
            if context.statement == "BEGIN IMMEDIATE":
                busy.append(context.original_exception.sqlite_errorcode)
                blocker.rollback()

        async with asyncio.timeout(10):
            await temp_db.insert_platform_stats("bot", "test", count=7)
            blocker.execute("BEGIN IMMEDIATE")
            await temp_db.upsert_umo_alias("owner", "sender", "auto", None)
            event.remove(engine, "handle_error", on_error)
            assert busy == [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_BUSY]

            blocker.execute("BEGIN IMMEDIATE")
            monkeypatch.setattr(sqlite, "SQLITE_WRITE_TIMEOUT", 0.2)
            with pytest.raises(SQLAlchemyTimeoutError) as timeout:
                async with temp_db.write_transaction():
                    pytest.fail("Write body ran without a reservation")
            assert isinstance(timeout.value.__cause__, OperationalError)
            assert (
                getattr(timeout.value.__cause__.orig, "sqlite_errorcode")
                == sqlite3.SQLITE_BUSY
            )
            with pytest.raises(SQLAlchemyTimeoutError):
                await temp_db.insert_platform_message_history(
                    "bot", "owner", {"type": "user"}
                )
            assert not temp_db._write_lock.locked()
            blocker.rollback()

    async with temp_db.get_db() as session:
        assert await session.scalar(text("PRAGMA busy_timeout")) == 30_000
        assert (await session.scalars(select(PlatformStat))).one().count == 7


@pytest.mark.parametrize("failure", ["deferred_constraint", "after_commit"])
async def test_commit_failure_does_not_replay_transaction(
    temp_db: SQLiteDatabase, failure
):
    await temp_db.initialize()
    if failure == "deferred_constraint":
        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            async with temp_db.write_transaction() as session:
                await session.execute(text("PRAGMA defer_foreign_keys=ON"))
                await session.execute(
                    text(
                        "INSERT INTO session_project_relations "
                        "(session_id, project_id, created_at, updated_at) "
                        "VALUES ('missing-session', 'missing-project', "
                        "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                    )
                )
        await temp_db.insert_platform_stats("bot", "test")
    else:

        def fail_after_commit(_session):
            err = sqlite3.OperationalError("Lost commit acknowledgement")
            err.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise OperationalError("COMMIT", None, err)

        event.listen(Session, "after_commit", fail_after_commit, once=True)
        try:
            with pytest.raises(OperationalError, match="Lost commit acknowledgement"):
                await temp_db.insert_platform_stats("bot", "test")
        finally:
            event.remove(Session, "after_commit", fail_after_commit)

    async with temp_db.get_db() as session:
        assert (await session.scalars(select(PlatformStat))).one().count == 1
