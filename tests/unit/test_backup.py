"""备份功能单元测试"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import threading
import warnings
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlmodel import SQLModel, select

from astrbot.core.auth.registry import dashboard_api_capability_specs
from astrbot.core.backup import (
    BACKUP_MANIFEST_VERSION,
    KB_METADATA_MODELS,
    MAIN_DB_MODELS,
    ImportPreCheckResult,
)
from astrbot.core.backup._importer_platform_stats import (
    PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT,
)
from astrbot.core.backup.constants import EXCLUDED_MAIN_DB_MODELS
from astrbot.core.backup.exporter import AstrBotExporter
from astrbot.core.backup.importer import (
    AstrBotImporter,
    DatabaseClearError,
    ImportResult,
    _get_major_version,
)
from astrbot.core.config.default import VERSION
from astrbot.core.db import po
from astrbot.core.db.po import (
    ApiKey,
    AuthCapability,
    ConversationV2,
    DashboardAccount,
    DashboardTrustedDevice,
    ProviderStat,
    UmoAlias,
    UmoSender,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform import button_interaction
from astrbot.dashboard.api.backups import list_backups
from astrbot.dashboard.services.backup_service import (
    BackupService,
    generate_unique_filename,
    secure_filename,
)
from astrbot.utils.version_comparator import VersionComparator


@pytest.fixture
def temp_backup_dir(tmp_path):
    """创建临时备份目录"""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    return backup_dir


@pytest.fixture
def temp_data_dir(tmp_path):
    """创建临时数据目录"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    # 创建配置文件
    config_path = data_dir / "cmd_config.json"
    config_path.write_text(json.dumps({"test": "config"}))

    # 创建附件目录
    attachments_dir = data_dir / "attachments"
    attachments_dir.mkdir()

    return data_dir


@pytest.fixture
def mock_main_db():
    """创建模拟的主数据库"""
    db = MagicMock()

    # 模拟异步上下文管理器
    session = AsyncMock()
    session.begin = MagicMock(
        return_value=AsyncMock(__aenter__=AsyncMock(return_value=session))
    )
    db.get_db = MagicMock(
        return_value=AsyncMock(__aenter__=AsyncMock(return_value=session))
    )

    return db


@pytest.fixture
def mock_kb_manager():
    """创建模拟的知识库管理器"""
    kb_manager = MagicMock()
    kb_manager.kb_insts = {}

    # 模拟 kb_db
    kb_db = MagicMock()
    session = AsyncMock()
    kb_db.get_db = MagicMock(
        return_value=AsyncMock(__aenter__=AsyncMock(return_value=session))
    )
    kb_manager.kb_db = kb_db

    return kb_manager


class TestImportResult:
    """ImportResult 类测试"""

    def test_init(self):
        """测试初始化"""
        result = ImportResult()
        assert result.success is True
        assert result.imported_tables == {}
        assert result.imported_files == {}
        assert result.warnings == []
        assert result.errors == []

    def test_add_warning(self):
        """测试添加警告"""
        result = ImportResult()
        result.add_warning("test warning")
        assert "test warning" in result.warnings
        assert result.success is True  # 警告不影响成功状态

    def test_add_error(self):
        """测试添加错误"""
        result = ImportResult()
        result.add_error("test error")
        assert "test error" in result.errors
        assert result.success is False  # 错误会导致失败

    def test_to_dict(self):
        """测试转换为字典"""
        result = ImportResult()
        result.imported_tables = {"test_table": 10}
        result.add_warning("warning")

        d = result.to_dict()
        assert d["success"] is True
        assert d["imported_tables"] == {"test_table": 10}
        assert "warning" in d["warnings"]


class TestAstrBotExporter:
    """AstrBotExporter 类测试"""

    def test_init(self, mock_main_db, mock_kb_manager, temp_data_dir):
        """测试初始化"""
        exporter = AstrBotExporter(
            main_db=mock_main_db,
            kb_manager=mock_kb_manager,
            config_path=str(temp_data_dir / "cmd_config.json"),
        )
        assert exporter.main_db is mock_main_db
        assert exporter.kb_manager is mock_kb_manager

    def test_model_to_dict_with_model_dump(self):
        """测试 _model_to_dict 使用 model_dump 方法"""
        exporter = AstrBotExporter(main_db=MagicMock())

        # 创建一个有 model_dump 方法的模拟对象
        mock_record = MagicMock()
        mock_record.model_dump.return_value = {"id": 1, "name": "test"}

        result = exporter._model_to_dict(mock_record)
        assert result == {"id": 1, "name": "test"}

    def test_model_to_dict_with_datetime(self):
        """测试 _model_to_dict 处理 datetime 字段"""
        exporter = AstrBotExporter(main_db=MagicMock())

        now = datetime.now()
        mock_record = MagicMock()
        mock_record.model_dump.return_value = {"id": 1, "created_at": now}

        result = exporter._model_to_dict(mock_record)
        assert result["created_at"] == now.isoformat()

    def test_add_checksum(self):
        """测试添加校验和"""
        exporter = AstrBotExporter(main_db=MagicMock())

        exporter._add_checksum("test.json", '{"test": "data"}')

        assert "test.json" in exporter._checksums
        assert exporter._checksums["test.json"].startswith("sha256:")

    def test_generate_manifest(self, mock_main_db, mock_kb_manager):
        """测试生成清单"""
        exporter = AstrBotExporter(
            main_db=mock_main_db,
            kb_manager=mock_kb_manager,
        )

        main_data = {
            "platform_stats": [{"id": 1}],
            "conversations": [],
            "attachments": [],
        }
        kb_meta_data = {
            "knowledge_bases": [],
            "kb_documents": [],
        }
        dir_stats = {
            "plugins": {"files": 10, "size": 1024},
            "plugin_data": {"files": 5, "size": 512},
        }

        manifest = exporter._generate_manifest(main_data, kb_meta_data, dir_stats)

        assert manifest["version"] == BACKUP_MANIFEST_VERSION
        assert manifest["astrbot_version"] == VERSION
        assert manifest["origin"] == "exported"  # 验证备份来源标记
        assert "exported_at" in manifest
        assert "tables" in manifest
        assert "statistics" in manifest
        assert "directories" in manifest
        assert manifest["statistics"]["main_db"]["platform_stats"] == 1
        assert manifest["statistics"]["directories"] == dir_stats

    @pytest.mark.asyncio
    async def test_export_all_creates_zip(
        self, mock_main_db, temp_backup_dir, temp_data_dir
    ):
        """测试导出创建 ZIP 文件"""
        # 设置模拟数据库返回空数据
        session = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        session.execute = AsyncMock(return_value=result)

        mock_main_db.get_db.return_value = AsyncMock(
            __aenter__=AsyncMock(return_value=session),
            __aexit__=AsyncMock(return_value=None),
        )

        exporter = AstrBotExporter(
            main_db=mock_main_db,
            kb_manager=None,
            config_path=str(temp_data_dir / "cmd_config.json"),
        )

        zip_path = await exporter.export_all(output_dir=str(temp_backup_dir))

        assert os.path.exists(zip_path)
        assert zip_path.endswith(".zip")
        assert "astrbot_backup_" in zip_path

        # 验证 ZIP 文件内容
        with zipfile.ZipFile(zip_path, "r") as zf:
            namelist = zf.namelist()
            assert "manifest.json" in namelist
            assert "databases/main_db.json" in namelist
            assert "config/cmd_config.json" in namelist

    @pytest.mark.asyncio
    async def test_main_db_export_failure_aborts_and_preserves_concurrent_archive(
        self, temp_backup_dir, tmp_path, monkeypatch
    ):
        """A table export error aborts and removes only its own partial ZIP."""
        empty = MagicMock()
        empty.scalars.return_value.all.return_value = []
        ok_db, bad_db = MagicMock(), MagicMock()
        ok_db.get_db.return_value.__aenter__ = AsyncMock(
            return_value=AsyncMock(execute=AsyncMock(return_value=empty))
        )
        bad_db.get_db.return_value.__aenter__ = AsyncMock(
            return_value=AsyncMock(
                execute=AsyncMock(side_effect=[None, RuntimeError("boom")])
            )
        )
        monkeypatch.setattr(
            "astrbot.core.backup.exporter.get_backup_directories", lambda: {}
        )
        fixed = MagicMock(now=MagicMock(return_value=datetime(2026, 1, 2, 3, 4, 5)))
        monkeypatch.setattr("astrbot.core.backup.exporter.datetime", fixed)

        cfg = str(tmp_path / "missing.json")
        ok_res, bad_res = await asyncio.gather(
            AstrBotExporter(ok_db, config_path=cfg).export_all(str(temp_backup_dir)),
            AstrBotExporter(bad_db, config_path=cfg).export_all(str(temp_backup_dir)),
            return_exceptions=True,
        )
        assert isinstance(bad_res, RuntimeError)
        assert isinstance(ok_res, str) and list(temp_backup_dir.glob("*.zip")) == [
            Path(ok_res)
        ]

    @pytest.mark.asyncio
    async def test_export_all_streams_sqlite_off_event_loop(
        self, temp_backup_dir, tmp_path, monkeypatch
    ):
        """SQLite streaming runs off the event loop with consistent WAL snapshot."""
        import threading
        from datetime import UTC

        source, target = (
            SQLiteDatabase(str(tmp_path / "source.db")),
            SQLiteDatabase(str(tmp_path / "target.db")),
        )
        monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
        monkeypatch.setattr("astrbot.core.backup.exporter.MAIN_DB_STREAM_BATCH_SIZE", 5)
        monkeypatch.setattr(
            "astrbot.core.backup.exporter.get_backup_directories", lambda: {}
        )
        monkeypatch.setattr(
            "astrbot.core.backup._importer_files.get_backup_directories", lambda: {}
        )
        try:
            now = datetime.now(UTC)
            async with source.get_db() as s, s.begin():
                for i in range(12):
                    s.add(
                        po.PlatformStat(
                            timestamp=now,
                            platform_id=f"p{i}",
                            platform_type="qq",
                            count=i,
                        )
                    )
                s.add(
                    po.Preference(
                        scope="global",
                        scope_id="global",
                        key="before",
                        value={"label": "中文"},
                    )
                )

            exporter = AstrBotExporter(
                source, config_path=str(tmp_path / "missing.json")
            )
            loop, loop_tid = asyncio.get_running_loop(), threading.get_ident()
            worker_tids, reached, allow, orig = (
                set(),
                asyncio.Event(),
                threading.Event(),
                exporter._model_to_dict,
            )

            def gated(record):
                worker_tids.add(threading.get_ident())
                if not reached.is_set():
                    loop.call_soon_threadsafe(reached.set)
                    assert allow.wait(timeout=5.0), "Event loop was blocked"
                return orig(record)

            monkeypatch.setattr(exporter, "_model_to_dict", gated)
            stages: list[str] = []

            async def on_progress(stage, *_):
                stages.append(stage)

            task = asyncio.create_task(
                exporter.export_all(str(temp_backup_dir), on_progress)
            )
            try:
                await asyncio.wait_for(reached.wait(), timeout=5.0)
                async with source.get_db() as s, s.begin():
                    s.add(
                        po.Preference(
                            scope="global",
                            scope_id="global",
                            key="after",
                            value={"v": 2},
                        )
                    )
                allow.set()
                zip_path = await task
            finally:
                allow.set()
                if not task.done():
                    await asyncio.gather(task, return_exceptions=True)

            assert worker_tids and loop_tid not in worker_tids
            assert "main_db" in stages and "manifest" in stages
            with zipfile.ZipFile(zip_path, "r") as zf:
                manifest = json.loads(zf.read("manifest.json"))
                raw = zf.read("databases/main_db.json")
                assert manifest["statistics"]["main_db"]["platform_stats"] == 12
                assert manifest["statistics"]["main_db"]["preferences"] == 1
                assert (
                    manifest["checksums"]["databases/main_db.json"]
                    == "sha256:" + hashlib.sha256(raw).hexdigest()
                )

            res = await AstrBotImporter(
                target, config_path=str(tmp_path / "missing.json")
            ).import_all(zip_path)
            assert res.success, res.errors
            async with target.get_db() as s:
                assert (
                    len((await s.execute(select(po.PlatformStat))).scalars().all())
                    == 12
                )
                prefs = (await s.execute(select(po.Preference))).scalars().all()
                assert {r.key: r.value for r in prefs} == {"before": {"label": "中文"}}
        finally:
            await source.engine.dispose()
            await target.engine.dispose()

    @pytest.mark.asyncio
    async def test_export_all_cancellation_cleans_up_partial_zip(
        self, temp_backup_dir, tmp_path, monkeypatch
    ):
        """Cancelling an in-flight export waits for worker exit and removes partial ZIP."""
        import threading

        source = SQLiteDatabase(str(tmp_path / "source.db"))
        monkeypatch.setattr("astrbot.core.backup.exporter.MAIN_DB_STREAM_BATCH_SIZE", 2)
        monkeypatch.setattr(
            "astrbot.core.backup.exporter.get_backup_directories", lambda: {}
        )
        try:
            async with source.get_db() as s, s.begin():
                for i in range(6):
                    s.add(
                        po.Preference(
                            scope="global",
                            scope_id="global",
                            key=f"c{i}",
                            value={"i": i},
                        )
                    )

            exporter = AstrBotExporter(
                source, config_path=str(tmp_path / "missing.json")
            )
            loop = asyncio.get_running_loop()
            reached, allow, exited = (
                asyncio.Event(),
                threading.Event(),
                threading.Event(),
            )
            orig_dump, orig_sync = exporter._model_to_dict, exporter._export_all_sync

            def tracked_sync(*args, **kwargs):
                try:
                    return orig_sync(*args, **kwargs)
                finally:
                    exited.set()

            def gated(record):
                if not reached.is_set():
                    loop.call_soon_threadsafe(reached.set)
                    allow.wait(timeout=5.0)
                return orig_dump(record)

            monkeypatch.setattr(exporter, "_export_all_sync", tracked_sync)
            monkeypatch.setattr(exporter, "_model_to_dict", gated)

            task = asyncio.create_task(exporter.export_all(str(temp_backup_dir)))
            try:
                await asyncio.wait_for(reached.wait(), timeout=5.0)
                task.cancel()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                assert not task.done() and not exited.is_set()
                allow.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert exited.is_set()
                assert list(temp_backup_dir.glob("*.zip")) == []
            finally:
                allow.set()
                if not task.done():
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            await source.engine.dispose()


