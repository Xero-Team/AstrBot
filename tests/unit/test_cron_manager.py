"""Tests for CronJobManager."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
from astrbot.core.auth.models import Resource
from astrbot.core.auth.service import AuthorizationService
from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.cron.manager import (
    CronJobManager,
    CronJobSchedulingError,
    _normalize_crontab_day_of_week,
)
from astrbot.core.db.po import CronJob
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.tools.function_tool_manager import FunctionToolManager
from astrbot.core.utils.active_event_registry import ActiveEventRegistry


@pytest.fixture
def mock_db():
    """Create a mock database."""
    db = MagicMock()
    db.create_cron_job = AsyncMock()
    db.get_cron_job = AsyncMock()
    db.update_cron_job = AsyncMock()
    db.delete_cron_job = AsyncMock()
    db.list_cron_jobs = AsyncMock(return_value=[])
    return db


@pytest.fixture
def mock_context():
    """Create a mock Context."""
    ctx = MagicMock()
    ctx.get_config = MagicMock(return_value={})
    ctx.conversation_manager = MagicMock()
    return ctx


@pytest.fixture
def cron_manager(mock_db):
    """Create a CronJobManager instance."""
    return CronJobManager(mock_db)


@pytest.fixture
def sample_cron_job():
    """Create a sample CronJob."""
    return CronJob(
        job_id="test-job-id",
        name="Test Job",
        job_type="basic",
        cron_expression="0 9 * * *",
        timezone="UTC",
        payload={"key": "value"},
        description="A test job",
        enabled=True,
        persistent=True,
        run_once=False,
        status="pending",
    )


class TestCronJobManagerInit:
    """Tests for CronJobManager initialization."""

    def test_init(self, mock_db):
        """Test CronJobManager initialization."""
        manager = CronJobManager(mock_db)

        assert manager.db == mock_db
        assert manager._basic_handlers == {}
        assert manager._background_tasks == set()
        assert manager._started is False
        assert manager._db_synced is False


class TestCronJobManagerStart:
    """Tests for CronJobManager.start method."""

    @pytest.mark.asyncio
    async def test_start(self, cron_manager, mock_db, mock_context):
        """Test starting the cron manager."""
        mock_db.list_cron_jobs.return_value = []

        await cron_manager.start(mock_context)

        assert cron_manager._started is True
        assert cron_manager.ctx == mock_context

    @pytest.mark.asyncio
    async def test_start_idempotent(self, cron_manager, mock_db, mock_context):
        """Test that start is idempotent."""
        mock_db.list_cron_jobs.return_value = []

        await cron_manager.start(mock_context)
        await cron_manager.start(mock_context)

        # Should only sync once
        assert mock_db.list_cron_jobs.call_count == 1

    @pytest.mark.asyncio
    async def test_start_resyncs_after_shutdown(
        self, cron_manager, mock_db, mock_context
    ):
        """Restarting the manager must reload persistent jobs from the DB."""
        mock_db.list_cron_jobs.return_value = []

        await cron_manager.start(mock_context)
        await cron_manager.shutdown()

        assert cron_manager._started is False
        assert cron_manager._db_synced is False

        await cron_manager.start(mock_context)

        assert mock_db.list_cron_jobs.call_count == 2
        assert cron_manager._started is True
        assert cron_manager._db_synced is True
        await cron_manager.shutdown()

    @pytest.mark.asyncio
    async def test_start_syncs_after_scheduler_started_early(
        self, cron_manager, mock_db, mock_context, sample_cron_job
    ):
        """An early scheduler start must not suppress the later DB sync."""
        mock_db.create_cron_job.return_value = sample_cron_job
        mock_db.list_cron_jobs.return_value = [sample_cron_job]

        await cron_manager.add_basic_job(
            name="Early Job",
            cron_expression="0 9 * * *",
            handler=MagicMock(),
            enabled=True,
            persistent=False,
        )
        await cron_manager.start(mock_context)

        assert cron_manager._started is True
        assert cron_manager._db_synced is True
        assert cron_manager.scheduler.get_job(sample_cron_job.job_id) is not None
        assert mock_db.list_cron_jobs.call_count == 1
        await cron_manager.shutdown()


class TestCronJobManagerShutdown:
    """Tests for CronJobManager.shutdown method."""

    @pytest.mark.asyncio
    async def test_shutdown(self, cron_manager, mock_db, mock_context):
        """Test shutting down the cron manager."""
        mock_db.list_cron_jobs.return_value = []
        await cron_manager.start(mock_context)

        await cron_manager.shutdown()

        assert cron_manager._started is False

    @pytest.mark.asyncio
    async def test_shutdown_when_not_started(self, cron_manager):
        """Test shutdown when not started."""
        # Should not raise
        await cron_manager.shutdown()

    @pytest.mark.asyncio
    async def test_shutdown_cancels_tracked_background_tasks(
        self, cron_manager, mock_db, mock_context
    ):
        """Test shutdown cancels tracked background tasks."""
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocked_update(*args, **kwargs):
            del args, kwargs
            started.set()
            await release.wait()

        mock_db.list_cron_jobs.return_value = []
        mock_db.update_cron_job.side_effect = blocked_update
        await cron_manager.start(mock_context)

        cron_manager._schedule_job(
            CronJob(
                job_id="tracked-job",
                name="Tracked Job",
                job_type="basic",
                cron_expression="0 9 * * *",
                timezone="UTC",
                enabled=True,
                persistent=True,
                run_once=False,
            )
        )
        await started.wait()
        assert cron_manager._background_tasks

        await cron_manager.shutdown()

        assert cron_manager._background_tasks == set()


class TestAddBasicJob:
    """Tests for add_basic_job method."""

    @pytest.mark.asyncio
    async def test_add_basic_job(self, cron_manager, mock_db, sample_cron_job):
        """Test adding a basic cron job."""
        mock_db.create_cron_job.return_value = sample_cron_job

        handler = MagicMock()

        result = await cron_manager.add_basic_job(
            name="Test Job",
            cron_expression="0 9 * * *",
            handler=handler,
            description="A test job",
            enabled=True,
        )

        assert result == sample_cron_job
        assert sample_cron_job.job_id in cron_manager._basic_handlers
        mock_db.create_cron_job.assert_called_once()

    @pytest.mark.asyncio
    async def test_add_basic_job_disabled(self, cron_manager, mock_db, sample_cron_job):
        """Test adding a disabled basic cron job."""
        sample_cron_job.enabled = False
        mock_db.create_cron_job.return_value = sample_cron_job

        handler = MagicMock()

        result = await cron_manager.add_basic_job(
            name="Test Job",
            cron_expression="0 9 * * *",
            handler=handler,
            enabled=False,
        )

        assert result == sample_cron_job
        assert sample_cron_job.job_id in cron_manager._basic_handlers

    @pytest.mark.asyncio
    async def test_add_basic_job_with_timezone(
        self, cron_manager, mock_db, sample_cron_job
    ):
        """Test adding a basic job with timezone."""
        mock_db.create_cron_job.return_value = sample_cron_job

        handler = MagicMock()

        await cron_manager.add_basic_job(
            name="Test Job",
            cron_expression="0 9 * * *",
            handler=handler,
            timezone="Asia/Shanghai",
        )

        mock_db.create_cron_job.assert_called_once()
        call_kwargs = mock_db.create_cron_job.call_args.kwargs
        assert call_kwargs["timezone"] == "Asia/Shanghai"


class TestAddActiveJob:
    """Tests for add_active_job method."""

    @pytest.mark.asyncio
    async def test_add_active_job(self, cron_manager, mock_db, sample_cron_job):
        """Test adding an active agent cron job."""
        sample_cron_job.job_type = "active_agent"
        mock_db.create_cron_job.return_value = sample_cron_job

        result = await cron_manager.add_active_job(
            name="Test Active Job",
            cron_expression="0 9 * * *",
            payload={"session": "test:group:123"},
        )

        assert result == sample_cron_job
        mock_db.create_cron_job.assert_called_once()

    @pytest.mark.asyncio
    async def test_add_active_job_run_once(
        self, cron_manager, mock_db, sample_cron_job
    ):
        """Test adding a run-once active job with an invalid returned job."""
        sample_cron_job.job_type = "active_agent"
        sample_cron_job.run_once = True
        mock_db.create_cron_job.return_value = sample_cron_job

        run_at = datetime.now(UTC) + timedelta(days=30)

        with pytest.raises(CronJobSchedulingError, match="Invalid isoformat string"):
            await cron_manager.add_active_job(
                name="Test Run Once Job",
                cron_expression=None,
                payload={"session": "test:group:123"},
                run_once=True,
                run_at=run_at,
            )

        call_kwargs = mock_db.create_cron_job.call_args.kwargs
        assert call_kwargs["run_once"] is True
        assert call_kwargs["payload"]["run_at"] == run_at.isoformat()


class TestUpdateJob:
    """Tests for update_job method."""

    @pytest.mark.asyncio
    async def test_update_job(self, cron_manager, mock_db, sample_cron_job):
        """Test updating a cron job."""
        updated_job = CronJob(
            job_id="test-job-id",
            name="Updated Job",
            job_type="basic",
            cron_expression="0 10 * * *",
            enabled=False,  # Disabled to avoid scheduling
        )
        mock_db.get_cron_job.return_value = sample_cron_job
        mock_db.update_cron_job.return_value = updated_job

        result = await cron_manager.update_job("test-job-id", name="Updated Job")

        assert result == updated_job
        mock_db.update_cron_job.assert_called()

    @pytest.mark.asyncio
    async def test_update_job_not_found(self, cron_manager, mock_db):
        """Test updating a non-existent job."""
        mock_db.get_cron_job.return_value = None
        mock_db.update_cron_job.return_value = None

        result = await cron_manager.update_job("non-existent", name="Updated")

        assert result is None
        mock_db.update_cron_job.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_job_rejects_invalid_schedule_before_write(
        self, cron_manager, mock_db, sample_cron_job
    ):
        mock_db.get_cron_job.return_value = sample_cron_job

        with pytest.raises(CronJobSchedulingError):
            await cron_manager.update_job("test-job-id", cron_expression="not a cron")

        mock_db.update_cron_job.assert_not_called()


class TestDeleteJob:
    """Tests for delete_job method."""

    @pytest.mark.asyncio
    async def test_delete_job(self, cron_manager, mock_db):
        """Test deleting a cron job."""
        cron_manager._basic_handlers["test-job-id"] = MagicMock()

        await cron_manager.delete_job("test-job-id")

        mock_db.delete_cron_job.assert_called_once_with("test-job-id")
        assert "test-job-id" not in cron_manager._basic_handlers

    @pytest.mark.asyncio
    async def test_run_started_during_delete_does_not_execute(
        self, cron_manager, mock_db
    ):
        """A run that begins while deletion is in flight must not execute."""
        job = CronJob(
            job_id="deleting-job",
            name="Deleting",
            job_type="active_agent",
            cron_expression="0 9 * * *",
            enabled=True,
            persistent=True,
        )
        mock_db.get_cron_job.return_value = job
        run = AsyncMock()
        cron_manager._run_active_agent_job = run
        deleting = asyncio.Event()
        release = asyncio.Event()
        deleted: list[str] = []

        async def slow_delete(job_id: str) -> None:
            deleting.set()
            await release.wait()
            deleted.append(job_id)

        mock_db.delete_cron_job.side_effect = slow_delete
        delete_task = asyncio.create_task(cron_manager.delete_job(job.job_id))
        await deleting.wait()

        await asyncio.wait_for(cron_manager._run_job(job.job_id), 1)

        run.assert_not_awaited()
        assert cron_manager._running_tasks == {}
        release.set()
        await asyncio.wait_for(delete_task, 1)
        assert deleted == [job.job_id]
        assert cron_manager._deleting_jobs == {}


class TestListJobs:
    """Tests for list_jobs method."""

    @pytest.mark.asyncio
    async def test_list_all_jobs(self, cron_manager, mock_db, sample_cron_job):
        """Test listing all jobs."""
        mock_db.list_cron_jobs.return_value = [sample_cron_job]

        result = await cron_manager.list_jobs()

        assert len(result) == 1
        mock_db.list_cron_jobs.assert_called_once_with(None)

    @pytest.mark.asyncio
    async def test_list_jobs_by_type(self, cron_manager, mock_db, sample_cron_job):
        """Test listing jobs by type."""
        mock_db.list_cron_jobs.return_value = [sample_cron_job]

        result = await cron_manager.list_jobs(job_type="basic")

        assert len(result) == 1
        mock_db.list_cron_jobs.assert_called_once_with("basic")


class TestSyncFromDb:
    """Tests for sync_from_db method."""

    @pytest.mark.asyncio
    async def test_sync_from_db_empty(self, cron_manager, mock_db):
        """Test syncing from empty database."""
        mock_db.list_cron_jobs.return_value = []

        await cron_manager.sync_from_db()

        mock_db.list_cron_jobs.assert_called_once()

    @pytest.mark.asyncio
    async def test_sync_from_db_skips_disabled(
        self, cron_manager, mock_db, sample_cron_job
    ):
        """Test that sync skips disabled jobs."""
        sample_cron_job.enabled = False
        mock_db.list_cron_jobs.return_value = [sample_cron_job]

        with patch.object(cron_manager, "_schedule_job") as mock_schedule:
            await cron_manager.sync_from_db()

        mock_db.list_cron_jobs.assert_called_once()
        mock_schedule.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_from_db_skips_non_persistent(
        self, cron_manager, mock_db, sample_cron_job
    ):
        """Test that sync skips non-persistent jobs."""
        sample_cron_job.persistent = False
        mock_db.list_cron_jobs.return_value = [sample_cron_job]

        with patch.object(cron_manager, "_schedule_job") as mock_schedule:
            await cron_manager.sync_from_db()

        mock_db.list_cron_jobs.assert_called_once()
        mock_schedule.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_from_db_basic_without_handler(
        self, cron_manager, mock_db, sample_cron_job
    ):
        """Test that sync warns for basic jobs without handlers."""
        mock_db.list_cron_jobs.return_value = [sample_cron_job]

        with patch("astrbot.core.cron.manager.logger") as mock_logger:
            await cron_manager.sync_from_db()

        mock_logger.warning.assert_called()


class TestRemoveScheduled:
    """Tests for _remove_scheduled method."""

    @pytest.mark.asyncio
    async def test_remove_scheduled_existing(self, cron_manager, mock_context):
        """Test removing a scheduled job."""
        # Start the scheduler first
        job = CronJob(
            job_id="test-job-id",
            name="Test",
            job_type="active_agent",
            cron_expression="0 9 * * *",
            enabled=True,
            persistent=True,
        )
        mock_db = cron_manager.db
        mock_db.list_cron_jobs = AsyncMock(return_value=[job])
        await cron_manager.start(mock_context)

        # Then remove it
        cron_manager._remove_scheduled("test-job-id")

        # Should not raise

    def test_remove_scheduled_nonexistent(self, cron_manager):
        """Test removing a non-existent job."""
        # Should not raise
        cron_manager._remove_scheduled("non-existent")


class TestScheduleJob:
    """Tests for _schedule_job method."""

    def test_normalize_crontab_day_of_week(self):
        """Test standard crontab weekday numbers are normalized."""
        assert _normalize_crontab_day_of_week("0") == "sun"
        assert _normalize_crontab_day_of_week("7") == "sun"
        assert _normalize_crontab_day_of_week("1-5") == "mon,tue,wed,thu,fri"
        assert _normalize_crontab_day_of_week("*/2") == "sun,tue,thu,sat"
        assert _normalize_crontab_day_of_week("0-6") == "*"
        assert _normalize_crontab_day_of_week("mon-fri") == "mon-fri"

    @pytest.mark.asyncio
    async def test_schedule_job_basic(
        self, cron_manager, sample_cron_job, mock_context
    ):
        """Test scheduling a basic job."""
        mock_db = cron_manager.db
        mock_db.list_cron_jobs = AsyncMock(return_value=[])
        mock_db.update_cron_job = AsyncMock()
        await cron_manager.start(mock_context)
        cron_manager._schedule_job(sample_cron_job)

        # Verify job was added to scheduler
        assert cron_manager.scheduler.get_job("test-job-id") is not None

    @pytest.mark.asyncio
    async def test_schedule_job_uses_standard_crontab_weekday_numbers(
        self, cron_manager, sample_cron_job, mock_context
    ):
        """Test Sunday=0 crontab jobs are scheduled for Sunday."""
        sample_cron_job.cron_expression = "0 9 * * 0"
        sample_cron_job.timezone = "Asia/Shanghai"
        mock_db = cron_manager.db
        mock_db.list_cron_jobs = AsyncMock(return_value=[])
        mock_db.update_cron_job = AsyncMock()

        await cron_manager.start(mock_context)
        cron_manager._schedule_job(sample_cron_job)

        aps_job = cron_manager.scheduler.get_job("test-job-id")
        assert aps_job is not None
        next_fire_time = aps_job.trigger.get_next_fire_time(
            None,
            datetime(2026, 6, 22, tzinfo=ZoneInfo("Asia/Shanghai")),
        )
        assert next_fire_time == datetime(
            2026, 6, 28, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai")
        )

    @pytest.mark.asyncio
    async def test_schedule_job_with_timezone(
        self, cron_manager, sample_cron_job, mock_context
    ):
        """Test scheduling a job with timezone."""
        sample_cron_job.timezone = "America/New_York"
        mock_db = cron_manager.db
        mock_db.list_cron_jobs = AsyncMock(return_value=[])
        mock_db.update_cron_job = AsyncMock()
        await cron_manager.start(mock_context)
        cron_manager._schedule_job(sample_cron_job)

        assert cron_manager.scheduler.get_job("test-job-id") is not None

    @pytest.mark.asyncio
    async def test_schedule_job_invalid_timezone(
        self, cron_manager, sample_cron_job, mock_context
    ):
        """Test scheduling a job with invalid timezone."""
        sample_cron_job.timezone = "Invalid/Timezone"
        mock_db = cron_manager.db
        mock_db.list_cron_jobs = AsyncMock(return_value=[])
        mock_db.update_cron_job = AsyncMock()

        with patch("astrbot.core.cron.manager.logger") as mock_logger:
            await cron_manager.start(mock_context)
            cron_manager._schedule_job(sample_cron_job)

        # Should still schedule with system timezone
        assert cron_manager.scheduler.get_job("test-job-id") is not None
        mock_logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_schedule_job_run_once(self, cron_manager, mock_context):
        """Test scheduling a run-once job."""
        future_date = datetime.now(UTC) + timedelta(days=30)
        job = CronJob(
            job_id="run-once-job",
            name="Run Once",
            job_type="active_agent",
            cron_expression=None,
            enabled=True,
            run_once=True,
            payload={"run_at": future_date.isoformat()},
        )
        mock_db = cron_manager.db
        mock_db.list_cron_jobs = AsyncMock(return_value=[])
        mock_db.update_cron_job = AsyncMock()
        await cron_manager.start(mock_context)
        cron_manager._schedule_job(job)

        assert cron_manager.scheduler.get_job("run-once-job") is not None

    @pytest.mark.asyncio
    async def test_schedule_job_tracks_next_run_update_task(
        self, cron_manager, sample_cron_job, mock_context
    ):
        """Test scheduling keeps a strong reference to the next-run update task."""
        started = asyncio.Event()
        release = asyncio.Event()
        mock_db = cron_manager.db
        mock_db.list_cron_jobs = AsyncMock(return_value=[])

        async def blocked_update(*args, **kwargs):
            del args, kwargs
            started.set()
            await release.wait()

        mock_db.update_cron_job = AsyncMock(side_effect=blocked_update)
        await cron_manager.start(mock_context)

        cron_manager._schedule_job(sample_cron_job)
        await started.wait()
        assert cron_manager._background_tasks

        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert cron_manager._background_tasks == set()


class TestRunJob:
    """Tests for _run_job method."""

    @pytest.mark.asyncio
    async def test_run_job_disabled(self, cron_manager, mock_db, sample_cron_job):
        """Test running a disabled job."""
        sample_cron_job.enabled = False
        mock_db.get_cron_job.return_value = sample_cron_job

        await cron_manager._run_job("test-job-id")

        # Should not update status
        mock_db.update_cron_job.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_job_not_found(self, cron_manager, mock_db):
        """Test running a non-existent job."""
        mock_db.get_cron_job.return_value = None

        await cron_manager._run_job("non-existent")

        # Should not update status
        mock_db.update_cron_job.assert_not_called()

    @pytest.mark.asyncio
    async def test_active_agent_job_records_completed_status(
        self, cron_manager, mock_db
    ):
        job = CronJob(
            job_id="active-job",
            name="Active",
            job_type="active_agent",
            cron_expression="0 9 * * *",
            enabled=True,
            persistent=True,
        )
        mock_db.get_cron_job.return_value = job
        cron_manager._run_active_agent_job = AsyncMock()

        await cron_manager._run_job(job.job_id)

        assert (
            mock_db.update_cron_job.await_args_list[-1].kwargs["status"] == "completed"
        )
        assert mock_db.update_cron_job.await_args_list[-1].kwargs["last_error"] is None

    @pytest.mark.asyncio
    async def test_active_agent_job_redacts_failed_status(self, cron_manager, mock_db):
        job = CronJob(
            job_id="active-job",
            name="Active",
            job_type="active_agent",
            cron_expression="0 9 * * *",
            enabled=True,
            persistent=True,
        )
        mock_db.get_cron_job.return_value = job
        cron_manager._run_active_agent_job = AsyncMock(
            side_effect=RuntimeError(
                "Bearer secret-token https://example.test/key /private/data"
            )
        )

        await cron_manager._run_job(job.job_id)

        final_update = mock_db.update_cron_job.await_args_list[-1].kwargs
        assert final_update["status"] == "failed"
        assert "secret-token" not in final_update["last_error"]
        assert "example.test" not in final_update["last_error"]
        assert "/private/data" not in final_update["last_error"]

    @pytest.mark.asyncio
    async def test_failed_job_sanitizes_job_id_before_logging(
        self, cron_manager, mock_db
    ):
        job = CronJob(
            job_id="active-job",
            name="Active",
            job_type="active_agent",
            cron_expression="0 9 * * *",
            enabled=True,
            persistent=True,
        )
        mock_db.get_cron_job.return_value = job
        cron_manager._run_active_agent_job = AsyncMock(
            side_effect=RuntimeError("failed")
        )

        with patch("astrbot.core.cron.manager.logger") as mock_logger:
            await cron_manager._run_job("active-job\r\nforged-entry")

        logged_job_id = mock_logger.error.call_args.args[1]
        assert logged_job_id == "active-jobforged-entry"
        assert "\r" not in logged_job_id
        assert "\n" not in logged_job_id

    @pytest.mark.asyncio
    async def test_duplicate_run_is_skipped_and_logs_a_sanitized_job_id(
        self, cron_manager
    ):
        started = asyncio.Event()
        release = asyncio.Event()
        runs: list[str] = []

        async def fake_run_once(job_id: str, **_kwargs) -> None:
            runs.append(job_id)
            started.set()
            await release.wait()

        cron_manager._run_job_once = fake_run_once
        job_id = "active-job\r\nforged-entry"

        first = asyncio.create_task(cron_manager._run_job(job_id))
        await started.wait()

        with patch("astrbot.core.cron.manager.logger") as mock_logger:
            await cron_manager._run_job(job_id)

        release.set()
        await first

        assert runs == [job_id]
        logged_job_id = mock_logger.warning.call_args.args[1]
        assert logged_job_id == "active-jobforged-entry"
        assert cron_manager._running_job_ids == set()


class TestRunBasicJob:
    """Tests for _run_basic_job method."""

    @pytest.mark.asyncio
    async def test_run_basic_job_sync_handler(self, cron_manager, sample_cron_job):
        """Test running a basic job with sync handler."""
        handler = MagicMock(return_value=None)
        cron_manager._basic_handlers["test-job-id"] = handler
        sample_cron_job.payload = {"arg1": "value1"}

        await cron_manager._run_basic_job(sample_cron_job)

        handler.assert_called_once_with(arg1="value1")

    @pytest.mark.asyncio
    async def test_run_basic_job_async_handler(self, cron_manager, sample_cron_job):
        """Test running a basic job with async handler."""
        async_handler = AsyncMock()
        cron_manager._basic_handlers["test-job-id"] = async_handler
        sample_cron_job.payload = {}

        await cron_manager._run_basic_job(sample_cron_job)

        async_handler.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_basic_job_no_handler(self, cron_manager, sample_cron_job):
        """Test running a basic job without handler."""
        sample_cron_job.job_id = "no-handler-job"

        with pytest.raises(RuntimeError, match="handler not found"):
            await cron_manager._run_basic_job(sample_cron_job)


class TestRunActiveAgentJob:
    """Tests for active agent cron job execution."""

    @pytest.mark.asyncio
    async def test_blank_session_job_runs_targetless(self, cron_manager):
        job = CronJob(
            job_id="job-1",
            name="Blank",
            job_type="active_agent",
            cron_expression="0 8 * * *",
            enabled=True,
            persistent=True,
            payload={"session": "", "note": "run"},
        )
        cron_manager._woke_main_agent = AsyncMock()

        await cron_manager._run_active_agent_job(job, datetime(2026, 1, 1, tzinfo=UTC))

        kwargs = cron_manager._woke_main_agent.await_args.kwargs
        assert kwargs["session_str"] == "cron:OtherMessage:job-1"
        assert kwargs["targetless"] is True
        assert kwargs["delivery_session_str"] == ""

    @pytest.mark.asyncio
    async def test_woke_main_agent_passes_history_and_provider_settings(
        self, cron_manager
    ):
        """Test active cron agent keeps structured history and provider settings."""
        provider_settings = {
            "tool_call_timeout": 77,
        }
        ctx = MagicMock()
        ctx.get_config.return_value = {
            "provider_settings": provider_settings,
            "agent_runner": {
                "runner_type": "local",
                "config": {
                    "model": {
                        "fallback_provider_ids": ["fallback-provider"],
                        "request_max_retries": 4,
                    },
                    "misc": {
                        "tool_call_timeout": 77,
                    },
                },
            },
        }
        cron_manager.ctx = ctx

        history = [
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "old answer"},
        ]
        conv = MagicMock()
        conv.history = json.dumps(history)

        class FakeRunner:
            def step_until_done(self, max_step):
                async def gen():
                    if False:
                        yield None

                return gen()

            def get_final_llm_resp(self):
                return None

        captured = {"requests": []}
        started_ats = (
            "2026-10-13T00:00:00+00:00",
            "2026-10-13T01:00:00+00:00",
        )

        async def fake_build_main_agent(*, event, plugin_context, config, req):
            captured["config"] = config
            captured["req"] = req
            captured["requests"].append(req)
            return MagicMock(agent_runner=FakeRunner())

        async def fake_persist_agent_history(*args, **kwargs):
            return None

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
                AsyncMock(return_value=conv),
            ),
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
                side_effect=fake_build_main_agent,
            ),
            patch(
                "astrbot.core.cron.manager.persist_agent_history",
                side_effect=fake_persist_agent_history,
            ),
        ):
            for started_at in started_ats:
                await cron_manager._woke_main_agent(
                    message="run scheduled task",
                    session_str="test:FriendMessage:user123",
                    extras={
                        "cron_job": {
                            "id": "job-1",
                            "note": "see {{prompt}} {keep}",
                            "run_started_at": started_at,
                        },
                        "cron_payload": {},
                    },
                )

        config = captured["config"]
        assert config.tool_call_timeout == 77
        assert config.fallback_provider_ids == ["fallback-provider"]
        assert config.request_max_retries == 4
        assert config.provider_settings == provider_settings
        assert config.computer_use_runtime == "none"
        assert config.llm_safety_mode is True
        request = captured["req"]
        assert "old question" not in request.system_prompt
        assert "old answer" not in request.system_prompt
        assert request.contexts == history
        first, second = captured["requests"]
        assert first.system_prompt == second.system_prompt
        assert first.contexts == second.contexts == history
        assert first.prompt != second.prompt
        for request, started_at in zip(captured["requests"], started_ats, strict=True):
            assert "# CRON JOB CONTEXT" not in request.system_prompt
            assert "run_started_at" not in request.system_prompt
            assert "{{cron_job}}" not in request.prompt
            assert "see {{prompt}} {keep}" in request.prompt
            context, instruction = request.prompt.split("\n\n", 1)
            assert context.startswith("# CRON JOB CONTEXT\n")
            assert (
                "Only messages sent through `send_message_to_user` are delivered "
                "to the user."
            ) in instruction
            assert 'When finished, respond only with "Task complete".' in instruction
            assert (
                "After completing your task, summarize and output your actions "
                "and results."
            ) not in instruction
            job = json.loads(context.split("\n", 2)[2])
            assert job == {
                "id": "job-1",
                "note": "see {{prompt}} {keep}",
                "run_started_at": started_at,
            }
            assert instruction.startswith("You are now responding to a scheduled task.")

    @pytest.mark.asyncio
    async def test_woke_main_agent_honors_explicit_runtime_and_safety_mode(
        self, cron_manager
    ):
        ctx = MagicMock()
        ctx.get_config.return_value = {
            "provider_settings": {"computer_use_runtime": "local"},
            "agent_runner": {"config": {"safety_mode": False}},
        }
        cron_manager.ctx = ctx
        captured = {}

        class FakeRunner:
            def step_until_done(self, max_step):
                async def gen():
                    if False:
                        yield None

                return gen()

            def get_final_llm_resp(self):
                return None

        async def fake_build_main_agent(*, event, plugin_context, config, req):
            captured["config"] = config
            return MagicMock(agent_runner=FakeRunner())

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
                AsyncMock(return_value=MagicMock(history="[]")),
            ),
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
                side_effect=fake_build_main_agent,
            ),
            patch(
                "astrbot.core.cron.manager.persist_agent_history",
                AsyncMock(),
            ),
        ):
            await cron_manager._woke_main_agent(
                message="run scheduled task",
                session_str="test:FriendMessage:user123",
                extras={"cron_job": {"id": "job-1"}, "cron_payload": {}},
            )

        assert captured["config"].computer_use_runtime == "local"
        assert captured["config"].llm_safety_mode is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("session_config", "expected_plugins"),
        [
            ({"plugin_set": ["allowed"]}, ["allowed"]),
            ({"plugin_set": []}, []),
            ({"plugin_set": ["*"]}, None),
            ({}, None),
        ],
        ids=["whitelist", "empty", "wildcard", "default"],
    )
    async def test_woke_main_agent_applies_session_plugin_filters(
        self, cron_manager, session_config, expected_plugins
    ):
        """Test cron agents honor the session plugin_set filter."""
        ctx = MagicMock()
        ctx.get_config.return_value = session_config
        cron_manager.ctx = ctx
        captured = {}

        class FakeRunner:
            def step_until_done(self, max_step):
                async def gen():
                    if False:
                        yield None

                return gen()

            def get_final_llm_resp(self):
                return None

        async def fake_build_main_agent(*, event, plugin_context, config, req):
            captured["event"] = event
            return MagicMock(agent_runner=FakeRunner())

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
                AsyncMock(return_value=MagicMock(history="[]")),
            ),
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
                side_effect=fake_build_main_agent,
            ),
            patch(
                "astrbot.core.cron.manager.persist_agent_history",
                AsyncMock(),
            ),
        ):
            await cron_manager._woke_main_agent(
                message="run scheduled task",
                session_str="test:FriendMessage:user123",
                extras={"cron_job": {"id": "job-1"}, "cron_payload": {}},
            )

        assert captured["event"].plugins_name == expected_plugins

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("misc_config", "expected_max_step"),
        [
            pytest.param({"max_steps": 50}, 50, id="configured"),
            pytest.param({}, 128, id="missing_falls_back_to_default"),
            pytest.param({"max_steps": True}, 128, id="boolean_falls_back_to_default"),
            pytest.param({"max_steps": "50"}, 50, id="numeric_string_coerced"),
            pytest.param({"max_steps": 0}, 1, id="zero_clamped_to_min"),
        ],
    )
    async def test_woke_main_agent_applies_max_agent_step(
        self, cron_manager, misc_config, expected_max_step
    ):
        """Test the cron agent runner receives max_steps from agent_runner config."""

        class _StepCapturingRunner:
            def __init__(self):
                self.captured_max_step = None

            def step_until_done(self, max_step):
                self.captured_max_step = max_step

                async def gen():
                    if False:
                        yield None

                return gen()

            def get_final_llm_resp(self):
                return None

        ctx = MagicMock()
        ctx.get_config.return_value = {
            "provider_settings": {},
            "agent_runner": {
                "runner_type": "local",
                "config": {
                    "misc": dict(misc_config),
                },
            },
        }
        cron_manager.ctx = ctx

        conv = MagicMock()
        conv.history = "[]"
        runner = _StepCapturingRunner()

        async def fake_build_main_agent(*, event, plugin_context, config, req):
            return MagicMock(agent_runner=runner)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
                AsyncMock(return_value=conv),
            ),
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
                side_effect=fake_build_main_agent,
            ),
            patch(
                "astrbot.core.cron.manager.persist_agent_history",
                AsyncMock(),
            ),
        ):
            await cron_manager._woke_main_agent(
                message="run scheduled task",
                session_str="test:FriendMessage:user123",
                extras={"cron_job": {"id": "job-1"}, "cron_payload": {}},
            )

        assert runner.captured_max_step == expected_max_step

    @pytest.mark.asyncio
    async def test_targetless_cron_run_creates_nested_targetless_task(self, tmp_path):
        """A real targetless cron run reaches FutureTaskTool through authorization."""
        db = SQLiteDatabase(str(tmp_path / "cron-authorization.db"))
        await db.initialize()
        authorization = AuthorizationService(db)
        await authorization.start()
        try:
            created = SimpleNamespace(
                job_id="nested-1", name="active_agent_task", next_run_time=None
            )
            tool_cron_mgr = SimpleNamespace(
                add_active_job=AsyncMock(return_value=created),
                get_next_run_time=MagicMock(return_value=None),
            )
            cfg = {
                "provider_settings": {},
                "agent_runner": {"runner_type": "local", "config": {}},
            }
            ctx = SimpleNamespace(
                authorization=authorization,
                astrbot_config_mgr=SimpleNamespace(
                    get_conf_info=lambda _umo: {"id": "default"}
                ),
                active_event_registry=ActiveEventRegistry(),
                conversation_manager=SimpleNamespace(),
                cron_manager=tool_cron_mgr,
                preferences=None,
                get_config=lambda umo=None: cfg,
            )
            manager = CronJobManager(MagicMock())
            manager.ctx = ctx
            captured = {}

            class FakeRunner:
                def step_until_done(self, max_step):
                    async def gen():
                        if False:
                            yield None

                    return gen()

                def get_final_llm_resp(self):
                    return None

            async def fake_build_main_agent(*, event, plugin_context, config, req):
                captured["event"] = event
                return MagicMock(agent_runner=FakeRunner())

            with (
                patch(
                    "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
                    AsyncMock(return_value=MagicMock(history="[]")),
                ),
                patch(
                    "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
                    side_effect=fake_build_main_agent,
                ),
                patch(
                    "astrbot.core.cron.manager.persist_agent_history",
                    AsyncMock(),
                ),
            ):
                await manager._woke_main_agent(
                    message="run internal task",
                    session_str="cron:OtherMessage:job-1",
                    extras={
                        "cron_job": {"id": "job-1"},
                        "cron_payload": {"session": ""},
                    },
                    targetless=True,
                )

            event = captured["event"]
            assert event.targetless is True
            assert event.subject.id == "system:cron"
            assert event.auth_context.source == "cron"
            assert event.resource.config_id == "default"

            tool = FunctionToolManager().get_builtin_tool("future_task")
            run_context = ContextWrapper(
                context=SimpleNamespace(event=event, context=ctx)
            )
            result = "".join(
                [
                    content.text
                    async for item in FunctionToolExecutor.execute(
                        tool,
                        run_context,
                        action="create",
                        cron_expression="0 8 * * *",
                        note="follow up",
                    )
                    for content in item.content
                    if getattr(content, "text", None)
                ]
            )

            assert result.startswith("Scheduled future task nested-1")
            payload = tool_cron_mgr.add_active_job.await_args.kwargs["payload"]
            assert payload["session"] == ""

            high_risk = await authorization.authorize(
                event.subject,
                "tool.file_write",
                Resource.named("tool", "file_write", config_id="default"),
                event.auth_context,
            )
            assert high_risk.allowed is False
            cross_session = await authorization.authorize(
                event.subject,
                "session.send",
                Resource.session("default", "test:FriendMessage:other"),
                event.auth_context,
            )
            assert cross_session.allowed is False
        finally:
            await authorization.close()
            await db.close()

    @pytest.mark.asyncio
    async def test_delivery_cron_sends_to_its_delivery_session(self, tmp_path):
        """A scheduled run with a delivery target may message that session."""
        from astrbot.core.platform.send_result import PlatformSendResult

        db = SQLiteDatabase(str(tmp_path / "cron-delivery.db"))
        await db.initialize()
        authorization = AuthorizationService(db)
        await authorization.start()
        try:
            cfg = {
                "provider_settings": {},
                "agent_runner": {"runner_type": "local", "config": {}},
            }
            ctx = SimpleNamespace(
                authorization=authorization,
                astrbot_config_mgr=SimpleNamespace(
                    get_conf_info=lambda _umo: {"id": "default"}
                ),
                active_event_registry=ActiveEventRegistry(),
                conversation_manager=SimpleNamespace(),
                get_llm_tool_manager=lambda: FunctionToolManager(),
                send_message=AsyncMock(
                    return_value=PlatformSendResult(
                        platform_id="test",
                        success=True,
                        target="user-123",
                        message_count=1,
                    )
                ),
                preferences=None,
                get_config=lambda umo=None: cfg,
            )
            manager = CronJobManager(MagicMock())
            manager.ctx = ctx
            captured = {}

            class FakeRunner:
                def step_until_done(self, max_step):
                    async def gen():
                        if False:
                            yield None

                    return gen()

                def get_final_llm_resp(self):
                    return None

            async def fake_build_main_agent(*, event, plugin_context, config, req):
                captured["event"] = event
                return MagicMock(agent_runner=FakeRunner())

            with (
                patch(
                    "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
                    AsyncMock(return_value=MagicMock(history="[]")),
                ),
                patch(
                    "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
                    side_effect=fake_build_main_agent,
                ),
                patch(
                    "astrbot.core.cron.manager.persist_agent_history",
                    AsyncMock(),
                ),
            ):
                await manager._woke_main_agent(
                    message="send the report",
                    session_str="test:FriendMessage:user-123",
                    extras={"cron_job": {"id": "job-2"}, "cron_payload": {}},
                    delivery_session_str="test:FriendMessage:user-123",
                )

            event = captured["event"]
            assert event.targetless is False
            tool = FunctionToolManager().get_builtin_tool("send_message_to_user")
            run_context = ContextWrapper(
                context=SimpleNamespace(event=event, context=ctx)
            )
            result = "".join(
                [
                    content.text
                    async for item in FunctionToolExecutor.execute(
                        tool,
                        run_context,
                        messages=[{"type": "plain", "text": "report ready"}],
                    )
                    for content in item.content
                    if getattr(content, "text", None)
                ]
            )

            assert result.startswith("Message sent to session")
            sent_session, sent_chain = ctx.send_message.await_args.args
            assert str(sent_session) == "test:FriendMessage:user-123"
            assert sent_chain.get_plain_text() == "report ready"
        finally:
            await authorization.close()
            await db.close()


class TestGetNextRunTime:
    """Tests for _get_next_run_time method."""

    @pytest.mark.asyncio
    async def test_get_next_run_time_existing_job(
        self, cron_manager, sample_cron_job, mock_context
    ):
        """Test getting next run time for existing job."""
        mock_db = cron_manager.db
        mock_db.list_cron_jobs = AsyncMock(return_value=[])
        mock_db.update_cron_job = AsyncMock()
        await cron_manager.start(mock_context)
        cron_manager._schedule_job(sample_cron_job)

        next_run = cron_manager._get_next_run_time("test-job-id")

        assert next_run is not None

    def test_get_next_run_time_nonexistent(self, cron_manager):
        """Test getting next run time for non-existent job."""
        next_run = cron_manager._get_next_run_time("non-existent")

        assert next_run is None


def test_cron_message_event_stamps_explicit_surface():
    event = CronMessageEvent(
        context=MagicMock(),
        session=MessageSession("cron", MessageType.FRIEND_MESSAGE, "user-1"),
        message="hello",
    )

    assert event.get_extra("explicit_surface") is True


def test_shortest_cron_gap_reports_shortest_interval():
    from astrbot.core.cron.manager import shortest_cron_gap

    assert shortest_cron_gap("0 8 * * *") == 86400
    assert shortest_cron_gap("0 * * * *") == 3600
    assert shortest_cron_gap("0 8 * * mon-fri") == 86400
    assert shortest_cron_gap("not a cron") is None


@pytest.mark.asyncio
async def test_active_agent_job_propagates_group_id_to_wake(cron_manager):
    job = CronJob(
        job_id="job-group",
        name="Group task",
        job_type="active_agent",
        cron_expression="0 8 * * *",
        enabled=True,
        persistent=True,
        payload={
            "session": "telegram:GroupMessage:group-1",
            "group_id": "group-1",
            "note": "run in group",
        },
    )
    cron_manager._woke_main_agent = AsyncMock()

    await cron_manager._run_active_agent_job(job, datetime(2026, 1, 1, tzinfo=UTC))

    kwargs = cron_manager._woke_main_agent.await_args.kwargs
    assert kwargs["group_id"] == "group-1"
