from datetime import UTC, datetime, timedelta

import pytest

import astrbot.core.db.stores.statistics as statistics_store
from astrbot.core.db.po import ProviderStat
from astrbot.core.db.sqlite import SQLiteDatabase


@pytest.mark.asyncio
@pytest.mark.parametrize("minute", [5, 45], ids=["past-boundary", "before-boundary"])
async def test_platform_stats_upsert_count_and_time_window_ordering(
    temp_db: SQLiteDatabase,
    monkeypatch: pytest.MonkeyPatch,
    minute: int,
):
    fixed_now = datetime(2026, 12, 16, 2, minute, tzinfo=UTC)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(statistics_store, "datetime", _FixedDateTime)
    older_hour = statistics_store.utc_local_hour_bucket(fixed_now - timedelta(hours=2))
    newer_hour = statistics_store.utc_local_hour_bucket(fixed_now - timedelta(hours=1))

    await temp_db.insert_platform_stats(
        "telegram",
        "bot",
        count=2,
        timestamp=older_hour,
    )
    await temp_db.insert_platform_stats(
        "telegram",
        "bot",
        count=3,
        timestamp=older_hour,
    )
    await temp_db.insert_platform_stats(
        "discord",
        "bot",
        count=1,
        timestamp=newer_hour,
    )

    rows = await temp_db.get_platform_stats(offset_sec=3 * 3600)
    recent_rows = await temp_db.get_platform_stats(offset_sec=30 * 60)

    assert await temp_db.count_platform_stats() == 2
    assert [(row.platform_id, row.count) for row in rows] == [
        ("telegram", 5),
        ("discord", 1),
    ]
    assert recent_rows == []


@pytest.mark.asyncio
async def test_insert_provider_stat_normalizes_defaults_and_persists_numbers(
    temp_db: SQLiteDatabase,
):
    record = await temp_db.insert_provider_stat(
        umo="webchat:FriendMessage:session-1",
        provider_id="provider-a",
        provider_model=None,
        conversation_id=None,
        stats={
            "token_usage": {
                "input_other": "4",
                "input_cached": None,
                "output": 2.7,
            },
            "start_time": "1.5",
            "end_time": None,
            "time_to_first_token": "0.25",
        },
    )

    async with temp_db.get_db() as session:
        stored = await session.get(ProviderStat, record.id)

    assert stored is not None
    assert stored.umo == "webchat:FriendMessage:session-1"
    assert stored.provider_id == "provider-a"
    assert stored.provider_model is None
    assert stored.status == "completed"
    assert stored.agent_type == "internal"
    assert stored.token_input_other == 4
    assert stored.token_input_cached == 0
    assert stored.token_output == 2
    assert stored.start_time == 1.5
    assert stored.end_time == 0.0
    assert stored.time_to_first_token == 0.25


@pytest.mark.asyncio
async def test_platform_stats_default_timestamp_is_local_hour_bucket_in_utc(
    temp_db: SQLiteDatabase,
):
    await temp_db.insert_platform_stats("slack", "bot", count=1)

    rows = await temp_db.get_platform_stats(offset_sec=10 * 365 * 24 * 3600)

    assert len(rows) == 1
    stored = rows[0].timestamp
    local_stored = stored.replace(tzinfo=UTC).astimezone()
    assert local_stored.minute == 0
    assert local_stored.second == 0
    assert local_stored.microsecond == 0
    age = datetime.now(UTC).replace(tzinfo=None) - stored
    assert timedelta(0) <= age < timedelta(hours=1, minutes=1)