class TestAstrBotImporter:
    """AstrBotImporter 类测试"""

    def test_init(self, mock_main_db, mock_kb_manager, temp_data_dir):
        """测试初始化"""
        importer = AstrBotImporter(
            main_db=mock_main_db,
            kb_manager=mock_kb_manager,
            config_path=str(temp_data_dir / "cmd_config.json"),
        )
        assert importer.main_db is mock_main_db
        assert importer.kb_manager is mock_kb_manager

    def test_validate_version_match(self):
        """测试版本匹配验证"""
        importer = AstrBotImporter(main_db=MagicMock())

        manifest = {"astrbot_version": VERSION}
        # 不应该抛出异常
        importer._validate_version(manifest)

    def test_validate_version_major_diff_rejected(self):
        """测试主版本不同被拒绝"""
        importer = AstrBotImporter(main_db=MagicMock())

        # 使用一个明显不同的主版本
        manifest = {"astrbot_version": "0.0.1"}
        with pytest.raises(ValueError, match="主版本不兼容"):
            importer._validate_version(manifest)

    def test_validate_version_minor_diff_allowed(self):
        """测试小版本不同被允许（仅警告）"""
        importer = AstrBotImporter(main_db=MagicMock())

        # 获取当前主版本
        major_version = _get_major_version(VERSION)
        # 构造一个同主版本但小版本不同的版本
        minor_diff_version = f"{major_version}.999"
        manifest = {"astrbot_version": minor_diff_version}
        # 不应该抛出异常
        importer._validate_version(manifest)

    def test_validate_version_missing(self):
        """测试缺少版本信息"""
        importer = AstrBotImporter(main_db=MagicMock())

        manifest = {}
        with pytest.raises(ValueError, match="缺少版本信息"):
            importer._validate_version(manifest)

    def test_convert_datetime_fields(self):
        """测试 datetime 字段转换"""
        importer = AstrBotImporter(main_db=MagicMock())

        # 使用 ConversationV2 作为测试模型（它有 created_at 和 updated_at 字段）
        row = {
            "conversation_id": "test-123",
            "platform_id": "test",
            "user_id": "user1",
            "created_at": "2024-01-01T12:00:00",
            "updated_at": "2024-01-01T12:00:00",
        }

        result = importer._convert_datetime_fields(row, ConversationV2)

        # created_at 应该被转换为 datetime 对象
        assert isinstance(result["created_at"], datetime)
        assert isinstance(result["updated_at"], datetime)

    def test_merge_platform_stats_rows(self):
        """测试 platform_stats 重复键会在导入前聚合"""
        importer = AstrBotImporter(main_db=MagicMock())
        rows = [
            {
                "id": 1,
                "timestamp": "2025-12-13T20:00:00Z",
                "platform_id": "webchat",
                "platform_type": "unknown",
                "count": 14,
            },
            {
                "id": 80,
                "timestamp": "2025-12-13T20:00:00+00:00",
                "platform_id": "webchat",
                "platform_type": "unknown",
                "count": 3,
            },
            {
                "id": 81,
                "timestamp": "2025-12-13T20:00:00",
                "platform_id": "webchat",
                "platform_type": "unknown",
                "count": 2,
            },
            {
                "id": 2,
                "timestamp": "2025-12-13T21:00:00",
                "platform_id": "aiocqhttp",
                "platform_type": "unknown",
                "count": 1,
            },
        ]

        merged_rows = importer._merge_platform_stats_rows(rows)
        duplicate_count = len(rows) - len(merged_rows)

        assert duplicate_count == 2
        assert len(merged_rows) == 2
        webchat_row = next(
            (
                r
                for r in merged_rows
                if r.get("timestamp") == "2025-12-13T20:00:00+00:00"
                and r.get("platform_id") == "webchat"
                and r.get("platform_type") == "unknown"
            ),
            None,
        )
        assert webchat_row is not None
        assert webchat_row["timestamp"] == "2025-12-13T20:00:00+00:00"
        assert webchat_row["platform_id"] == "webchat"
        assert webchat_row["platform_type"] == "unknown"
        assert webchat_row["count"] == 19

        aiocq_row = next(
            (
                r
                for r in merged_rows
                if r.get("platform_id") == "aiocqhttp"
                and r.get("platform_type") == "unknown"
            ),
            None,
        )
        assert aiocq_row is not None
        assert aiocq_row["timestamp"] == "2025-12-13T21:00:00+00:00"

    def test_merge_platform_stats_rows_normalizes_naive_timestamp_to_utc(self):
        """测试 platform_stats 合并前会将 naive timestamp 标准化为 UTC 偏移"""
        importer = AstrBotImporter(main_db=MagicMock())

        rows = [
            {
                "timestamp": "2025-12-13T21:00:00",
                "platform_id": "webchat",
                "platform_type": "unknown",
                "count": 1,
            },
            {
                "timestamp": datetime(2025, 12, 13, 22, 0, 0),
                "platform_id": "telegram",
                "platform_type": "unknown",
                "count": 1,
            },
        ]

        merged_rows = importer._merge_platform_stats_rows(rows)
        assert len(merged_rows) == 2
        by_platform = {row["platform_id"]: row for row in merged_rows}
        assert by_platform["webchat"]["timestamp"] == "2025-12-13T21:00:00+00:00"
        assert by_platform["telegram"]["timestamp"] == "2025-12-13T22:00:00+00:00"

    def test_merge_platform_stats_rows_warns_on_invalid_count(self):
        """测试 platform_stats count 非法时会告警并按 0 处理（含上限）"""
        importer = AstrBotImporter(main_db=MagicMock())
        with patch("astrbot.core.backup.importer.logger.warning") as warning_mock:
            rows = [
                {
                    "timestamp": "2025-12-13T20:00:00+00:00",
                    "platform_id": "webchat",
                    "platform_type": "unknown",
                    "count": 5,
                },
                {
                    "timestamp": "2025-12-13T20:00:00Z",
                    "platform_id": "webchat",
                    "platform_type": "unknown",
                    "count": "bad-count",
                },
            ]
            merged_rows = importer._merge_platform_stats_rows(rows)
            duplicate_count = len(rows) - len(merged_rows)
            assert duplicate_count == 1
            assert len(merged_rows) == 1
            assert merged_rows[0]["count"] == 5
            assert warning_mock.call_count == 1

            warning_mock.reset_mock()

            rows_existing_invalid = [
                {
                    "timestamp": "2025-12-13T21:00:00+00:00",
                    "platform_id": "webchat",
                    "platform_type": "unknown",
                    "count": "bad-count",
                },
                {
                    "timestamp": "2025-12-13T21:00:00Z",
                    "platform_id": "webchat",
                    "platform_type": "unknown",
                    "count": 7,
                },
            ]
            merged_rows = importer._merge_platform_stats_rows(rows_existing_invalid)
            duplicate_count = len(rows_existing_invalid) - len(merged_rows)
            assert duplicate_count == 1
            assert len(merged_rows) == 1
            assert merged_rows[0]["count"] == 7
            assert warning_mock.call_count == 1

            warning_mock.reset_mock()

            many_invalid_rows = [
                {
                    "timestamp": "2025-12-13T22:00:00+00:00",
                    "platform_id": "webchat",
                    "platform_type": "unknown",
                    "count": 1,
                },
                *[
                    {
                        "timestamp": "2025-12-13T22:00:00Z",
                        "platform_id": "webchat",
                        "platform_type": "unknown",
                        "count": "bad-count",
                    }
                    for _ in range(PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT + 5)
                ],
            ]
            importer._merge_platform_stats_rows(many_invalid_rows)
            assert (
                warning_mock.call_count == PLATFORM_STATS_INVALID_COUNT_WARN_LIMIT + 1
            )
            assert any(
                "告警已达到上限" in str(call.args[0])
                for call in warning_mock.call_args_list
            )

            warning_mock.reset_mock()

            single_invalid_row = [
                {
                    "timestamp": "2025-12-13T23:00:00+00:00",
                    "platform_id": "telegram",
                    "platform_type": "unknown",
                    "count": "still-bad",
                },
            ]
            merged_rows = importer._merge_platform_stats_rows(single_invalid_row)
            duplicate_count = len(single_invalid_row) - len(merged_rows)
            assert duplicate_count == 0
            assert len(merged_rows) == 1
            assert merged_rows[0]["count"] == 0
            assert warning_mock.call_count == 1

    def test_merge_platform_stats_rows_keeps_invalid_timestamps_distinct(self):
        """测试空/非法 timestamp 不参与聚合，避免误合并"""
        importer = AstrBotImporter(main_db=MagicMock())
        rows = [
            {
                "timestamp": "",
                "platform_id": "webchat",
                "platform_type": "unknown",
                "count": 2,
            },
            {
                "timestamp": "not-a-datetime",
                "platform_id": "webchat",
                "platform_type": "unknown",
                "count": 3,
            },
            {
                "timestamp": "not-a-datetime",
                "platform_id": "webchat",
                "platform_type": "unknown",
                "count": 4,
            },
        ]

        merged_rows = importer._merge_platform_stats_rows(rows)
        duplicate_count = len(rows) - len(merged_rows)

        assert duplicate_count == 0
        assert len(merged_rows) == 3
        assert [row["count"] for row in merged_rows] == [2, 3, 4]

    def test_merge_platform_stats_rows_keeps_non_string_platform_keys_distinct(self):
        """测试非字符串 platform_id/platform_type 不参与聚合"""
        importer = AstrBotImporter(main_db=MagicMock())
        rows = [
            {
                "timestamp": "2025-12-13T20:00:00+00:00",
                "platform_id": None,
                "platform_type": "unknown",
                "count": 2,
            },
            {
                "timestamp": "2025-12-13T20:00:00Z",
                "platform_id": None,
                "platform_type": "unknown",
                "count": 3,
            },
            {
                "timestamp": "2025-12-13T20:00:00+00:00",
                "platform_id": "webchat",
                "platform_type": 1,
                "count": 4,
            },
            {
                "timestamp": "2025-12-13T20:00:00Z",
                "platform_id": "webchat",
                "platform_type": 1,
                "count": 5,
            },
        ]

        merged_rows = importer._merge_platform_stats_rows(rows)
        duplicate_count = len(rows) - len(merged_rows)

        assert duplicate_count == 0
        assert len(merged_rows) == 4

    def test_merge_platform_stats_rows_preserves_input_order(self):
        """测试 platform_stats 聚合后仍保持输入顺序（按首次出现位置）"""
        importer = AstrBotImporter(main_db=MagicMock())
        rows = [
            {
                "id": 1,
                "timestamp": "2025-12-13T20:00:00Z",
                "platform_id": "webchat",
                "platform_type": "unknown",
                "count": 2,
            },
            {
                "id": 2,
                "timestamp": "",
                "platform_id": "webchat",
                "platform_type": "unknown",
                "count": 3,
            },
            {
                "id": 3,
                "timestamp": "2025-12-13T20:00:00+00:00",
                "platform_id": "webchat",
                "platform_type": "unknown",
                "count": 5,
            },
            {
                "id": 4,
                "timestamp": "2025-12-13T21:00:00+00:00",
                "platform_id": "telegram",
                "platform_type": "unknown",
                "count": 7,
            },
        ]

        merged_rows = importer._merge_platform_stats_rows(rows)

        assert len(merged_rows) == 3
        assert [row["id"] for row in merged_rows] == [1, 2, 4]
        assert merged_rows[0]["count"] == 7

    @pytest.mark.asyncio
    async def test_import_file_not_exists(self, mock_main_db, tmp_path):
        """测试导入不存在的文件"""
        importer = AstrBotImporter(main_db=mock_main_db)

        result = await importer.import_all(str(tmp_path / "nonexistent.zip"))

        assert result.success is False
        assert any("不存在" in err for err in result.errors)

    @pytest.mark.asyncio
    async def test_import_invalid_zip(self, mock_main_db, tmp_path):
        """测试导入无效的 ZIP 文件"""
        # 创建一个无效的文件
        invalid_zip = tmp_path / "invalid.zip"
        invalid_zip.write_text("not a zip file")

        importer = AstrBotImporter(main_db=mock_main_db)
        result = await importer.import_all(str(invalid_zip))

        assert result.success is False
        assert any("无效" in err or "ZIP" in err for err in result.errors)

    @pytest.mark.asyncio
    async def test_import_missing_manifest(self, mock_main_db, tmp_path):
        """测试导入缺少 manifest 的 ZIP 文件"""
        # 创建一个没有 manifest 的 ZIP 文件
        zip_path = tmp_path / "no_manifest.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("test.txt", "test content")

        importer = AstrBotImporter(main_db=mock_main_db)
        result = await importer.import_all(str(zip_path))

        assert result.success is False
        assert any("manifest" in err.lower() for err in result.errors)

    @pytest.mark.asyncio
    async def test_import_major_version_mismatch(self, mock_main_db, tmp_path):
        """测试导入主版本不匹配的备份"""
        # 创建一个主版本不匹配的备份
        zip_path = tmp_path / "old_version.zip"
        manifest = {
            "version": "1.0",
            "astrbot_version": "0.0.1",  # 主版本不同
            "tables": {"main_db": []},
        }

        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))

        importer = AstrBotImporter(main_db=mock_main_db)
        result = await importer.import_all(str(zip_path))

        assert result.success is False
        assert any("主版本不兼容" in err for err in result.errors)

    @pytest.mark.asyncio
    async def test_import_replace_fails_when_clear_main_db_fails(self, tmp_path):
        """测试 replace 模式下主库清空失败会直接终止导入"""
        zip_path = tmp_path / "valid_backup.zip"
        manifest = {
            "version": "1.1",
            "astrbot_version": VERSION,
            "tables": {"platform_stats": 0},
        }
        main_data = {"platform_stats": []}
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))
            zf.writestr("databases/main_db.json", json.dumps(main_data))

        db = SQLiteDatabase(str(tmp_path / "main.db"))
        await db.initialize()
        try:
            async with db.get_db() as session, session.begin():
                session.add(UmoAlias(umo="keep", creator_sender_id="u1"))
            importer = AstrBotImporter(
                main_db=db, config_path=str(tmp_path / "cmd_config.json")
            )
            importer._clear_main_db = AsyncMock(
                side_effect=DatabaseClearError("清空表 platform_stats 失败: db locked")
            )
            importer._import_main_database = AsyncMock(return_value={})

            result = await importer.import_all(str(zip_path), mode="replace")

            assert result.success is False
            assert result.errors == ["清空主数据库失败"]
            importer._import_main_database.assert_not_awaited()
            async with db.get_db() as session:
                rows = (await session.execute(select(UmoAlias))).scalars().all()
            assert [row.umo for row in rows] == ["keep"]
        finally:
            await db.engine.dispose()


