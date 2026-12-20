import asyncio
import os
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from astrbot.core.db.po import PlatformStat
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.utils.metrics import MetricsRuntime
from astrbot.dashboard.services import stat_service
from astrbot.dashboard.services.stat_service import StatService


@pytest.mark.asyncio
async def test_sqlite_get_platform_stats_returns_platform_stat_rows(temp_db):
    await temp_db.insert_platform_stats(
        "qq-main",
        "onebot",
        count=2,
        timestamp=datetime(2026, 6, 30, 1, 0, 0),
    )

    rows = await temp_db.get_platform_stats(offset_sec=10 * 365 * 24 * 3600)

    assert len(rows) == 1
    assert isinstance(rows[0], PlatformStat)
    assert rows[0].platform_id == "qq-main"
    assert rows[0].platform_type == "onebot"
    assert rows[0].count == 2


@pytest.mark.asyncio
async def test_stat_service_get_stat_accepts_unix_second_timestamps(
    astrbot_config,
    monkeypatch: pytest.MonkeyPatch,
):
    timestamp = int(time.time()) - 120
    db_helper = SimpleNamespace(
        get_platform_stats=lambda _offset_sec: None,
    )

    async def _get_platform_stats(_offset_sec: int):
        return [
            SimpleNamespace(
                platform_id="qq-main",
                platform_type="onebot",
                count=4,
                timestamp=timestamp,
            )
        ]

    db_helper.get_platform_stats = _get_platform_stats

    class _ScalarResult:
        def scalar_one(self):
            return 4

    class _Session:
        async def execute(self, _query):
            return _ScalarResult()

    @asynccontextmanager
    async def _get_db():
        yield _Session()

    db_helper.get_db = _get_db
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.Process",
        lambda: SimpleNamespace(
            cpu_percent=lambda interval=0.5: 25.0,
            memory_info=lambda: SimpleNamespace(rss=256 << 20),
        ),
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.cpu_count",
        lambda: 2,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.virtual_memory",
        lambda: SimpleNamespace(total=1024 << 20),
    )

    service = StatService(
        db_helper,
        SimpleNamespace(),
        astrbot_config,
        demo_mode=False,
        start_time=timestamp - 3600,
        html_renderer=SimpleNamespace(get_runtime_stats=lambda: {}),
        plugin_catalog=SimpleNamespace(all=lambda: ()),
        platform_manager=SimpleNamespace(get_platform_count=lambda: 1),
    )

    data = await service.get_stat(
        offset_sec=3600, sections="messages,process,instances"
    )

    assert data["message_count"] == 4
    assert data["platform"] == [
        {
            "name": "qq-main",
            "platform_type": "onebot",
            "count": 4,
            "timestamp": timestamp,
        }
    ]
    assert data["cpu_percent"] == 12.5
    assert set(data) == {
        "platform",
        "message_count",
        "message_time_series",
        "cpu_percent",
        "memory",
        "running",
        "start_time",
        "thread_count",
        "platform_count",
        "plugin_count",
        "plugins",
    }


@pytest.mark.asyncio
async def test_stat_service_get_stat_message_count_includes_history_outside_window(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    now = datetime.now()
    await temp_db.insert_platform_stats(
        "qq-main", "onebot", count=3, timestamp=now - timedelta(hours=1)
    )
    await temp_db.insert_platform_stats(
        "qq-main", "onebot", count=5, timestamp=now - timedelta(days=2)
    )

    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.Process",
        lambda: SimpleNamespace(
            cpu_percent=lambda interval=0.5: 0.0,
            memory_info=lambda: SimpleNamespace(rss=256 << 20),
        ),
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.cpu_count",
        lambda: 1,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.cpu_percent",
        lambda interval=0.1: 0.0,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.virtual_memory",
        lambda: SimpleNamespace(
            total=1024 << 20,
            available=512 << 20,
            percent=50.0,
        ),
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.disk_usage",
        lambda _path: SimpleNamespace(used=100, total=200, percent=50.0),
    )
    monkeypatch.setattr(stat_service, "get_astrbot_data_path", lambda: str(tmp_path))

    service = StatService(
        temp_db,
        SimpleNamespace(),
        {},
        demo_mode=False,
        start_time=int(time.time()) - 3600,
        html_renderer=SimpleNamespace(get_runtime_stats=lambda: {}),
        plugin_catalog=SimpleNamespace(all=lambda: ()),
        platform_manager=SimpleNamespace(get_platform_count=lambda: 1),
    )

    data = await service.get_stat(offset_sec=86400)

    assert data["message_count"] == 8
    assert len(data["platform"]) == 1
    assert data["platform"][0]["name"] == "qq-main"
    assert data["platform"][0]["count"] == 3
    assert set(data["daily_usage"]) == {"today", "yesterday"}
    assert set(data["system"]) == {"uptime_seconds", "cpu_percent", "memory", "disk"}
    assert data["system"]["disk"] == {"used": 100, "total": 200, "percent": 50.0}