class TestBackupListing:
    """Backup listing must use metadata from the archive it actually read."""

    @staticmethod
    def _listing_service(backup_dir: Path) -> BackupService:
        service = BackupService.__new__(BackupService)
        service.backup_dir = str(backup_dir)
        service.chunked_uploads = SimpleNamespace(
            ensure_cleanup_task_started=lambda: None
        )
        return service

    @pytest.mark.asyncio
    async def test_list_backups_reads_zip_manifests_off_the_event_loop(
        self, temp_backup_dir, monkeypatch
    ):
        for filename in ("alpha.zip", "beta.zip"):
            with zipfile.ZipFile(temp_backup_dir / filename, "w") as archive:
                archive.writestr(
                    "manifest.json",
                    json.dumps({"origin": "exported", "astrbot_version": "4.0.0"}),
                )

        original_read = zipfile.ZipFile.read
        manifest_reads: list[tuple[str, int]] = []

        def record_manifest_thread(archive, name, pwd=None):
            if name == "manifest.json":
                manifest_reads.append(
                    (Path(str(archive.filename)).name, threading.get_ident())
                )
            return original_read(archive, name, pwd)

        monkeypatch.setattr(zipfile.ZipFile, "read", record_manifest_thread)
        service = self._listing_service(temp_backup_dir)
        loop_thread = threading.get_ident()
        response = await list_backups(
            page=1, page_size=10, _auth=object(), service=service
        )

        assert response["status"] == "ok"
        assert response["data"]["total"] == 2
        assert sorted(name for name, _ in manifest_reads) == ["alpha.zip", "beta.zip"]
        assert all(thread != loop_thread for _, thread in manifest_reads)

    @pytest.mark.asyncio
    async def test_list_backups_starts_upload_cleanup_on_the_event_loop(
        self, temp_backup_dir
    ):
        with zipfile.ZipFile(temp_backup_dir / "delta.zip", "w") as archive:
            archive.writestr(
                "manifest.json",
                json.dumps({"origin": "exported", "astrbot_version": "4.0.0"}),
            )
        started_threads: list[int] = []

        async def noop_cleanup() -> None:
            return None

        def record_cleanup_thread() -> None:
            started_threads.append(threading.get_ident())
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            loop.create_task(noop_cleanup())

        service = self._listing_service(temp_backup_dir)
        service.chunked_uploads = SimpleNamespace(
            ensure_cleanup_task_started=record_cleanup_thread
        )
        loop_thread = threading.get_ident()
        response = await list_backups(
            page=1, page_size=10, _auth=object(), service=service
        )

        assert response["status"] == "ok"
        assert started_threads and started_threads[0] == loop_thread

    @pytest.mark.asyncio
    async def test_shutdown_stops_owned_upload_cleanup_task(self, tmp_path):
        from astrbot.dashboard.services.chunked_upload_service import (
            ChunkedUploadService,
        )

        service = BackupService.__new__(BackupService)
        service.chunked_uploads = ChunkedUploadService(tmp_path / ".chunks")
        service.chunked_uploads.ensure_cleanup_task_started()
        task = service.chunked_uploads._cleanup_task
        assert task is not None and not task.done()

        await service.shutdown()

        assert task.done()
        assert service.chunked_uploads._cleanup_task is None

    @pytest.mark.parametrize("valid_zip", [False, True])
    def test_list_backups_skips_archive_without_readable_manifest(
        self, temp_backup_dir, valid_zip
    ):
        """Unreadable archives and archives without manifests are omitted."""
        invalid = temp_backup_dir / "invalid.zip"
        if valid_zip:
            with zipfile.ZipFile(invalid, "w") as archive:
                archive.writestr("not-manifest.txt", "payload")
        else:
            invalid.write_bytes(b"not a zip archive")

        survivor = temp_backup_dir / "survivor.zip"
        with zipfile.ZipFile(survivor, "w") as archive:
            archive.writestr(
                "manifest.json",
                json.dumps({"origin": "exported", "astrbot_version": "4.0.0"}),
            )

        result = self._listing_service(temp_backup_dir).list_backups(
            page=1, page_size=10
        )

        assert [item["filename"] for item in result["items"]] == ["survivor.zip"]
        assert result["total"] == 1

    @pytest.mark.parametrize("replace_archive", [False, True])
    def test_list_backups_skips_archive_changed_after_manifest_read(
        self, temp_backup_dir, monkeypatch, replace_archive
    ):
        """A vanished or replaced archive must not produce a stale listing row."""
        victim = temp_backup_dir / "victim.zip"
        survivor = temp_backup_dir / "survivor.zip"
        for path in (victim, survivor):
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(
                    "manifest.json",
                    json.dumps(
                        {
                            "origin": "exported",
                            "astrbot_version": "4.0.0",
                        }
                    ),
                )

        service = self._listing_service(temp_backup_dir)

        manifest_read = False
        real_read = zipfile.ZipFile.read

        def read_then_race(archive, name, *args, **kwargs):
            nonlocal manifest_read
            data = real_read(archive, name, *args, **kwargs)
            if name == "manifest.json" and Path(archive.filename).name == victim.name:
                manifest_read = True
            return data

        real_stat = os.stat

        def racing_stat(path, *args, **kwargs):
            if manifest_read and os.fspath(path) == str(victim):
                if not replace_archive:
                    raise FileNotFoundError(2, "No such file or directory", str(path))
                values = list(real_stat(path, *args, **kwargs))
                values[1] += 1
                return os.stat_result(values)
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(zipfile.ZipFile, "read", read_then_race)
        monkeypatch.setattr(os, "stat", racing_stat)

        result = service.list_backups(page=1, page_size=10)

        assert [item["filename"] for item in result["items"]] == ["survivor.zip"]
        assert result["total"] == 1


class TestSecureFilename:
    """安全文件名函数测试"""

    def test_secure_filename_normal(self):
        """测试正常文件名"""
        assert secure_filename("backup.zip") == "backup.zip"
        assert secure_filename("my_backup_2024.zip") == "my_backup_2024.zip"

    def test_secure_filename_path_traversal(self):
        """测试路径遍历攻击"""
        assert ".." not in secure_filename("../../../etc/passwd")
        assert "/" not in secure_filename("/etc/passwd")
        assert "\\" not in secure_filename("..\\..\\windows\\system32")

    def test_secure_filename_with_path(self):
        """测试带路径的文件名"""
        result = secure_filename("/path/to/backup.zip")
        assert result == "backup.zip"

        result = secure_filename("C:\\Users\\test\\backup.zip")
        assert result == "backup.zip"

    def test_secure_filename_special_chars(self):
        """测试特殊字符"""
        result = secure_filename('backup<>:"|?*.zip')
        # 特殊字符应被替换为下划线
        assert "<" not in result
        assert ">" not in result
        assert ":" not in result
        assert '"' not in result
        assert "|" not in result
        assert "?" not in result
        assert "*" not in result

    def test_secure_filename_hidden_file(self):
        """测试隐藏文件（前导点）"""
        result = secure_filename(".hidden_backup.zip")
        assert not result.startswith(".")

    def test_secure_filename_empty(self):
        """测试空文件名"""
        assert secure_filename("") == "backup"
        assert secure_filename("...") == "backup"

    def test_generate_unique_filename(self):
        """测试生成唯一文件名"""
        result = generate_unique_filename("backup.zip")
        # 应包含原文件名和时间戳后缀
        assert result.startswith("backup_")
        assert result.endswith(".zip")
        # 应包含时间戳格式 YYYYMMDD_HHMMSS
        assert re.search(r"backup_\d{8}_\d{6}_[0-9a-f]{8}\.zip", result)

    def test_generate_unique_filename_with_complex_name(self):
        """测试复杂文件名生成唯一文件名"""
        result = generate_unique_filename("my_backup_file.zip")
        # 应在原文件名后添加时间戳
        assert result.startswith("my_backup_file_")
        assert result.endswith(".zip")
        assert re.search(r"my_backup_file_\d{8}_\d{6}_[0-9a-f]{8}\.zip", result)


class TestVersionComparison:
    """版本比较函数测试 - 使用 VersionComparator"""

    def test_get_major_version_simple(self):
        """测试提取简单主版本号"""
        assert _get_major_version("1.0") == "1.0"
        assert _get_major_version("2.1") == "2.1"
        assert _get_major_version("4.9.1") == "4.9"

    def test_get_major_version_with_prefix(self):
        """测试带 v 前缀的版本号"""
        assert _get_major_version("v1.0") == "1.0"
        assert _get_major_version("V4.9.1") == "4.9"

    def test_get_major_version_with_prerelease(self):
        """测试带预发布标签的版本号"""
        assert _get_major_version("4.9.1-beta") == "4.9"
        assert _get_major_version("4.9.1-alpha.1") == "4.9"
        assert _get_major_version("4.9.1+build123") == "4.9"

    def test_get_major_version_single_part(self):
        """测试单部分版本号"""
        assert _get_major_version("1") == "1.0"

    def test_get_major_version_empty(self):
        """测试空版本号"""
        assert _get_major_version("") == "0.0"

    def test_compare_versions_equal(self):
        """测试版本相等"""
        assert VersionComparator.compare_version("1.0", "1.0") == 0
        assert VersionComparator.compare_version("1.0.0", "1.0") == 0
        assert VersionComparator.compare_version("2.10", "2.10") == 0

    def test_compare_versions_less_than(self):
        """测试版本小于"""
        assert VersionComparator.compare_version("1.0", "1.1") == -1
        assert (
            VersionComparator.compare_version("1.9", "1.10") == -1
        )  # 关键测试：多位数版本比较
        assert VersionComparator.compare_version("1.2", "1.10") == -1
        assert VersionComparator.compare_version("1.0", "2.0") == -1

    def test_compare_versions_greater_than(self):
        """测试版本大于"""
        assert VersionComparator.compare_version("1.1", "1.0") == 1
        assert (
            VersionComparator.compare_version("1.10", "1.9") == 1
        )  # 关键测试：多位数版本比较
        assert VersionComparator.compare_version("1.10", "1.2") == 1
        assert VersionComparator.compare_version("2.0", "1.0") == 1

    def test_compare_versions_different_lengths(self):
        """测试不同长度版本比较"""
        assert VersionComparator.compare_version("1.0", "1.0.0") == 0
        assert VersionComparator.compare_version("1.0", "1.0.1") == -1
        assert VersionComparator.compare_version("1.0.1", "1.0") == 1

    def test_compare_versions_prerelease(self):
        """测试预发布版本比较"""
        # 预发布版本低于正式版本
        assert VersionComparator.compare_version("1.0.0-alpha", "1.0.0") == -1
        assert VersionComparator.compare_version("1.0.0", "1.0.0-beta") == 1
        # alpha < beta
        assert VersionComparator.compare_version("1.0.0-alpha", "1.0.0-beta") == -1


class TestImportPreCheckResult:
    """ImportPreCheckResult 类测试"""

    def test_init_default_values(self):
        """测试默认值初始化"""
        result = ImportPreCheckResult()
        assert result.valid is False
        assert result.can_import is False
        assert result.version_status == ""
        assert result.backup_version == ""
        assert result.current_version == VERSION
        assert result.confirm_message == ""
        assert result.warnings == []
        assert result.error == ""
        assert result.backup_summary == {}

    def test_to_dict(self):
        """测试转换为字典"""
        result = ImportPreCheckResult(
            valid=True,
            can_import=True,
            version_status="match",
            backup_version="4.9.0",
            confirm_message="确认导入？",
            warnings=["警告1"],
            backup_summary={"tables": ["table1"]},
        )

        d = result.to_dict()
        assert d["valid"] is True
        assert d["can_import"] is True
        assert d["version_status"] == "match"
        assert d["backup_version"] == "4.9.0"
        assert d["confirm_message"] == "确认导入？"
        assert "警告1" in d["warnings"]
        assert d["backup_summary"]["tables"] == ["table1"]


class TestPreCheck:
    """预检查功能测试"""

    def test_pre_check_file_not_exists(self, mock_main_db):
        """测试预检查不存在的文件"""
        importer = AstrBotImporter(main_db=mock_main_db)
        result = importer.pre_check("/nonexistent/file.zip")

        assert result.valid is False
        assert "不存在" in result.error

    def test_pre_check_invalid_zip(self, mock_main_db, tmp_path):
        """测试预检查无效的 ZIP 文件"""
        invalid_zip = tmp_path / "invalid.zip"
        invalid_zip.write_text("not a zip file")

        importer = AstrBotImporter(main_db=mock_main_db)
        result = importer.pre_check(str(invalid_zip))

        assert result.valid is False
        assert "ZIP" in result.error or "无效" in result.error

    def test_pre_check_missing_manifest(self, mock_main_db, tmp_path):
        """测试预检查缺少 manifest 的 ZIP 文件"""
        zip_path = tmp_path / "no_manifest.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("test.txt", "test content")

        importer = AstrBotImporter(main_db=mock_main_db)
        result = importer.pre_check(str(zip_path))

        assert result.valid is False
        assert "manifest" in result.error.lower()

    def test_pre_check_version_match(self, mock_main_db, tmp_path):
        """测试预检查版本匹配"""
        zip_path = tmp_path / "backup.zip"
        manifest = {
            "version": "1.1",
            "astrbot_version": VERSION,
            "created_at": "2024-01-01T12:00:00",
            "tables": {"platform_stats": 1},
            "has_knowledge_bases": True,
            "has_config": True,
            "directories": ["plugins"],
        }

        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))

        importer = AstrBotImporter(main_db=mock_main_db)
        result = importer.pre_check(str(zip_path))

        assert result.valid is True
        assert result.can_import is True
        assert result.version_status == "match"
        assert result.backup_version == VERSION
        # confirm_message 现在由前端生成，后端不再生成
        assert result.backup_summary["has_knowledge_bases"] is True

    def test_pre_check_minor_version_diff(self, mock_main_db, tmp_path):
        """测试预检查小版本差异"""
        # 构造一个同主版本但小版本不同的版本
        major_version = _get_major_version(VERSION)
        minor_diff_version = f"{major_version}.999"

        zip_path = tmp_path / "backup.zip"
        manifest = {
            "version": "1.1",
            "astrbot_version": minor_diff_version,
            "created_at": "2024-01-01T12:00:00",
            "tables": {},
        }

        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))

        importer = AstrBotImporter(main_db=mock_main_db)
        result = importer.pre_check(str(zip_path))

        assert result.valid is True
        assert result.can_import is True
        assert result.version_status == "minor_diff"
        # 版本消息由前端 i18n 生成，后端 warnings 列表不再包含版本相关消息
        # warnings 列表保留用于其他非版本相关的警告

    def test_pre_check_major_version_diff(self, mock_main_db, tmp_path):
        """测试预检查主版本差异"""
        zip_path = tmp_path / "backup.zip"
        manifest = {
            "version": "1.1",
            "astrbot_version": "0.0.1",  # 主版本不同
            "created_at": "2024-01-01T12:00:00",
            "tables": {},
        }

        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))

        importer = AstrBotImporter(main_db=mock_main_db)
        result = importer.pre_check(str(zip_path))

        assert result.valid is True  # 文件有效
        assert result.can_import is False  # 但不能导入
        assert result.version_status == "major_diff"
        # 版本消息由前端 i18n 生成，后端 warnings 列表不再包含版本相关消息


class TestVersionCompatibility:
    """版本兼容性检查测试"""

    def test_check_version_compatibility_match(self, mock_main_db):
        """测试版本完全匹配"""
        importer = AstrBotImporter(main_db=mock_main_db)
        result = importer._check_version_compatibility(VERSION)

        assert result["status"] == "match"
        assert result["can_import"] is True

    def test_check_version_compatibility_minor_diff(self, mock_main_db):
        """测试小版本差异"""
        major_version = _get_major_version(VERSION)
        minor_diff_version = f"{major_version}.999"

        importer = AstrBotImporter(main_db=mock_main_db)
        result = importer._check_version_compatibility(minor_diff_version)

        assert result["status"] == "minor_diff"
        assert result["can_import"] is True

    def test_check_version_compatibility_major_diff(self, mock_main_db):
        """测试主版本差异"""
        importer = AstrBotImporter(main_db=mock_main_db)
        result = importer._check_version_compatibility("0.0.1")

        assert result["status"] == "major_diff"
        assert result["can_import"] is False

    def test_check_version_compatibility_empty_version(self, mock_main_db):
        """测试空版本号"""
        importer = AstrBotImporter(main_db=mock_main_db)
        result = importer._check_version_compatibility("")

        assert result["status"] == "major_diff"
        assert result["can_import"] is False


class TestModelMappings:
    """测试模型映射配置"""

    def test_main_db_models_not_empty(self):
        """测试主数据库模型映射非空"""
        assert len(MAIN_DB_MODELS) > 0

    def test_all_main_db_models_have_a_backup_policy(self):
        """Require each main database table to be backed up or explicitly excluded."""
        models = {
            model.__tablename__: model
            for model in vars(po).values()
            if isinstance(model, type)
            and issubclass(model, SQLModel)
            and "__table__" in vars(model)
        }
        # Fork-only subsystems are outside the current backup contract; classify
        # them explicitly so a newly added table cannot go unnoticed.
        out_of_scope = {
            "auth_audit_log",
            "auth_capabilities",
            "auth_platform_membership_facts",
            "auth_policy_overrides",
            "auth_role_bindings",
            "auth_step_up_credentials",
            "conversation_shares",
            "dashboard_accounts",
            "dashboard_external_identities",
            "knowledge_base_tasks",
            "memory_episodes",
            "memory_facts",
            "memory_operation_logs",
            "memory_profiles",
            "memory_scope_policies",
            "memory_tuning_tasks",
            "permission_usage",
            "session_bridge_deliveries",
            "session_bridge_rules",
        }
        assert MAIN_DB_MODELS.keys().isdisjoint(EXCLUDED_MAIN_DB_MODELS)
        assert models == MAIN_DB_MODELS | EXCLUDED_MAIN_DB_MODELS | {
            name: models[name] for name in out_of_scope
        }
        assert EXCLUDED_MAIN_DB_MODELS == {
            "dashboard_trusted_devices": DashboardTrustedDevice,
        }

    def test_main_db_models_contain_expected_tables(self):
        """测试主数据库模型映射包含预期的表"""
        expected_tables = [
            "platform_stats",
            "conversations",
            "prompts",
            "preferences",
            "chatui_projects",
            "session_project_relations",
            "attachments",
        ]
        for table in expected_tables:
            assert table in MAIN_DB_MODELS, f"Missing table: {table}"

    def test_kb_metadata_models_not_empty(self):
        """测试知识库元数据模型映射非空"""
        assert len(KB_METADATA_MODELS) > 0

    def test_kb_metadata_models_contain_expected_tables(self):
        """测试知识库元数据模型映射包含预期的表"""
        expected_tables = [
            "knowledge_bases",
            "kb_documents",
            "kb_media",
        ]
        for table in expected_tables:
            assert table in KB_METADATA_MODELS, f"Missing table: {table}"