@pytest.mark.asyncio
async def test_platform_ranking_uses_the_instance_id_recorded_by_message_events(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
):
    """Keep same-type instances separate and preserve existing type-level totals."""
    monkeypatch.setenv("ASTRBOT_TEST_MODE", "false")
    metrics = MetricsRuntime(temp_db)
    await temp_db.insert_platform_stats("minecraft", "unknown", 4)

    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.sender = MessageMember(user_id="sender")
    message.message = []
    for adapter_id in ("minecraft-bot", "minecraft-backup", "minecraft-bot"):
        event = AstrMessageEvent(
            message_str="Hello",
            message_obj=message,
            platform_meta=PlatformMetadata("minecraft", "Minecraft", adapter_id),
            session_id="session",
        )
        event.bind_metrics(metrics)
        await event.send(MessageChain().message("Reply"))
        pending = set(event._background_tasks)
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), timeout=2)

    result = await StatService(
        temp_db,
        SimpleNamespace(),
        {},
        demo_mode=False,
        start_time=int(time.time()) - 3600,
        html_renderer=SimpleNamespace(get_runtime_stats=lambda: {}),
        plugin_catalog=SimpleNamespace(all=lambda: ()),
        platform_manager=SimpleNamespace(get_platform_count=lambda: 1),
    ).get_stat(86400, sections="messages")

    assert result["message_count"] == 7
    assert {
        entry["name"]: (entry["platform_type"], entry["count"])
        for entry in result["platform"]
    } == {
        "minecraft": ("unknown", 4),
        "minecraft-bot": ("minecraft", 2),
        "minecraft-backup": ("minecraft", 1),
    }


@pytest.mark.asyncio
async def test_platform_type_uses_last_row_for_same_timestamp_instance(temp_db):
    timestamp = datetime.now(UTC)
    await temp_db.insert_platform_stats(
        "minecraft-bot",
        "legacy",
        count=1,
        timestamp=timestamp,
    )
    await temp_db.insert_platform_stats(
        "minecraft-bot",
        "minecraft",
        count=2,
        timestamp=timestamp,
    )

    rows = await temp_db.get_platform_stats(offset_sec=86400)
    assert [(row.platform_type, row.count) for row in rows] == [
        ("legacy", 1),
        ("minecraft", 2),
    ]
    assert rows[0].id < rows[1].id

    result = await StatService(
        temp_db,
        SimpleNamespace(),
        {},
        demo_mode=False,
        start_time=int(time.time()) - 3600,
        html_renderer=SimpleNamespace(get_runtime_stats=lambda: {}),
        plugin_catalog=SimpleNamespace(all=lambda: ()),
        platform_manager=SimpleNamespace(get_platform_count=lambda: 1),
    ).get_stat(86400, sections="messages")

    assert result["platform"] == [
        {
            "name": "minecraft-bot",
            "platform_type": "minecraft",
            "count": 3,
            "timestamp": int(rows[1].timestamp.replace(tzinfo=UTC).timestamp()),
        }
    ]