class TestBackupIntegration:
    """备份集成测试"""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model", "data"),
        [
            (
                UmoAlias,
                {
                    "umo": "qq:GroupMessage:123",
                    "creator_sender_id": "admin",
                    "auto_name": "Original group name",
                    "user_alias": "Team chat",
                },
            ),
            (
                UmoSender,
                {
                    "umo": "qq:GroupMessage:123",
                    "sender_id": "456",
                    "sender_name": "Alice",
                },
            ),
            (
                ProviderStat,
                {
                    "umo": "qq:GroupMessage:123",
                    "conversation_id": "conversation-1",
                    "provider_id": "provider-1",
                    "provider_model": "model-1",
                    "status": "completed",
                    "token_input_other": 120,
                    "token_input_cached": 80,
                    "token_output": 40,
                    "start_time": 10.0,
                    "end_time": 12.5,
                    "time_to_first_token": 0.5,
                },
            ),
            (
                ApiKey,
                {
                    "name": "External client",
                    "key_id": "key-1",
                    "key_hash": "a" * 64,
                    "key_prefix": "ab_test",
                    "scopes": ["chat", "sessions"],
                    "created_by": "admin",
                    "last_used_at": datetime(2026, 1, 1),
                    "expires_at": datetime(2099, 1, 1),
                },
            ),
            (
                ApiKey,
                {
                    "name": "Revoked client",
                    "key_id": "key-2",
                    "key_hash": "b" * 64,
                    "key_prefix": "ab_revoked",
                    "scopes": [],
                    "created_by": "admin",
                    "revoked_at": datetime(2026, 1, 1),
                },
            ),
        ],
        ids=["umo-alias", "umo-sender", "provider-stats", "api-key", "revoked-api-key"],
    )
    async def test_persistent_models_roundtrip(
        self, tmp_path, monkeypatch, model, data
    ):
        """Preserve persistent records and replace existing target rows.

        Args:
            tmp_path: Temporary directory for SQLite databases and the archive.
            monkeypatch: Fixture used to isolate the AstrBot data directory.
            model: Model whose backup behavior is under test.
            data: Persisted field values to preserve through the archive.
        """
        monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
        source = SQLiteDatabase(str(tmp_path / "source.db"))
        target = SQLiteDatabase(str(tmp_path / "target.db"))
        try:
            async with source.get_db() as session:
                async with session.begin():
                    session.add(model(**data))
            async with source.get_db() as session:
                expected = (
                    (await session.execute(select(model))).scalar_one().model_dump()
                )
            async with target.get_db() as session:
                async with session.begin():
                    primary_key = next(iter(model.__table__.primary_key)).name
                    session.add(model(**(data | {primary_key: 999})))
            exporter = AstrBotExporter(
                main_db=source, config_path=str(tmp_path / "missing-config.json")
            )
            zip_path = await exporter.export_all(output_dir=str(tmp_path / "backups"))

            result = await AstrBotImporter(main_db=target).import_all(zip_path)
            assert result.success, result.errors
            assert result.imported_tables[model.__tablename__] == 1
            async with target.get_db() as session:
                restored = (await session.execute(select(model))).scalars().all()
                assert [row.model_dump() for row in restored] == [expected]
            if model is ApiKey:
                active = await target.get_active_api_key_by_hash(data["key_hash"])
                assert (active is None) == (data.get("revoked_at") is not None)
                async with target.get_db() as session:
                    capabilities = (
                        (
                            await session.execute(
                                select(AuthCapability).where(
                                    AuthCapability.subject_id
                                    == f"api-key:{data['key_id']}"
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                restored_specs = {
                    (
                        capability.action,
                        capability.resource_type,
                        capability.resource_id,
                    )
                    for capability in capabilities
                }
                expected_specs = set(
                    dashboard_api_capability_specs(data.get("scopes") or [])
                )
                assert restored_specs == expected_specs
                assert all(
                    (capability.revoked_at is not None)
                    == (data.get("revoked_at") is not None)
                    for capability in capabilities
                )
        finally:
            await source.engine.dispose()
            await target.engine.dispose()

    @pytest.mark.asyncio
    async def test_device_trust_is_excluded_and_cleared(self, tmp_path, monkeypatch):
        """Exclude source device trust and invalidate target trust on replace restore.

        Args:
            tmp_path: Temporary directory for databases and the archive.
            monkeypatch: Fixture used to isolate the AstrBot data directory.
        """
        monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
        source = SQLiteDatabase(str(tmp_path / "source.db"))
        target = SQLiteDatabase(str(tmp_path / "target.db"))
        try:
            for database in (source, target):
                async with database.get_db() as session:
                    async with session.begin():
                        session.add(
                            DashboardAccount(
                                account_id="account-1",
                                username=f"user-{database is target}",
                                password_hash="hash",
                            )
                        )
                        session.add(
                            DashboardTrustedDevice(
                                token_hash="device-token",
                                account_id="account-1",
                                totp_secret_hash="totp-secret",
                                expires_at=datetime(2099, 1, 1),
                            )
                        )
            exporter = AstrBotExporter(
                main_db=source, config_path=str(tmp_path / "missing-config.json")
            )
            zip_path = await exporter.export_all(output_dir=str(tmp_path / "backups"))
            with zipfile.ZipFile(zip_path) as archive:
                main_data = json.loads(archive.read("databases/main_db.json"))
                assert "dashboard_trusted_devices" not in main_data

            result = await AstrBotImporter(main_db=target).import_all(zip_path)
            assert result.success, result.errors
            async with target.get_db() as session:
                assert (
                    not (await session.execute(select(DashboardTrustedDevice)))
                    .scalars()
                    .all()
                )
        finally:
            await source.engine.dispose()
            await target.engine.dispose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("include_mcp", [True, False], ids=["mcp", "legacy"])
    @pytest.mark.parametrize(
        "existing_target", [True, False], ids=["existing", "fresh"]
    )
    async def test_mcp_config_roundtrip(
        self, tmp_path, monkeypatch, include_mcp, existing_target
    ):
        """Restore MCP configuration across distinct AstrBot roots.

        Args:
            tmp_path: Temporary directory for both instances and their databases.
            monkeypatch: Fixture used to switch between instance roots.
            include_mcp: Whether the backup contains an MCP configuration.
            existing_target: Whether the target already has MCP configuration.
        """
        source_root = tmp_path / "source"
        target_root = tmp_path / "target"
        source_data = source_root / "data"
        source_data.mkdir(parents=True)
        mcp_content = json.dumps(
            {
                "mcpServers": {
                    "search": {"url": "https://example.com/mcp", "enabled": False}
                }
            },
            indent=2,
        ).encode("utf-8")
        if include_mcp:
            (source_data / "mcp_server.json").write_bytes(mcp_content)
        target_data = target_root / "data"
        target_mcp = target_data / "mcp_server.json"
        if existing_target:
            target_data.mkdir(parents=True)
            target_mcp.write_bytes(b'{"mcpServers": {}}')

        source = SQLiteDatabase(str(tmp_path / "source.db"))
        target = SQLiteDatabase(str(tmp_path / "target.db"))
        try:
            monkeypatch.setenv("ASTRBOT_ROOT", str(source_root))
            exporter = AstrBotExporter(
                main_db=source, config_path=str(source_data / "cmd_config.json")
            )
            zip_path = await exporter.export_all(output_dir=str(tmp_path / "backups"))
            with zipfile.ZipFile(zip_path) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                assert ("config/mcp_server.json" in archive.namelist()) == include_mcp
                if include_mcp:
                    assert manifest["checksums"]["config/mcp_server.json"] == (
                        "sha256:" + hashlib.sha256(mcp_content).hexdigest()
                    )

            monkeypatch.setenv("ASTRBOT_ROOT", str(target_root))
            result = await AstrBotImporter(
                main_db=target, config_path=str(target_data / "cmd_config.json")
            ).import_all(zip_path)
            assert result.success, result.errors
            assert not result.warnings
            if include_mcp:
                assert target_mcp.read_bytes() == mcp_content
                assert result.imported_files["mcp_config"] == 1
                if existing_target:
                    assert (
                        target_mcp.with_suffix(".json.bak").read_bytes()
                        == b'{"mcpServers": {}}'
                    )
            elif existing_target:
                assert target_mcp.read_bytes() == b'{"mcpServers": {}}'
                assert not target_mcp.with_suffix(".json.bak").exists()
            else:
                assert not target_mcp.exists()
        finally:
            await source.engine.dispose()
            await target.engine.dispose()

    @pytest.mark.asyncio
    async def test_cron_jobs_roundtrip(self, tmp_path):
        """Preserve a scheduled task through backup export and import."""
        source = SQLiteDatabase(str(tmp_path / "source.db"))
        target = SQLiteDatabase(str(tmp_path / "target.db"))
        try:
            job = await source.create_cron_job(
                name="Daily reminder",
                job_type="active_agent",
                cron_expression="0 9 * * *",
                timezone="Asia/Taipei",
                payload={"message": "Reminder"},
            )
            exporter = AstrBotExporter(
                main_db=source, config_path=str(tmp_path / "missing-config.json")
            )
            with patch(
                "astrbot.core.backup.exporter.get_backup_directories", return_value={}
            ):
                zip_path = await exporter.export_all(
                    output_dir=str(tmp_path / "backups")
                )

            result = await AstrBotImporter(main_db=target).import_all(zip_path)
            assert result.success, result.errors
            restored = await target.list_cron_jobs()
            assert len(restored) == 1
            assert restored[0].model_dump() == job.model_dump()
        finally:
            await source.engine.dispose()
            await target.engine.dispose()

    @pytest.mark.asyncio
    async def test_button_callbacks_roundtrip(self, tmp_path, monkeypatch):
        """Preserve outstanding button callback tokens through backup restore."""
        source = SQLiteDatabase(str(tmp_path / "source.db"))
        target = SQLiteDatabase(str(tmp_path / "target.db"))
        try:
            await source.initialize()
            await target.initialize()
            source_registry = button_interaction._ButtonCallbackRegistry()
            source_registry.configure(source.db_path)
            monkeypatch.setattr(
                button_interaction,
                "_button_callback_registry",
                source_registry,
            )
            token = button_interaction.encode_button_callback(
                "approve",
                {"item": 42},
            )
            exporter = AstrBotExporter(
                main_db=source, config_path=str(tmp_path / "missing-config.json")
            )
            with patch(
                "astrbot.core.backup.exporter.get_backup_directories", return_value={}
            ):
                zip_path = await exporter.export_all(
                    output_dir=str(tmp_path / "backups")
                )

            result = await AstrBotImporter(main_db=target).import_all(zip_path)
            assert result.success, result.errors
            assert result.imported_tables["button_callbacks"] == 1

            target_registry = button_interaction._ButtonCallbackRegistry()
            target_registry.configure(target.db_path)
            monkeypatch.setattr(
                button_interaction,
                "_button_callback_registry",
                target_registry,
            )
            assert button_interaction.decode_button_callback(token) == (
                "approve",
                {"item": 42},
            )
        finally:
            await source.engine.dispose()
            await target.engine.dispose()

    @pytest.mark.asyncio
    async def test_export_import_roundtrip(self, tmp_path):
        """测试导出-导入往返"""
        backup_dir = tmp_path / "backups"
        backup_dir.mkdir()

        data_dir = tmp_path / "data"
        data_dir.mkdir()

        config_path = data_dir / "cmd_config.json"
        config_path.write_text(json.dumps({"setting": "value"}))

        attachments_dir = data_dir / "attachments"
        attachments_dir.mkdir()

        # 创建模拟数据库
        mock_db = MagicMock()
        session = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        session.execute = AsyncMock(return_value=result)

        mock_db.get_db.return_value = AsyncMock(
            __aenter__=AsyncMock(return_value=session),
            __aexit__=AsyncMock(return_value=None),
        )

        # 导出
        exporter = AstrBotExporter(
            main_db=mock_db,
            kb_manager=None,
            config_path=str(config_path),
        )

        zip_path = await exporter.export_all(output_dir=str(backup_dir))
        assert os.path.exists(zip_path)

        # 验证 ZIP 内容
        with zipfile.ZipFile(zip_path, "r") as zf:
            # 读取 manifest
            manifest = json.loads(zf.read("manifest.json"))
            assert manifest["astrbot_version"] == VERSION
            assert manifest["origin"] == "exported"  # 验证备份来源标记

            # 读取配置
            config = json.loads(zf.read("config/cmd_config.json"))
            assert config["setting"] == "value"

            # 读取主数据库
            main_db = json.loads(zf.read("databases/main_db.json"))
            assert "platform_stats" in main_db


@pytest.mark.asyncio
async def test_kb_source_blobs_export_import_roundtrip(tmp_path):
    from astrbot.core.backup._importer_kb import _normalize_kb_document_row

    kb_id = "kb-roundtrip"
    files_dir = tmp_path / "src" / "files" / kb_id
    files_dir.mkdir(parents=True)
    (files_dir / "doc-1").write_bytes(b"stored source unique")
    (files_dir / "doc-1.staging").write_bytes(b"staging leftover")
    (files_dir / "doc-1.bak").write_bytes(b"bak leftover")
    exporter = AstrBotExporter.__new__(AstrBotExporter)
    zip_path = tmp_path / "backup.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        exporter._export_kb_source_files(zf, kb_id, files_dir)
        names = zf.namelist()
        assert f"files/kb_files/{kb_id}/doc-1" in names
        assert f"files/kb_files/{kb_id}/doc-1.staging" not in names
        assert f"files/kb_files/{kb_id}/doc-1.bak" not in names

    importer = AstrBotImporter.__new__(AstrBotImporter)
    importer.kb_root_dir = str(tmp_path / "restored")
    result = ImportResult()
    kb_dir = tmp_path / "restored" / kb_id
    kb_dir.mkdir(parents=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        await importer._import_single_kb_source_files(zf, kb_id, kb_dir, result)
    restored = kb_dir / "files" / kb_id / "doc-1"
    assert restored.read_bytes() == b"stored source unique"
    row = _normalize_kb_document_row(
        {"doc_id": "doc-1", "kb_id": kb_id, "doc_name": "a.md"}
    )
    assert row["identity_key"] == "legacy:doc-1"


@pytest.mark.asyncio
async def test_kb_source_import_skips_path_escape(tmp_path):
    kb_id = "kb-escape"
    zip_path = tmp_path / "evil.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(f"files/kb_files/{kb_id}/../../outside.bin", b"evil")
    importer = AstrBotImporter.__new__(AstrBotImporter)
    importer.kb_root_dir = str(tmp_path / "restored")
    kb_dir = tmp_path / "restored" / kb_id
    kb_dir.mkdir(parents=True)
    result = ImportResult()
    with zipfile.ZipFile(zip_path, "r") as zf:
        await importer._import_single_kb_source_files(zf, kb_id, kb_dir, result)
    assert not (tmp_path / "restored" / "outside.bin").exists()
    assert not (tmp_path / "outside.bin").exists()


@pytest.mark.asyncio
async def test_restored_source_blob_can_reindex(tmp_path):
    from unittest.mock import AsyncMock

    from astrbot.core.knowledge_base.chunking.recursive import RecursiveCharacterChunker
    from astrbot.core.knowledge_base.kb_db_sqlite import KBSQLiteDatabase
    from astrbot.core.knowledge_base.kb_helper import KBHelper
    from astrbot.core.knowledge_base.models import KnowledgeBase
    from astrbot.core.provider.provider import EmbeddingProvider

    class HashEmbeddingProvider(EmbeddingProvider):
        def __init__(self, dim: int = 8) -> None:
            super().__init__({"embedding_dimensions": dim}, {})

        async def get_embedding(self, text: str):
            digest = __import__("hashlib").sha256(text.encode()).digest()
            return [digest[i] / 255.0 for i in range(self.get_dim())]

        async def get_embeddings(self, text):
            return [await self.get_embedding(item) for item in text]

    db = KBSQLiteDatabase(str(tmp_path / "kb.db"))
    await db.initialize()
    kb = KnowledgeBase(
        kb_name="Backup KB",
        embedding_provider_id="emb-1",
        chunk_size=64,
        chunk_overlap=0,
    )
    async with db.get_db() as session, session.begin():
        session.add(kb)
        await session.flush()
    embedding = HashEmbeddingProvider()
    provider_manager = MagicMock()
    provider_manager.get_provider_by_id = AsyncMock(return_value=embedding)
    helper = KBHelper(
        kb_db=db,
        kb=kb,
        provider_manager=provider_manager,
        kb_root_dir=str(tmp_path / "kbs"),
        chunker=RecursiveCharacterChunker(chunk_size=64, chunk_overlap=0),
    )
    await helper.initialize()
    try:
        uploaded = await helper.upload_document(
            file_name="restored.md",
            file_content=b"restored unique source body for reindex",
            file_type="md",
        )
        exporter = AstrBotExporter.__new__(AstrBotExporter)
        zip_path = tmp_path / "kb.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            exporter._export_kb_source_files(zf, helper.kb.kb_id, helper.kb_files_dir)
        blob = helper.kb_files_dir / uploaded.document.doc_id
        blob.unlink()
        importer = AstrBotImporter.__new__(AstrBotImporter)
        result = ImportResult()
        with zipfile.ZipFile(zip_path, "r") as zf:
            await importer._import_single_kb_source_files(
                zf,
                helper.kb.kb_id,
                helper.kb_dir,
                result,
            )
        assert blob.is_file()
        reindexed = await helper.reindex_document(uploaded.document.doc_id)
        assert reindexed.document.doc_id == uploaded.document.doc_id
    finally:
        await helper.terminate()
        await db.close()


@pytest.mark.parametrize("filename", ["index.faiss", "index.npz"])
@pytest.mark.asyncio
async def test_backup_round_trips_backend_vector_index(tmp_path, filename):
    """Both the FAISS and exact index files survive export and import."""
    kb_id = "kb1"
    kb_dir = tmp_path / "kb"
    kb_dir.mkdir()
    (kb_dir / filename).write_bytes(b"vector-index")

    zip_path = tmp_path / "kb-index.zip"
    snapshot = tmp_path / f"snapshot-{filename}"
    snapshot.write_bytes(b"vector-index")
    exporter = AstrBotExporter.__new__(AstrBotExporter)
    with zipfile.ZipFile(zip_path, "w") as zf:
        exporter._export_kb_vector_index(zf, kb_id, [(filename, snapshot)])
    with zipfile.ZipFile(zip_path) as zf:
        assert f"databases/kb_{kb_id}/{filename}" in zf.namelist()

    restore_dir = tmp_path / "restore"
    restore_dir.mkdir()
    importer = AstrBotImporter.__new__(AstrBotImporter)
    result = ImportResult()
    with zipfile.ZipFile(zip_path) as zf:
        await importer._import_single_kb_vector_index(zf, kb_id, restore_dir, result)

    assert (restore_dir / filename).read_bytes() == b"vector-index"
    assert result.success is True


def test_import_attachments_restores_files_under_the_new_data_root(tmp_path):
    from astrbot.core.backup._importer_files import import_attachments

    archive = tmp_path / "backup.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("files/attachments/a1.png", b"image")

    with zipfile.ZipFile(archive) as zf:
        count = import_attachments(
            zf,
            [
                {
                    "attachment_id": "a1",
                    "path": "/old/machine/data/attachments/stored.png",
                }
            ],
            str(tmp_path / "cmd_config.json"),
        )

    assert count == 1
    assert (tmp_path / "attachments" / "stored.png").read_bytes() == b"image"


def test_attachment_rows_are_rewritten_to_the_new_data_root(tmp_path):
    importer = AstrBotImporter(
        main_db=MagicMock(),
        config_path=str(tmp_path / "cmd_config.json"),
    )

    rows = importer._preprocess_main_table_rows(
        "attachments",
        [{"attachment_id": "a1", "path": "/old/machine/data/attachments/a1.png"}],
    )

    assert rows[0]["path"] == str(tmp_path / "attachments" / "a1.png")


def test_convert_datetime_fields_rejects_unparseable_values():
    importer = AstrBotImporter(main_db=MagicMock())
    row = {
        "conversation_id": "test-123",
        "platform_id": "test",
        "user_id": "user1",
        "created_at": "not-a-date",
        "updated_at": "2024-01-01T12:00:00",
    }

    with pytest.raises(ValueError):
        importer._convert_datetime_fields(row, ConversationV2)


@pytest.mark.asyncio
async def test_main_database_import_skips_a_row_that_fails_on_flush(tmp_path):
    importer = AstrBotImporter(main_db=MagicMock())

    class _Nested:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return False

    class _Session:
        def __init__(self):
            self.added = []

        def begin_nested(self):
            return _Nested()

        def add(self, obj):
            self.added.append(obj)

        async def flush(self):
            if len(self.added) >= 2:
                raise ValueError("constraint violation")

    result = ImportResult()
    session = _Session()
    imported = await importer._import_main_database_rows(
        {
            "platform_stats": [
                {
                    "timestamp": "2026-01-01T00:00:00+00:00",
                    "platform_id": "p1",
                    "platform_type": "t1",
                    "count": 1,
                },
                {
                    "timestamp": "2026-01-01T01:00:00+00:00",
                    "platform_id": "p2",
                    "platform_type": "t2",
                    "count": 1,
                },
            ]
        },
        session,
        result,
    )

    assert imported["platform_stats"] == 1
    assert result.warnings == ["导入 platform_stats 记录失败，该行已跳过"]


def test_import_directories_warns_when_existing_directory_cannot_be_backed_up(
    tmp_path, monkeypatch
):
    from astrbot.core.backup import _importer_files

    archive = tmp_path / "backup.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("directories/plugins/demo/main.py", "print('x')\n")

    warnings: list[str] = []
    monkeypatch.setattr(
        _importer_files,
        "backup_existing_directory",
        lambda _target: (_ for _ in ()).throw(OSError("locked")),
    )

    with zipfile.ZipFile(archive) as zf:
        stats = _importer_files.import_directories(
            zf,
            {"version": "1.1", "directories": ["plugins"]},
            warnings.append,
        )

    assert stats["plugins"] == 0
    assert "导入目录失败" in warnings


def test_import_directories_restores_the_previous_tree_when_a_file_fails(
    tmp_path, monkeypatch
):
    from astrbot.core.backup import _importer_files

    archive = tmp_path / "backup.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("directories/plugins/demo/main.py", "print('new')\n")
        zf.writestr("directories/plugins/demo/broken.py", "print('bad')\n")

    target = tmp_path / "plugins"
    target.mkdir()
    (target / "old.py").write_text("print('old')\n", encoding="utf-8")

    monkeypatch.setattr(
        _importer_files,
        "get_backup_directories",
        lambda: {"plugins": str(target)},
    )
    original_extract = _importer_files._extract_archive_member

    def _extract(zf, name, target_path):
        if name.endswith("broken.py"):
            raise OSError("corrupt member")
        return original_extract(zf, name, target_path)

    monkeypatch.setattr(_importer_files, "_extract_archive_member", _extract)

    warnings: list[str] = []
    with zipfile.ZipFile(archive) as zf:
        stats = _importer_files.import_directories(
            zf,
            {"version": "1.1", "directories": ["plugins"]},
            warnings.append,
        )

    assert stats["plugins"] == 0
    assert (target / "old.py").read_text(encoding="utf-8") == "print('old')\n"
    assert not (target / "demo" / "main.py").exists()
    assert "导入目录失败" in warnings


@pytest.mark.asyncio
async def test_export_kb_metadata_fails_the_backup_on_table_error():
    class _Context:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *_args):
            return None

    session = MagicMock()
    session.execute = AsyncMock(side_effect=[None, RuntimeError("db down")])
    kb_manager = SimpleNamespace(
        kb_db=SimpleNamespace(get_db=lambda: _Context()),
    )
    exporter = AstrBotExporter(main_db=MagicMock(), kb_manager=kb_manager)

    with pytest.raises(RuntimeError, match="导出知识库表"):
        await exporter._export_kb_metadata()


@pytest.mark.asyncio
async def test_kb_import_rejects_unsafe_kb_id(tmp_path):
    importer = AstrBotImporter.__new__(AstrBotImporter)
    importer.kb_root_dir = str(tmp_path / "restored")
    zip_path = tmp_path / "unsafe-kb.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("databases/kb_1/documents.json", "{}")

    unsafe_ids = [
        "../outside",
        str(tmp_path / "absolute"),
        ".",
        "..",
        "a/b",
        "",
    ]
    for kb_id in unsafe_ids:
        result = ImportResult()
        with zipfile.ZipFile(zip_path, "r") as zf:
            await importer._import_single_knowledge_base(zf, {"kb_id": kb_id}, result)

    assert not (tmp_path / "outside").exists()
    assert not (tmp_path / "absolute").exists()
    assert not (tmp_path / "restored" / "a").exists()


@pytest.mark.asyncio
async def test_kb_vector_index_skips_oversized_member(tmp_path, monkeypatch):
    from astrbot.core.backup import importer as importer_module

    monkeypatch.setattr(importer_module, "MAX_ARCHIVE_MEMBER_BYTES", 4)
    zip_path = tmp_path / "oversized-vector.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("databases/kb_1/index.faiss", b"0123456789")

    importer = AstrBotImporter.__new__(AstrBotImporter)
    importer.kb_root_dir = str(tmp_path / "restored")
    kb_dir = tmp_path / "restored" / "1"
    kb_dir.mkdir(parents=True)
    result = ImportResult()

    with zipfile.ZipFile(zip_path, "r") as zf:
        await importer._import_single_kb_vector_index(zf, "1", kb_dir, result)

    assert not (kb_dir / "index.faiss").exists()
    assert any("向量索引" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_kb_metadata_import_skips_unsafe_kb_ids():
    """Metadata rows must not smuggle unsafe ids past the file-import guard."""
    from astrbot.core.backup._importer_kb import import_kb_metadata_tables

    class _SessionContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return False

    class _Session:
        def __init__(self):
            self.added = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            return _SessionContext()

        def begin_nested(self):
            return _SessionContext()

        def add(self, obj):
            self.added.append(obj)

        async def flush(self):
            return None

    session = _Session()
    kb_manager = SimpleNamespace(kb_db=SimpleNamespace(get_db=lambda: session))

    imported: dict[str, int] = {}
    await import_kb_metadata_tables(
        kb_manager,
        {
            "knowledge_bases": [
                {"kb_id": "../escape", "kb_name": "escape"},
                {"kb_id": "..", "kb_name": "parent"},
                {"kb_id": "safe-kb_1", "kb_name": "safe"},
            ]
        },
        imported,
        lambda row, _model: dict(row),
    )

    assert imported["kb_knowledge_bases"] == 1
    assert [record.kb_id for record in session.added] == ["safe-kb_1"]


@pytest.mark.asyncio
async def test_restore_preserves_prompts_inside_folders(tmp_path, monkeypatch):
    """Prompt folders must be restored before prompts that reference them."""
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    source = SQLiteDatabase(str(tmp_path / "source.db"))
    target = SQLiteDatabase(str(tmp_path / "target.db"))
    try:
        folder = po.PromptFolder(name="folder")
        async with source.get_db() as session:
            async with session.begin():
                session.add(folder)
                await session.flush()
                session.add(
                    po.Prompt(
                        prompt_id="folder-prompt",
                        system_prompt="system",
                        folder_id=folder.folder_id,
                    )
                )

        exporter = AstrBotExporter(
            main_db=source,
            config_path=str(tmp_path / "missing-config.json"),
        )
        zip_path = await exporter.export_all(output_dir=str(tmp_path / "backups"))
        result = await AstrBotImporter(main_db=target).import_all(zip_path)

        assert result.success, result.errors
        async with target.get_db() as session:
            restored_folders = (
                (await session.execute(select(po.PromptFolder))).scalars().all()
            )
            restored_prompts = (
                (await session.execute(select(po.Prompt))).scalars().all()
            )
        assert [item.name for item in restored_folders] == ["folder"]
        assert [item.prompt_id for item in restored_prompts] == ["folder-prompt"]
        assert restored_prompts[0].folder_id == restored_folders[0].folder_id
    finally:
        await source.engine.dispose()
        await target.engine.dispose()


@pytest.mark.asyncio
async def test_export_directories_skips_rebuildable_cache_dirs(tmp_path, monkeypatch):
    plugins_dir = tmp_path / "plugins"
    plugin_data_dir = tmp_path / "plugin_data"
    (plugins_dir / "__pycache__").mkdir(parents=True)
    (plugins_dir / ".pytest_cache").mkdir()
    (plugins_dir / "demo").mkdir()
    (plugins_dir / "cache").mkdir()
    (plugins_dir / "pkg" / "cache").mkdir(parents=True)
    (plugin_data_dir / "cache").mkdir(parents=True)
    (plugin_data_dir / ".cache").mkdir()

    (plugins_dir / "demo" / "main.py").write_bytes(b"print('x')\n")
    (plugins_dir / "demo" / "cached.pyc").write_bytes(b"pyc")
    (plugins_dir / "demo" / "cached.pyo").write_bytes(b"pyo")
    (plugins_dir / "__pycache__" / "main.pyc").write_bytes(b"pyc")
    (plugins_dir / ".pytest_cache" / "state").write_text("state", encoding="utf-8")
    (plugins_dir / "cache" / "temp.bin").write_bytes(b"temp")
    (plugins_dir / "pkg" / "cache" / "__init__.py").write_text("", encoding="utf-8")
    (plugins_dir / "pkg" / "cache" / "keep.py").write_bytes(b"print('keep')\n")
    (plugin_data_dir / "cache" / "temp.bin").write_bytes(b"temp")
    (plugin_data_dir / ".cache" / "temp.bin").write_bytes(b"temp")
    (plugin_data_dir / "state.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        "astrbot.core.backup.exporter.get_backup_directories",
        lambda: {
            "plugins": str(plugins_dir),
            "plugin_data": str(plugin_data_dir),
        },
    )
    exporter = AstrBotExporter(main_db=MagicMock())
    zip_path = tmp_path / "backup.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        stats = exporter._export_directories(zf)
        names = set(zf.namelist())

    assert "directories/plugins/demo/main.py" in names
    assert "directories/plugins/pkg/cache/__init__.py" in names
    assert "directories/plugins/pkg/cache/keep.py" in names
    assert "directories/plugin_data/state.json" in names
    assert not any(
        part in name
        for name in names
        for part in (
            "__pycache__",
            ".pytest_cache",
            "cached.pyc",
            "cached.pyo",
            "plugins/cache/",
            "plugin_data/cache/",
            "plugin_data/.cache/",
        )
    )
    assert stats["plugins"]["files"] == 3
    assert stats["plugin_data"]["files"] == 1
    assert stats["plugins"]["size"] == (
        len("print('x')\n") + len("") + len("print('keep')\n")
    )
    assert stats["plugin_data"]["size"] == 2


@pytest.mark.asyncio
async def test_export_directories_aggregates_unreadable_file_skips(
    tmp_path, monkeypatch
):
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    for index in range(7):
        (plugins_dir / f"file-{index}.txt").write_text("data", encoding="utf-8")

    class _FailingZip:
        def write(self, filename, arcname):
            if Path(filename).name.startswith("file-"):
                raise OSError("locked")

    monkeypatch.setattr(
        "astrbot.core.backup.exporter.get_backup_directories",
        lambda: {"plugins": str(plugins_dir)},
    )
    exporter = AstrBotExporter(main_db=MagicMock())
    with patch("astrbot.core.backup.exporter.logger.warning") as warning_mock:
        stats = exporter._export_directories(_FailingZip())

    assert stats["plugins"] == {"files": 0, "size": 0}
    warning_mock.assert_called_once()
    message = warning_mock.call_args.args[0]
    assert "skipped 7" in message
    assert message.count("file-") == 5


@pytest.mark.asyncio
async def test_export_directories_skips_transient_and_locked_runtime_files(
    tmp_path, monkeypatch
):
    for name in ("uv.lock", "runtime.lock", "runtime.pid", "module.pyc"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    monkeypatch.setattr(
        "astrbot.core.backup.exporter.get_backup_directories",
        lambda: {"test": tmp_path},
    )

    def write(path, _):
        if str(path).endswith("runtime.lock"):
            raise PermissionError("locked")

    zf = MagicMock(write=MagicMock(side_effect=write))
    with patch("astrbot.core.backup.exporter.logger.debug") as debug_mock:
        stats = AstrBotExporter(MagicMock())._export_directories(zf)
    written = {Path(call.args[0]).name for call in zf.write.call_args_list}
    assert written == {"uv.lock", "runtime.lock"}
    assert stats["test"] == {"files": 1, "size": len("uv.lock")}
    assert any(
        "Skipped locked runtime file" in call.args[0]
        for call in debug_mock.call_args_list
    )


def test_platform_message_history_list_content_serialization():
    content = [{"type": "Plain", "text": "hello"}]
    record = po.PlatformMessageHistory(
        platform_id="test", user_id="user", content=content
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        dumped = record.model_dump(mode="python")
    assert dumped["content"] == content
    assert not any(
        issubclass(warning.category, UserWarning)
        and "PydanticSerializationUnexpectedValue" in str(warning.message)
        for warning in caught
    )


def test_should_skip_backup_dir_keeps_plugin_python_cache_package(tmp_path):
    from astrbot.core.backup.exporter import _should_skip_backup_dir

    parent = tmp_path / "plugins"
    (parent / "demo" / "cache").mkdir(parents=True)
    (parent / "demo" / "cache" / "__init__.py").write_text("", encoding="utf-8")
    (parent / "other" / "cache").mkdir(parents=True)
    (parent / "other" / "cache" / "data.bin").write_bytes(b"x")

    assert _should_skip_backup_dir("plugins", parent / "demo", "cache") is False
    assert _should_skip_backup_dir("plugins", parent / "other", "cache") is True
    assert _should_skip_backup_dir("plugin_data", parent / "demo", "cache") is True
    assert _should_skip_backup_dir("plugins", tmp_path, "__pycache__") is True
    assert _should_skip_backup_dir("plugins", tmp_path, "demo") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["exact", "faiss"])
async def test_kb_restore_preserves_sparse_document_ids(tmp_path, backend):
    """Restoring sparse KB documents preserves integer IDs for the vector store and FTS."""
    if backend == "faiss":
        pytest.importorskip("faiss")
    from astrbot.core.db.vec_db import create_vector_store, vector_index_filename

    orig_dir, rest_dir = tmp_path / "orig", tmp_path / "rest" / "kb1"
    orig_dir.mkdir()
    rest_dir.mkdir(parents=True)
    vecs = {"alpha": [1.0, 0.0], "bravo": [0.5, 0.5], "charlie": [0.0, 1.0]}
    provider = MagicMock(get_dim=MagicMock(return_value=2))
    provider.get_embedding = AsyncMock(side_effect=lambda c: vecs[c])
    index_filename = vector_index_filename(backend)
    orig_index = str(orig_dir / index_filename)
    rest_index = str(rest_dir / index_filename)

    orig = create_vector_store(
        backend,
        doc_store_path=str(orig_dir / "doc.db"),
        index_store_path=orig_index,
        embedding_provider=provider,
    )
    await orig.initialize()
    try:
        for name in ("alpha", "bravo", "charlie"):
            await orig.insert(name, id=name)
        await orig.delete("bravo")
        docs = await orig.document_storage.get_documents({})
    finally:
        await orig.close()

    await AstrBotImporter(
        MagicMock(), kb_root_dir=str(tmp_path / "rest")
    )._import_kb_documents("kb1", rest_dir, {"documents": docs}, ImportResult())
    shutil.copyfile(orig_index, rest_index)

    rest = create_vector_store(
        backend,
        doc_store_path=str(rest_dir / "doc.db"),
        index_store_path=rest_index,
        embedding_provider=provider,
    )
    await rest.initialize()
    try:
        assert [r.data["doc_id"] for r in await rest.retrieve("charlie", k=1)] == [
            "charlie"
        ]
        sparse = await rest.document_storage.search_sparse(["charlie"], limit=1)
        assert [(d["id"], d["doc_id"]) for d in sparse] == [(3, "charlie")]
        assert await rest.insert("alpha", id="delta") == 4
    finally:
        await rest.close()


@pytest.mark.asyncio
async def test_import_kb_documents_skips_malformed_document_rows(tmp_path):
    from astrbot.core.db.vec_db.document_storage import DocumentStorage

    kb_dir = tmp_path / "kb1"
    kb_dir.mkdir()
    docs = [
        {"id": 1, "doc_id": "ok", "text": "first", "metadata": {}},
        {"id": 1, "doc_id": "dup", "text": "duplicate", "metadata": {}},
        {"id": 2, "doc_id": "ok2", "text": "second", "metadata": {}},
    ]
    result = ImportResult()

    await AstrBotImporter(MagicMock(), kb_root_dir=str(tmp_path))._import_kb_documents(
        "kb1", kb_dir, {"documents": docs}, result
    )

    assert result.warnings == ["导入知识库文档失败"]
    storage = DocumentStorage(str(kb_dir / "doc.db"))
    await storage.initialize()
    try:
        stored = await storage.get_documents({})
        assert {doc["doc_id"] for doc in stored} == {"ok", "ok2"}
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_pre_check_and_import_validate_archive_checksums(tmp_path, mock_main_db):
    """Checksum metadata is validated before pre-check succeeds or import mutates."""
    payload = json.dumps({"umo_aliases": []})
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    base_manifest = {
        "version": BACKUP_MANIFEST_VERSION,
        "astrbot_version": VERSION,
        "tables": {"main_db": ["umo_aliases"]},
    }

    async def _assert_rejected(
        filename: str,
        checksums: object,
        fragment: str,
        *,
        include_payload: bool = True,
    ) -> None:
        zip_path = tmp_path / filename
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(
                "manifest.json",
                json.dumps({**base_manifest, "checksums": checksums}),
            )
            if include_payload:
                zf.writestr("databases/main_db.json", payload)
        importer = AstrBotImporter(main_db=mock_main_db)
        pre = importer.pre_check(str(zip_path))
        assert pre.valid is False
        assert fragment in pre.error

        result = await importer.import_all(str(zip_path))
        assert result.success is False
        assert any(fragment in err for err in result.errors)

    await _assert_rejected(
        "mismatch.zip",
        {"databases/main_db.json": "sha256:" + "0" * 64},
        "Checksum mismatch",
    )
    await _assert_rejected(
        "missing.zip",
        {"databases/main_db.json": f"sha256:{digest}"},
        "missing checksummed file",
        include_payload=False,
    )
    await _assert_rejected(
        "malformed.zip",
        {"databases/main_db.json": "md5:abc"},
        "Unsupported checksum format",
    )
    await _assert_rejected(
        "bad-container.zip",
        ["databases/main_db.json"],
        "Invalid checksums metadata",
    )
    await _assert_rejected(
        "bad-entry.zip",
        {"databases/main_db.json": 123},
        "Invalid checksum entry",
    )

    valid_zip = tmp_path / "valid.zip"
    with zipfile.ZipFile(valid_zip, "w") as zf:
        zf.writestr(
            "manifest.json",
            json.dumps(
                {
                    **base_manifest,
                    "checksums": {"databases/main_db.json": f"sha256:{digest}"},
                }
            ),
        )
        zf.writestr("databases/main_db.json", payload)
    valid = AstrBotImporter(main_db=mock_main_db).pre_check(str(valid_zip))
    assert valid.valid is True


@pytest.mark.asyncio
async def test_pre_check_and_import_reject_duplicate_payload_members(
    tmp_path, mock_main_db
):
    """Duplicate non-manifest members are rejected before any restore."""
    payload = json.dumps({"umo_aliases": []})
    zip_path = tmp_path / "duplicate.zip"
    manifest = {
        "version": BACKUP_MANIFEST_VERSION,
        "astrbot_version": VERSION,
        "tables": {"main_db": ["umo_aliases"]},
    }
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("databases/main_db.json", payload)
        zf.writestr("databases/main_db.json", payload)

    importer = AstrBotImporter(main_db=mock_main_db)
    pre = importer.pre_check(str(zip_path))
    assert pre.valid is False
    assert "duplicate entry" in pre.error

    result = await importer.import_all(str(zip_path))
    assert result.success is False
    assert any("duplicate entry" in err for err in result.errors)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [{}, {"unknown_table": []}],
    ids=["empty", "unknown-only"],
)
async def test_replace_rejects_empty_or_unknown_payload_without_clearing(
    tmp_path, monkeypatch, payload
):
    """An empty or unrecognized main_db payload must not wipe existing rows."""
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    db = SQLiteDatabase(str(tmp_path / "main.db"))
    await db.initialize()
    try:
        async with db.get_db() as session, session.begin():
            session.add(
                UmoAlias(
                    umo="aiocqhttp:GroupMessage:1",
                    creator_sender_id="sender-1",
                )
            )

        zip_path = tmp_path / "empty-main.zip"
        manifest = {
            "version": BACKUP_MANIFEST_VERSION,
            "astrbot_version": VERSION,
            "tables": {"main_db": []},
        }
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))
            zf.writestr("databases/main_db.json", json.dumps(payload))

        importer = AstrBotImporter(
            main_db=db, config_path=str(tmp_path / "cmd_config.json")
        )
        result = await importer.import_all(str(zip_path))

        assert result.success is False
        assert "导入主数据库失败" in result.errors
        async with db.get_db() as session:
            rows = (await session.execute(select(UmoAlias))).scalars().all()
        assert [row.umo for row in rows] == ["aiocqhttp:GroupMessage:1"]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_replace_restore_rolls_back_real_delete_when_import_fails(
    tmp_path, monkeypatch
):
    """A failure after real DELETEs inside the replace transaction rolls back."""
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    db = SQLiteDatabase(str(tmp_path / "main.db"))
    await db.initialize()
    try:
        async with db.get_db() as session, session.begin():
            session.add(UmoAlias(umo="keep", creator_sender_id="u1"))

        zip_path = tmp_path / "main.zip"
        manifest = {
            "version": BACKUP_MANIFEST_VERSION,
            "astrbot_version": VERSION,
            "tables": {"main_db": ["umo_aliases"]},
        }
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))
            zf.writestr("databases/main_db.json", json.dumps({"umo_aliases": []}))

        importer = AstrBotImporter(
            main_db=db, config_path=str(tmp_path / "cmd_config.json")
        )
        rows_after_clear = []

        async def fail_import(main_data, *, session=None, result=None):
            rows_after_clear.extend(
                (await session.execute(select(UmoAlias))).scalars().all()
            )
            raise RuntimeError("import write failed")

        monkeypatch.setattr(importer, "_import_main_database", fail_import)
        result = await importer.import_all(str(zip_path), mode="replace")

        assert result.success is False
        assert result.errors == ["导入主数据库失败"]
        assert rows_after_clear == []
        async with db.get_db() as session:
            rows = (await session.execute(select(UmoAlias))).scalars().all()
        assert [row.umo for row in rows] == ["keep"]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_export_all_includes_unloaded_doc_db_index_media_and_sources(
    tmp_path, monkeypatch
):
    """Unloaded or failed KBs still export their on-disk state and manifest files."""
    from astrbot.core.db.vec_db.document_storage import DocumentStorage
    from astrbot.core.knowledge_base.kb_db_sqlite import KBSQLiteDatabase
    from astrbot.core.knowledge_base.models import KnowledgeBase

    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "astrbot.core.backup.exporter.get_backup_directories", lambda: {}
    )
    kb_id = "unloaded-kb"
    kb_root = tmp_path / "kb_root"
    kb_root.mkdir()
    kb_dir = kb_root / kb_id
    kb_dir.mkdir()
    storage = DocumentStorage(str(kb_dir / "doc.db"))
    await storage.initialize()
    try:
        await storage.insert_document(
            doc_id="doc-1",
            text="stored text",
            metadata={"source": "test"},
            integer_id=1,
        )
    finally:
        await storage.close()
    (kb_dir / "index.npz").write_bytes(b"exact-index")
    media_file = kb_dir / "medias" / kb_id / "doc-1" / "image.png"
    media_file.parent.mkdir(parents=True)
    media_file.write_bytes(b"png")
    source_file = kb_dir / "files" / kb_id / "doc-1"
    source_file.parent.mkdir(parents=True)
    source_file.write_bytes(b"source-blob")

    db = KBSQLiteDatabase(str(kb_root / "kb.db"))
    await db.initialize()
    try:
        async with db.get_db() as session, session.begin():
            session.add(KnowledgeBase(kb_id=kb_id, kb_name="Unloaded KB"))

        exporter = AstrBotExporter(
            main_db=MagicMock(),
            kb_manager=SimpleNamespace(kb_insts={}, kb_db=db),
            config_path=str(tmp_path / "missing-config.json"),
        )
        exporter._export_main_database = AsyncMock(return_value={})
        zip_path = await exporter.export_all(output_dir=str(tmp_path / "backups"))
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
            documents = json.loads(zf.read(f"databases/kb_{kb_id}/documents.json"))
            manifest = json.loads(zf.read("manifest.json"))
        assert f"databases/kb_{kb_id}/documents.json" in names
        assert f"databases/kb_{kb_id}/index.npz" in names
        assert f"files/kb_media/{kb_id}/medias/{kb_id}/doc-1/image.png" in names
        assert f"files/kb_files/{kb_id}/doc-1" in names
        assert [doc["doc_id"] for doc in documents["documents"]] == ["doc-1"]
        assert manifest["has_knowledge_bases"] is True
        assert manifest["tables"]["kb_documents"] == {kb_id: "documents"}
        assert manifest["files"]["kb_media"] == {kb_id: ["image.png"]}

        from astrbot.core.backup.exporter import AstrBotExporter as ExporterCls

        ready_exporter = ExporterCls.__new__(ExporterCls)
        with pytest.raises(FileNotFoundError, match="doc.db"):
            await ready_exporter._export_kb_documents(
                None, kb_dir=tmp_path / "missing-kb", expect_documents=True
            )
    finally:
        await db.close()