@pytest.mark.asyncio
async def test_stat_service_get_stat_selects_daily_usage_and_system_sections(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_utc = today.astimezone(UTC).replace(tzinfo=None)
    await temp_db.insert_platform_stats(
        "qq-main",
        "onebot",
        count=3,
        timestamp=today_utc + timedelta(minutes=30),
    )
    await temp_db.insert_platform_stats(
        "qq-main",
        "onebot",
        count=5,
        timestamp=today_utc - timedelta(days=1) + timedelta(minutes=30),
    )
    await temp_db.insert_provider_stat(
        umo="qq:GroupMessage:session-a",
        provider_id="provider-1",
        stats={"token_usage": {"input_other": 10, "input_cached": 5, "output": 2}},
    )
    await temp_db.insert_provider_stat(
        umo="qq:GroupMessage:session-b",
        provider_id="provider-1",
        stats={"token_usage": {"input_other": 1, "input_cached": 0, "output": 2}},
    )

    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.cpu_percent",
        lambda interval=0.1: 12.5,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.virtual_memory",
        lambda: SimpleNamespace(
            total=2048 << 20,
            available=1536 << 20,
            percent=25.0,
        ),
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.disk_usage",
        lambda _path: SimpleNamespace(used=150, total=300, percent=50.0),
    )
    monkeypatch.setattr(stat_service, "get_astrbot_data_path", lambda: str(tmp_path))

    service = StatService(
        temp_db,
        SimpleNamespace(),
        {},
        demo_mode=False,
        start_time=int(time.time()) - 90,
        html_renderer=SimpleNamespace(get_runtime_stats=lambda: {}),
        plugin_catalog=SimpleNamespace(all=lambda: ()),
        platform_manager=SimpleNamespace(get_platform_count=lambda: 1),
    )

    data = await service.get_stat(offset_sec=3600, sections="daily_usage, system")

    assert set(data) == {"daily_usage", "system"}
    assert data["daily_usage"]["today"] == {
        "tokens": 20,
        "messages": 3,
        "active_sessions": 2,
    }
    assert data["daily_usage"]["yesterday"] == {
        "tokens": 0,
        "messages": 5,
        "active_sessions": 0,
    }
    assert data["system"] == {
        "uptime_seconds": data["system"]["uptime_seconds"],
        "cpu_percent": 12.5,
        "memory": {
            "used": 512 << 20,
            "total": 2048 << 20,
            "percent": 25.0,
        },
        "disk": {"used": 150, "total": 300, "percent": 50.0},
    }
    assert data["system"]["uptime_seconds"] >= 90


@pytest.mark.asyncio
async def test_stat_service_get_stat_reuses_runtime_snapshot_for_process_and_system(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.Process",
        lambda: SimpleNamespace(
            cpu_percent=lambda interval=0.5: 0.0,
            memory_info=lambda: SimpleNamespace(rss=128 << 20),
        ),
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.cpu_count",
        lambda: 1,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.cpu_percent",
        lambda interval=0.1: 10.0,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.virtual_memory",
        lambda: SimpleNamespace(
            total=1024 << 20,
            available=256 << 20,
            percent=75.0,
        ),
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.disk_usage",
        lambda _path: SimpleNamespace(used=10, total=20, percent=50.0),
    )
    monkeypatch.setattr(stat_service, "get_astrbot_data_path", lambda: str(tmp_path))

    ticks = iter([1000, 1001, 1002])
    monkeypatch.setattr(
        stat_service,
        "time",
        SimpleNamespace(time=lambda: next(ticks)),
    )

    service = StatService(
        temp_db,
        SimpleNamespace(),
        {},
        demo_mode=False,
        start_time=900,
        html_renderer=SimpleNamespace(get_runtime_stats=lambda: {}),
        plugin_catalog=SimpleNamespace(all=lambda: ()),
        platform_manager=SimpleNamespace(get_platform_count=lambda: 1),
    )

    data = await service.get_stat(offset_sec=3600, sections="process,system")

    assert set(data) == {
        "running",
        "start_time",
        "cpu_percent",
        "memory",
        "thread_count",
        "system",
    }
    assert data["system"]["uptime_seconds"] == 100
    assert data["running"] == service.get_running_time_components(
        data["system"]["uptime_seconds"]
    )