def test_resolve_safe_kb_dir_rejects_symlinks_and_reserved_names(tmp_path):
    from astrbot.core.backup.constants import resolve_safe_kb_dir

    root = tmp_path / "kbs"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    if os.name != "nt":
        (root / "link").symlink_to(outside, target_is_directory=True)
        assert resolve_safe_kb_dir(root, "link") is None
    for reserved in (
        "kb.db",
        "kb.db-wal",
        "kb.db-shm",
        "kb.db-journal",
        "../escape",
        "a/b",
        "",
        None,
    ):
        assert resolve_safe_kb_dir(root, reserved) is None
    assert resolve_safe_kb_dir(root, "valid-id_1") == (root / "valid-id_1").resolve()


@pytest.mark.asyncio
async def test_clear_kb_data_removes_stale_kb_dirs_and_preserves_sidecars(tmp_path):
    class _Begin:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class _Result:
        def scalars(self):
            return self

        def all(self):
            return [SimpleNamespace(kb_id="known-kb")]

    class _Session:
        def begin(self):
            return _Begin()

        async def execute(self, _statement):
            return _Result()

    class _SessionContext:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *_args):
            return False

    root = tmp_path / "kb_root"
    root.mkdir()
    kb_db = SimpleNamespace(
        db_path=str(root / "kb.db"),
        get_db=lambda: _SessionContext(),
    )
    for name in ("kb.db", "kb.db-wal", "kb.db-shm", "kb.db-journal"):
        (root / name).write_bytes(b"sqlite")
    stale_doc = root / "stale-doc-kb"
    stale_doc.mkdir()
    (stale_doc / "doc.db").write_bytes(b"old")
    stale_index = root / "stale-index-kb"
    stale_index.mkdir()
    (stale_index / "index.faiss").write_bytes(b"old")
    known_dir = root / "known-kb"
    known_dir.mkdir()
    unrelated = root / "unrelated"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("keep", encoding="utf-8")
    unmarked = root / "unmarked-dir"
    unmarked.mkdir()

    manager = SimpleNamespace(kb_db=kb_db, kb_insts={})
    importer = AstrBotImporter(main_db=MagicMock(), kb_manager=manager)
    await importer._clear_kb_data()

    assert not stale_doc.exists()
    assert not stale_index.exists()
    assert not known_dir.exists()
    assert unrelated.is_dir()
    assert (unrelated / "keep.txt").is_file()
    assert unmarked.is_dir()
    for name in ("kb.db", "kb.db-wal", "kb.db-shm", "kb.db-journal"):
        assert (root / name).is_file()