@pytest.mark.asyncio
async def test_stat_service_get_stat_reports_unavailable_disk(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.cpu_percent",
        lambda interval=0.1: 0.0,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.virtual_memory",
        lambda: SimpleNamespace(
            total=1024 << 20,
            available=512 << 20,
            percent=50.0,
        ),
    )

    def _raise_disk(_path):
        raise OSError("disk unavailable")

    monkeypatch.setattr(
        "astrbot.dashboard.services.stat_service.psutil.disk_usage",
        _raise_disk,
    )
    monkeypatch.setattr(stat_service, "get_astrbot_data_path", lambda: str(tmp_path))

    service = StatService(
        temp_db,
        SimpleNamespace(),
        {},
        demo_mode=False,
        start_time=int(time.time()),
        html_renderer=SimpleNamespace(get_runtime_stats=lambda: {}),
        plugin_catalog=SimpleNamespace(all=lambda: ()),
        platform_manager=SimpleNamespace(get_platform_count=lambda: 1),
    )

    data = await service.get_stat(offset_sec=3600, sections="system")

    assert data["system"]["disk"] is None


@pytest.mark.parametrize("sections", ["unknown", "", "messages,unknown"])
@pytest.mark.asyncio
async def test_stat_service_get_stat_rejects_invalid_sections(sections: str):
    service = object.__new__(StatService)

    with pytest.raises(stat_service.StatServiceError, match="sections must be"):
        await service.get_stat(offset_sec=3600, sections=sections)


def test_stat_service_get_first_notice_uses_only_supported_locales(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "FIRST_NOTICE.md").write_text("Chinese notice", encoding="utf-8")
    (tmp_path / "FIRST_NOTICE.en-US.md").write_text("English notice", encoding="utf-8")
    monkeypatch.setattr(stat_service, "get_astrbot_path", lambda: str(tmp_path))

    service = object.__new__(StatService)

    assert service.get_first_notice("zh-CN") == {"content": "Chinese notice"}
    assert service.get_first_notice("en-US") == {"content": "English notice"}
    assert service.get_first_notice(None) == {"content": "Chinese notice"}


@pytest.mark.asyncio
async def test_stat_service_get_version_reads_served_dashboard_folder(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """The authenticated version endpoint reports the served WebUI version."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "assets" / "version").write_text("9.9.9", encoding="utf-8")

    monkeypatch.setattr(
        stat_service, "is_password_storage_upgraded", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(StatService, "is_default_cred", AsyncMock(return_value=False))
    fallback = AsyncMock(return_value="0.0.1")
    monkeypatch.setattr(stat_service, "get_dashboard_version", fallback)

    service = StatService(
        SimpleNamespace(),
        SimpleNamespace(),
        {"dashboard": {"username": "astrbot"}},
        demo_mode=False,
        start_time=0,
        html_renderer=SimpleNamespace(get_runtime_stats=lambda: {}),
        plugin_catalog=SimpleNamespace(all=lambda: ()),
        platform_manager=SimpleNamespace(get_platform_count=lambda: 1),
        dashboard_static_folder=str(dist),
    )

    assert (await service.get_version())["dashboard_version"] == "9.9.9"
    fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_stat_service_public_versions_prefers_served_folder(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """The public version endpoint uses the served dist and falls back when absent."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "assets" / "version").write_text("8.8.8", encoding="utf-8")

    monkeypatch.setattr(stat_service, "get_astrbot_path", lambda: str(tmp_path))
    fallback = AsyncMock(return_value="0.0.1")
    monkeypatch.setattr(stat_service, "get_dashboard_version", fallback)

    service = object.__new__(StatService)
    service.dashboard_static_folder = None

    served = await service.get_public_versions(str(dist))
    assert served["webui_version"] == "8.8.8"
    fallback.assert_not_awaited()

    resolved = await service.get_public_versions()
    assert resolved["webui_version"] == "0.0.1"
    fallback.assert_awaited_once()


def test_running_time_components_and_timestamp_coercion():
    assert StatService.get_running_time_components(3661) == {
        "hours": 1,
        "minutes": 1,
        "seconds": 1,
    }
    naive = datetime(2026, 1, 2, 3, 4, 5)
    aware = StatService._ensure_aware_utc(naive)
    assert aware.tzinfo is not None
    already = StatService._ensure_aware_utc(aware)
    assert already.tzinfo is not None
    from_seconds = StatService._coerce_platform_stat_timestamp(1_700_000_000)
    assert from_seconds.tzinfo is not None
    from_ms = StatService._coerce_platform_stat_timestamp(1_700_000_000_000)
    assert from_ms.year >= 2023
    from_numeric_str = StatService._coerce_platform_stat_timestamp("1700000000")
    assert from_numeric_str.tzinfo is not None
    from_iso = StatService._coerce_platform_stat_timestamp("2026-01-02T03:04:05Z")
    assert from_iso.year == 2026
    with pytest.raises(ValueError):
        StatService._coerce_platform_stat_timestamp("   ")
    with pytest.raises(TypeError):
        StatService._coerce_platform_stat_timestamp(None)


@pytest.mark.asyncio
async def test_stat_service_start_time_changelog_and_restart(tmp_path, monkeypatch):
    core = SimpleNamespace(restart=lambda: None)
    service = StatService(
        SimpleNamespace(),
        core,
        {"dashboard": {"username": "astrbot"}},
        demo_mode=True,
        start_time=123,
        html_renderer=SimpleNamespace(
            get_runtime_stats=lambda: {"renders": 1},
        ),
        plugin_catalog=SimpleNamespace(all=lambda: ()),
        platform_manager=SimpleNamespace(get_platform_count=lambda: 0),
    )
    assert service.get_start_time() == {"start_time": 123}
    assert service.get_t2i_runtime_stats() == {"renders": 1}

    with pytest.raises(stat_service.StatServiceError):
        await service.restart_core()

    monkeypatch.setattr(stat_service, "get_astrbot_path", lambda: str(tmp_path))
    with pytest.raises(stat_service.StatServiceError, match="required"):
        service.get_changelog(None)
    with pytest.raises(stat_service.StatServiceError, match="Invalid"):
        service.get_changelog("../etc/passwd")
    with pytest.raises(stat_service.StatServiceError, match="not found"):
        service.get_changelog("9.9.9")
    changelogs = tmp_path / "changelogs"
    changelogs.mkdir()
    (changelogs / "v1.2.3.md").write_text("notes", encoding="utf-8")
    (changelogs / "readme.txt").write_text("skip", encoding="utf-8")
    assert service.get_changelog("v1.2.3")["content"] == "notes"
    assert "1.2.3" in service.list_changelog_versions()["versions"]
    assert service.get_first_notice("zh-CN") == {"content": None}


@pytest.mark.asyncio
async def test_provider_token_ranking_includes_umo_display_names(temp_db):
    aliased_umo = "qq:GroupMessage:group-1"
    raw_umo = "webchat:FriendMessage:session-2"
    await temp_db.insert_provider_stat(
        umo=aliased_umo,
        provider_id="provider-1",
        status="aborted",
        stats={
            "token_usage": {"input_other": 3, "input_cached": 4, "output": 5},
            "start_time": 100,
            "end_time": 102,
            "time_to_first_token": 0.25,
        },
    )
    await temp_db.insert_provider_stat(
        umo=raw_umo,
        provider_id="provider-1",
        status="error",
        stats={
            "token_usage": {"input_other": 1, "input_cached": 1, "output": 1},
            "start_time": 100,
            "end_time": 104,
        },
    )
    await temp_db.upsert_umo_alias(
        umo=aliased_umo,
        creator_sender_id="creator-1",
        auto_name="研发群",
        user_alias="产品讨论群",
    )

    service = StatService(
        temp_db,
        SimpleNamespace(),
        {
            "platform": [{"id": "qq", "type": "qq_official"}],
            "dashboard": {"username": "astrbot"},
        },
        demo_mode=False,
        start_time=int(time.time()) - 3600,
        html_renderer=SimpleNamespace(get_runtime_stats=lambda: {}),
        plugin_catalog=SimpleNamespace(all=lambda: ()),
        platform_manager=SimpleNamespace(get_platform_count=lambda: 1),
    )
    result = await service.get_provider_token_stats(1)

    assert result["range_total_calls"] == 2
    assert result["range_success_rate"] == 0.5
    assert result["range_avg_ttft_ms"] == 250
    assert result["range_avg_duration_ms"] == 3000
    assert result["range_avg_tpm"] == 60
    assert result["range_by_umo"] == [
        {
            "umo": aliased_umo,
            "display_name": "产品讨论群",
            "platform_type": "qq_official",
            "tokens": 12,
        },
        {
            "umo": raw_umo,
            "display_name": raw_umo,
            "platform_type": "webchat",
            "tokens": 3,
        },
    ]


_PYPI_INDEX_HTML = """
<html><body>
<a href='../../packages/pip-24.0-py3-none-any.whl#sha256=aa'>pip-24.0</a>
<A HREF="../../packages/pip-25.2-py3-none-any.whl#sha256=bb">pip-25.2</A>
<a href="../../packages/pip-25.2.tar.gz">sdist</a>
</body></html>
"""


@pytest.mark.asyncio
async def test_pypi_index_connection_probes_with_policy_and_pip_headers(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: dict[str, object] = {}

    async def fake_fetch_text(url, policy, **kwargs):
        calls["url"] = url
        calls["policy"] = policy
        calls["headers"] = kwargs.get("request_headers")
        return 200, "<html></html>", {}

    monkeypatch.setattr(stat_service, "fetch_text", fake_fetch_text)
    service = object.__new__(StatService)

    result = await service.test_pypi_index_connection("https://mirror.example/simple/")

    assert calls["url"] == "https://mirror.example/simple/"
    assert calls["policy"] is stat_service.PYPI_INDEX_PROBE
    headers = calls["headers"]
    assert isinstance(headers, dict)
    assert str(headers["User-Agent"]).startswith("pip/")
    assert headers["Accept"].startswith("text/html")
    assert result["latency"] >= 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "index_url",
    ["", "   ", "ftp://mirror.example/simple", "mirror.example/simple"],
)
async def test_pypi_index_endpoints_reject_invalid_urls(index_url: str):
    service = object.__new__(StatService)

    with pytest.raises(stat_service.StatServiceError):
        await service.test_pypi_index_connection(index_url)
    with pytest.raises(stat_service.StatServiceError):
        await service.measure_pypi_index_speed(index_url)


@pytest.mark.asyncio
async def test_pypi_index_connection_maps_status_and_outbound_failures(
    monkeypatch: pytest.MonkeyPatch,
):
    service = object.__new__(StatService)

    async def status_503(url, policy, **kwargs):
        del url, policy, kwargs
        return 503, "", {}

    monkeypatch.setattr(stat_service, "fetch_text", status_503)
    with pytest.raises(stat_service.StatServiceError) as status_error:
        await service.test_pypi_index_connection("https://mirror.example/simple")
    assert "503" in str(status_error.value)

    async def blocked(url, policy, **kwargs):
        del url, policy, kwargs
        raise stat_service.OutboundRequestError("private address")

    monkeypatch.setattr(stat_service, "fetch_text", blocked)
    with pytest.raises(stat_service.StatServiceError):
        await service.test_pypi_index_connection("https://mirror.example/simple")


@pytest.mark.asyncio
async def test_pypi_index_speed_downloads_newest_wheel_and_cleans_up(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict[str, object] = {}

    async def fake_fetch_text(url, policy, **kwargs):
        del policy, kwargs
        captured["page_url"] = url
        return 200, _PYPI_INDEX_HTML, {}

    async def fake_download(url, path, policy, **kwargs):
        del policy
        captured["wheel_url"] = url
        captured["headers"] = kwargs.get("request_headers")
        tmp_file = Path(path)
        captured["path"] = tmp_file
        tmp_file.write_bytes(b"x" * (2 << 20))

    monkeypatch.setattr(stat_service, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(stat_service, "download_to_path", fake_download)
    monkeypatch.setattr(stat_service, "get_astrbot_temp_path", lambda: str(tmp_path))
    service = object.__new__(StatService)

    result = await service.measure_pypi_index_speed("https://mirror.example/simple/")

    assert captured["page_url"] == "https://mirror.example/simple/pip/"
    # The #sha256 fragment is stripped and the newest release wins.
    assert (
        captured["wheel_url"]
        == "https://mirror.example/packages/pip-25.2-py3-none-any.whl"
    )
    headers = captured["headers"]
    assert isinstance(headers, dict)
    assert str(headers["User-Agent"]).startswith("pip/")
    assert result["bytes"] == 2 << 20
    assert result["speed"] > 0
    assert result["duration"] >= 0
    # The sampled wheel never stays on disk.
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_pypi_index_speed_rejects_page_without_a_pip_wheel(
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_fetch_text(url, policy, **kwargs):
        del url, policy, kwargs
        return 200, "<html><a href='other-1.0-py3-none-any.whl'>x</a></html>", {}

    monkeypatch.setattr(stat_service, "fetch_text", fake_fetch_text)
    service = object.__new__(StatService)

    with pytest.raises(stat_service.StatServiceError):
        await service.measure_pypi_index_speed("https://mirror.example/simple")


@pytest.mark.asyncio
async def test_pypi_index_speed_removes_the_sample_when_the_download_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_fetch_text(url, policy, **kwargs):
        del url, policy, kwargs
        return 200, _PYPI_INDEX_HTML, {}

    async def failing_download(url, path, policy, **kwargs):
        del url, policy, kwargs
        target = Path(path)
        target.write_bytes(b"partial")
        raise stat_service.OutboundRequestError("download failed")

    monkeypatch.setattr(stat_service, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(stat_service, "download_to_path", failing_download)
    monkeypatch.setattr(stat_service, "get_astrbot_temp_path", lambda: str(tmp_path))
    service = object.__new__(StatService)

    with pytest.raises(stat_service.StatServiceError):
        await service.measure_pypi_index_speed("https://mirror.example/simple")

    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def kolkata_timezone():
    if not hasattr(time, "tzset"):
        pytest.skip("tzset is unavailable on this platform")
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Kolkata"
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


@pytest.mark.asyncio
async def test_daily_usage_attributes_post_midnight_message_in_fractional_timezone(
    temp_db,
    kolkata_timezone,
    monkeypatch: pytest.MonkeyPatch,
):
    # 00:15 local in Asia/Kolkata is 18:45 UTC on the previous UTC day.
    await temp_db.insert_platform_stats(
        "qq-main",
        "onebot",
        count=2,
        timestamp=datetime(2026, 6, 30, 0, 15, tzinfo=ZoneInfo("Asia/Kolkata")),
    )

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = datetime(2026, 6, 30, 0, 15)
            return fixed if tz is None else fixed.replace(tzinfo=tz)

    monkeypatch.setattr(stat_service, "datetime", _FixedDateTime)
    service = StatService(
        temp_db,
        SimpleNamespace(),
        {},
        demo_mode=False,
        start_time=int(time.time()) - 90,
        html_renderer=SimpleNamespace(get_runtime_stats=lambda: {}),
        plugin_catalog=SimpleNamespace(all=lambda: ()),
        platform_manager=SimpleNamespace(get_platform_count=lambda: 1),
    )

    data = await service.get_stat(offset_sec=3600, sections="daily_usage")

    assert data["daily_usage"]["today"]["messages"] == 2
    assert data["daily_usage"]["yesterday"]["messages"] == 0