@pytest.mark.asyncio
async def test_kb_media_import_only_restores_medias_subtree(tmp_path):
    kb_id = "kb-media"
    zip_path = tmp_path / "media.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(f"files/kb_media/{kb_id}/doc.db", b"evil")
        zf.writestr(f"files/kb_media/{kb_id}/index.faiss", b"evil")
        zf.writestr(f"files/kb_media/{kb_id}/medias/{kb_id}/doc-1/pic.png", b"png")
    kb_dir = tmp_path / "restored" / kb_id
    kb_dir.mkdir(parents=True)
    importer = AstrBotImporter.__new__(AstrBotImporter)
    result = ImportResult()
    with zipfile.ZipFile(zip_path) as zf:
        await importer._import_single_kb_media_files(zf, kb_id, kb_dir, result)

    assert not (kb_dir / "doc.db").exists()
    assert not (kb_dir / "index.faiss").exists()
    restored = kb_dir / "medias" / kb_id / "doc-1" / "pic.png"
    assert restored.read_bytes() == b"png"
    assert result.errors == []


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs extra privileges")
async def test_kb_media_import_rejects_symlinked_medias_root(tmp_path):
    kb_id = "kb-link"
    outside = tmp_path / "outside"
    outside.mkdir()
    kb_dir = tmp_path / "restored" / kb_id
    kb_dir.mkdir(parents=True)
    (kb_dir / "medias").symlink_to(outside, target_is_directory=True)
    zip_path = tmp_path / "media.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(f"files/kb_media/{kb_id}/medias/{kb_id}/doc-1/pic.png", b"png")
    importer = AstrBotImporter.__new__(AstrBotImporter)
    result = ImportResult()
    with zipfile.ZipFile(zip_path) as zf:
        await importer._import_single_kb_media_files(zf, kb_id, kb_dir, result)

    assert not (outside / kb_id / "doc-1" / "pic.png").exists()


def test_generate_manifest_sets_config_and_kb_content_flags(
    mock_main_db, mock_kb_manager, tmp_path
):
    exporter = AstrBotExporter(
        main_db=mock_main_db,
        kb_manager=mock_kb_manager,
        config_path=str(tmp_path / "missing-config.json"),
    )
    manifest = exporter._generate_manifest(
        {},
        {"knowledge_bases": [], "kb_documents": [], "kb_media": []},
        {},
    )
    assert manifest["has_config"] is False
    assert manifest["has_knowledge_bases"] is False

    exporter._add_checksum("config/cmd_config.json", "{}")
    manifest = exporter._generate_manifest(
        {},
        {
            "knowledge_bases": [{"kb_id": "kb1"}],
            "kb_documents": [],
            "kb_media": [],
        },
        {},
    )
    assert manifest["has_config"] is True
    assert manifest["has_knowledge_bases"] is True


@pytest.mark.asyncio
async def test_pre_check_infers_content_flags_for_older_manifests(
    tmp_path, mock_main_db
):
    zip_path = tmp_path / "older.zip"
    manifest = {
        "version": BACKUP_MANIFEST_VERSION,
        "astrbot_version": VERSION,
        "tables": {},
    }
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("config/cmd_config.json", "{}")
        zf.writestr("databases/kb_kb1/documents.json", "{}")

    result = AstrBotImporter(main_db=mock_main_db).pre_check(str(zip_path))
    assert result.valid is True
    assert result.backup_summary["has_config"] is True
    assert result.backup_summary["has_knowledge_bases"] is True

    explicit_zip = tmp_path / "explicit.zip"
    explicit_manifest = {
        "version": BACKUP_MANIFEST_VERSION,
        "astrbot_version": VERSION,
        "tables": {},
        "has_config": False,
        "has_knowledge_bases": False,
    }
    with zipfile.ZipFile(explicit_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(explicit_manifest))
        zf.writestr("config/cmd_config.json", "{}")
    explicit = AstrBotImporter(main_db=mock_main_db).pre_check(str(explicit_zip))
    assert explicit.valid is True
    assert explicit.backup_summary["has_config"] is False
    assert explicit.backup_summary["has_knowledge_bases"] is False

    invalid_zip = tmp_path / "invalid-flags.zip"
    invalid_manifest = {
        "version": BACKUP_MANIFEST_VERSION,
        "astrbot_version": VERSION,
        "tables": {},
        "has_knowledge_bases": "yes",
    }
    with zipfile.ZipFile(invalid_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(invalid_manifest))
    invalid = AstrBotImporter(main_db=mock_main_db).pre_check(str(invalid_zip))
    assert invalid.valid is False
    assert "boolean" in invalid.error


@pytest.mark.asyncio
async def test_replace_rejects_payload_missing_manifest_declared_tables(
    tmp_path, monkeypatch
):
    """A payload missing manifest-declared tables must not wipe existing rows."""
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    db = SQLiteDatabase(str(tmp_path / "main.db"))
    await db.initialize()
    try:
        async with db.get_db() as session, session.begin():
            session.add(
                UmoAlias(
                    umo="aiocqhttp:GroupMessage:1",
                    creator_sender_id="sender-1",
                )
            )

        zip_path = tmp_path / "missing-declared-table.zip"
        manifest = {
            "version": BACKUP_MANIFEST_VERSION,
            "astrbot_version": VERSION,
            "tables": {"main_db": ["umo_aliases", "preferences"]},
        }
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))
            zf.writestr("databases/main_db.json", json.dumps({"preferences": []}))

        importer = AstrBotImporter(
            main_db=db, config_path=str(tmp_path / "cmd_config.json")
        )
        result = await importer.import_all(str(zip_path))

        assert result.success is False
        assert "导入主数据库失败" in result.errors
        async with db.get_db() as session:
            rows = (await session.execute(select(UmoAlias))).scalars().all()
        assert [row.umo for row in rows] == ["aiocqhttp:GroupMessage:1"]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_import_accepts_null_directories_manifest_field(
    tmp_path, monkeypatch, mock_main_db
):
    """An explicit null directories field is treated as an empty directory list."""
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    zip_path = tmp_path / "null-directories.zip"
    manifest = {
        "version": BACKUP_MANIFEST_VERSION,
        "astrbot_version": VERSION,
        "tables": {"main_db": ["umo_aliases"]},
        "directories": None,
    }
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("databases/main_db.json", json.dumps({"umo_aliases": []}))

    importer = AstrBotImporter(
        main_db=mock_main_db, config_path=str(tmp_path / "cmd_config.json")
    )
    pre = importer.pre_check(str(zip_path))
    assert pre.valid is True
    assert pre.backup_summary["directories"] == []

    result = await importer.import_all(str(zip_path))
    assert result.success is True
    assert result.imported_directories == {}

    invalid_zip = tmp_path / "invalid-directories.zip"
    invalid_manifest = {**manifest, "directories": "plugins"}
    with zipfile.ZipFile(invalid_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(invalid_manifest))
        zf.writestr("databases/main_db.json", json.dumps({"umo_aliases": []}))
    invalid = importer.pre_check(str(invalid_zip))
    assert invalid.valid is False
