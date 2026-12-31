import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from astrbot import logger
from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.runners.base import AgentState
from astrbot.core.agent.tool import ToolSet
from astrbot.core.conversation_mgr import load_sanitized_history
from astrbot.core.cron.events import CronMessageEvent, attach_cron_authorization
from astrbot.core.db.po import CronJob
from astrbot.core.db.protocols import CronStore
from astrbot.core.log import log_context
from astrbot.core.platform.astr_message_event import event_context
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.history_saver import persist_agent_history
from astrbot.core.utils.string_utils import interpolate_placeholders
from astrbot.core.utils.task_utils import cancel_tracked_tasks, create_tracked_task
from astrbot.core.utils.trace import trace_execution

_CRONTAB_WEEKDAY_NAMES = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_CRONTAB_WEEKDAY_PATTERN = re.compile(r"^(?:(\*)|(\d+)(?:-(\d+))?)(?:/(\d+))?$")


def _cron_config_id(ctx: Any, umo: str) -> str:
    """Resolve the configuration profile id bound to a cron session."""
    get_conf_info = getattr(
        getattr(ctx, "astrbot_config_mgr", None), "get_conf_info", None
    )
    if callable(get_conf_info):
        try:
            conf_info = get_conf_info(umo)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to resolve config id for cron session %s: %s",
                umo,
                safe_error("", exc),
            )
        else:
            config_id = conf_info.get("id") if isinstance(conf_info, dict) else None
            if isinstance(config_id, str) and config_id:
                return config_id
    return "default"


def _normalize_crontab_day_of_week(day_of_week: str) -> str:
    """Normalize standard crontab weekday numbers for APScheduler.

    Args:
        day_of_week: Day-of-week field from a five-part crontab expression.

    Returns:
        An APScheduler-compatible day-of-week field.

    Raises:
        ValueError: If the weekday values or step are outside the supported
            crontab range.
    """

    normalized_parts: list[str] = []
    for raw_part in day_of_week.split(","):
        part = raw_part.strip().lower()
        match = _CRONTAB_WEEKDAY_PATTERN.fullmatch(part)
        if not match:
            normalized_parts.append(part)
            continue

        wildcard, start_text, end_text, step_text = match.groups()
        step = int(step_text or "1")
        if step < 1:
            raise ValueError("day_of_week step must be greater than 0")

        if wildcard:
            if step == 1:
                normalized_parts.append("*")
                continue
            values = range(0, 7, step)
        else:
            start = int(start_text)
            end = int(end_text) if end_text is not None else None
            if start < 0 or start > 7 or (end is not None and (end < 0 or end > 7)):
                raise ValueError("day_of_week values must be between 0 and 7")
            if end is not None and start > end:
                raise ValueError("day_of_week range start must not exceed end")
            if end is None:
                end = 7 if step_text else start
            values = range(start, end + 1, step)

        weekdays: list[int] = []
        for value in values:
            weekday = 0 if value == 7 else value
            if weekday not in weekdays:
                weekdays.append(weekday)

        if len(weekdays) == 7:
            normalized_parts.append("*")
        else:
            normalized_parts.extend(_CRONTAB_WEEKDAY_NAMES[value] for value in weekdays)

    return ",".join(normalized_parts)


def shortest_cron_gap(
    cron_expression: str, timezone: str | None = None, runs: int = 400
) -> float | None:
    """Return the shortest time between two runs of a recurring schedule.

    Looks at the next ``runs`` runs: enough for any schedule that runs more
    often than a limit of hours to show it within them.

    Args:
        cron_expression: A five-part crontab expression.
        timezone: IANA name of the schedule's timezone; system time if None.
        runs: How many upcoming runs to look at.

    Returns:
        Seconds between the closest two runs; None if the expression does not
        parse or runs fewer than twice.
    """
    try:
        minute, hour, day, month, day_of_week = cron_expression.split()
        trigger = CronTrigger.from_crontab(
            " ".join(
                [minute, hour, day, month, _normalize_crontab_day_of_week(day_of_week)]
            ),
            timezone=ZoneInfo(timezone) if timezone else None,
        )
    except Exception:  # noqa: BLE001 - the scheduler reports it when adding
        return None
    gap: float | None = None
    previous = trigger.get_next_fire_time(None, datetime.now(trigger.timezone))
    for _ in range(runs):
        if previous is None:
            break
        following = trigger.get_next_fire_time(previous, previous)
        if following is None:
            break
        seconds = (following - previous).total_seconds()
        gap = seconds if gap is None else min(gap, seconds)
        previous = following
    return gap


class CronJobSchedulingError(Exception):
    """Raised when a cron job fails to be scheduled."""

    pass


class CronJobManager:
    """Central scheduler for BasicCronJob and ActiveAgentCronJob."""

    def __init__(self, db: CronStore) -> None:
        self.db = db
        self.scheduler = AsyncIOScheduler()
        self._basic_handlers: dict[str, Callable[..., Any]] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()
        self._running_job_ids: set[str] = set()
        self._started = False
        self._db_synced = False
        self._running_tasks: dict[str, set[asyncio.Task]] = {}
        # Ref-counted deletion markers. A run must not register after deletion
        # has started, and nested/concurrent deletes must not clear the marker
        # before the last deletion finishes.
        self._deleting_jobs: dict[str, int] = {}

    async def start(self, ctx: Any) -> None:
        # Deliberately untyped: importing CoreExecutionContext here would
        # create a static cron.manager <-> execution_context cycle.
        self.ctx: Any = ctx
        async with self._lock:
            if self._db_synced:
                return
            if not self._started:
                self.scheduler.start()
                self._started = True
            await self.sync_from_db()
            self._db_synced = True

    async def shutdown(self) -> None:
        async with self._lock:
            if not self._started:
                return
            self.scheduler.shutdown(wait=False)
            await asyncio.sleep(0)
            await cancel_tracked_tasks(self._background_tasks)
            self._started = False
            self._db_synced = False

    async def sync_from_db(self) -> None:
        jobs = await self.db.list_cron_jobs()
        for job in jobs:
            if not job.enabled or not job.persistent:
                continue
            if job.job_type == "basic" and job.job_id not in self._basic_handlers:
                logger.warning(
                    "Skip scheduling basic cron job %s due to missing handler.",
                    job.job_id,
                )
                continue
            try:
                self._schedule_job(job)
            except CronJobSchedulingError:
                continue  # Error already logged in _schedule_job

    async def add_basic_job(
        self,
        *,
        name: str,
        cron_expression: str,
        handler: Callable[..., Any | Awaitable[Any]],
        description: str | None = None,
        timezone: str | None = None,
        payload: dict | None = None,
        enabled: bool = True,
        persistent: bool = False,
    ) -> CronJob:
        job = await self.db.create_cron_job(
            name=name,
            job_type="basic",
            cron_expression=cron_expression,
            timezone=timezone,
            payload=payload or {},
            description=description,
            enabled=enabled,
            persistent=persistent,
        )
        self._basic_handlers[job.job_id] = handler
        if enabled:
            self._schedule_job(job)
        return job

    async def add_active_job(
        self,
        *,
        name: str,
        cron_expression: str | None,
        payload: dict,
        description: str | None = None,
        timezone: str | None = None,
        enabled: bool = True,
        persistent: bool = True,
        run_once: bool = False,
        run_at: datetime | None = None,
        interval_seconds: int | None = None,
    ) -> CronJob:
        # If run_once with run_at, store run_at in payload for later reference.
        if run_once and run_at:
            payload = {**payload, "run_at": run_at.isoformat()}
        interval_anchor_at = None
        if interval_seconds is not None:
            interval_anchor_at = datetime.now(UTC)
            self._build_trigger(
                CronJob(
                    name=name,
                    job_type="active_agent",
                    cron_expression=cron_expression,
                    run_once=run_once,
                    payload=payload,
                    interval_seconds=interval_seconds,
                    interval_anchor_at=interval_anchor_at,
                )
            )
        job = await self.db.create_cron_job(
            name=name,
            job_type="active_agent",
            cron_expression=cron_expression,
            timezone=timezone,
            payload=payload,
            description=description,
            enabled=enabled,
            persistent=persistent,
            run_once=run_once,
            interval_seconds=interval_seconds,
            interval_anchor_at=interval_anchor_at,
        )
        if enabled:
            self._schedule_job(job)
        return job

    async def update_job(
        self, job_id: str, *, payload_patch: dict | None = None, **kwargs
    ) -> CronJob | None:
        """Apply a partial edit to the latest job and its live schedule together.

        Args:
            job_id: Job to edit.
            payload_patch: Individual payload fields to merge. A null session
                or run_at clears that field.
            **kwargs: Explicit job fields, including any schedule changes.

        Returns:
            The updated job, or None if it no longer exists.

        Raises:
            CronJobSchedulingError: If the resulting schedule is invalid.
        """
        async with self._lock:
            current_job = await self.db.get_cron_job(job_id)
            if not current_job:
                return None

            patch = dict(payload_patch or {})
            interval = kwargs.get("interval_seconds", current_job.interval_seconds)
            schedule_changed = "run_at" in patch or not {
                "run_once",
                "cron_expression",
                "interval_seconds",
            }.isdisjoint(kwargs)
            reschedule = schedule_changed or not {
                "payload",
                "enabled",
                "timezone",
            }.isdisjoint(kwargs)

            # Clear the other mode's fields only on a schedule edit. An
            # interval must be explicitly cleared before switching modes.
            if (
                schedule_changed
                and current_job.job_type == "active_agent"
                and interval is None
            ):
                if kwargs.get("run_once", current_job.run_once):
                    kwargs["cron_expression"] = None
                elif current_job.run_once or "run_at" in patch:
                    patch["run_at"] = None

            if patch:
                payload = dict(kwargs.get("payload", current_job.payload) or {})
                for key, value in patch.items():
                    if key in ("session", "run_at") and value is None:
                        payload.pop(key, None)
                    else:
                        payload[key] = value
                kwargs["payload"] = payload
            if not kwargs:
                return current_job

            if interval != current_job.interval_seconds:
                kwargs["interval_anchor_at"] = (
                    datetime.now(UTC) if interval is not None else None
                )
            candidate = current_job.model_copy(update=kwargs)
            if (
                candidate.enabled
                or candidate.interval_seconds is not None
                or schedule_changed
            ):
                # Validate before touching the durable job or its working schedule.
                self._build_trigger(candidate)
            job = await self.db.update_cron_job(job_id, **kwargs)
            if not job:
                return None
            if reschedule:
                self._remove_scheduled(job_id)
                if job.enabled:
                    self._schedule_job(job)
            return job

    async def delete_job(self, job_id: str) -> None:
        """Remove a schedule and drain its active runs before deleting its row.

        Runs that have already started are cancelled and drained. Runs that
        start after deletion begins return without executing.

        Args:
            job_id: Job to delete, including any currently executing run.
        """
        self._deleting_jobs[job_id] = self._deleting_jobs.get(job_id, 0) + 1
        try:
            self._remove_scheduled(job_id)
            self._basic_handlers.pop(job_id, None)
            tasks = [
                task
                for task in self._running_tasks.get(job_id, set())
                if task is not asyncio.current_task() and not task.done()
            ]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.db.delete_cron_job(job_id)
        finally:
            remaining = self._deleting_jobs.get(job_id, 0) - 1
            if remaining > 0:
                self._deleting_jobs[job_id] = remaining
            else:
                self._deleting_jobs.pop(job_id, None)

    async def list_jobs(self, job_type: str | None = None) -> list[CronJob]:
        return await self.db.list_cron_jobs(job_type)

    def _remove_scheduled(self, job_id: str) -> None:
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)

    def _build_trigger(
        self, job: CronJob
    ) -> CronTrigger | DateTrigger | IntervalTrigger:
        """Validate a job's timing without modifying stored or scheduled jobs.

        Args:
            job: Candidate job definition, including one-shot payload fields.

        Returns:
            A trigger using the same timezone and weekday rules as scheduling.

        Raises:
            CronJobSchedulingError: If the schedule cannot be parsed.
        """
        try:
            tzinfo = None
            if job.timezone:
                try:
                    tzinfo = ZoneInfo(job.timezone)
                except Exception:
                    logger.warning(
                        "Invalid timezone %s for cron job %s, fallback to system.",
                        job.timezone,
                        job.job_id,
                    )
            if job.interval_seconds is not None:
                seconds = job.interval_seconds
                if (
                    type(seconds) is not int
                    or not 60 <= seconds <= 2_147_483_647
                    or seconds % 60
                ):
                    raise ValueError(
                        "interval_seconds must be an integer multiple of 60 "
                        "between 60 and 2147483647"
                    )
                if (
                    job.run_once
                    or job.cron_expression
                    or (isinstance(job.payload, dict) and job.payload.get("run_at"))
                ):
                    raise ValueError("interval cannot be combined with cron or run_at")
                anchor = job.interval_anchor_at
                if anchor is None:
                    raise ValueError("interval job missing interval_anchor_at")
                # SQLite returns naive UTC timestamps. Keep elapsed durations
                # independent of the display timezone and daylight saving time.
                if anchor.tzinfo is None:
                    anchor = anchor.replace(tzinfo=UTC)
                anchor = anchor.astimezone(UTC)
                return IntervalTrigger(
                    seconds=seconds,
                    start_date=anchor + timedelta(seconds=seconds),
                    timezone=UTC,
                )
            if job.run_once:
                run_at_str = None
                if isinstance(job.payload, dict):
                    run_at_str = job.payload.get("run_at")
                run_at_str = run_at_str or job.cron_expression
                if not run_at_str:
                    raise ValueError("run_once job missing run_at timestamp")
                run_at = datetime.fromisoformat(run_at_str)
                if run_at.tzinfo is None and tzinfo is not None:
                    run_at = run_at.replace(tzinfo=tzinfo)
                return DateTrigger(run_date=run_at, timezone=tzinfo)
            if not job.cron_expression:
                raise ValueError("recurring job missing cron_expression")
            minute, hour, day, month, day_of_week = job.cron_expression.split()
            normalized_cron_expression = " ".join(
                [
                    minute,
                    hour,
                    day,
                    month,
                    _normalize_crontab_day_of_week(day_of_week),
                ]
            )
            return CronTrigger.from_crontab(normalized_cron_expression, timezone=tzinfo)
        except (ValueError, TypeError) as e:
            logger.exception("Failed to build trigger for cron job %s", job.job_id)
            raise CronJobSchedulingError(str(e)) from e

    def _schedule_job(self, job: CronJob) -> None:
        if not self._started:
            self.scheduler.start()
            self._started = True
        try:
            trigger = self._build_trigger(job)
            self.scheduler.add_job(
                self._run_job,
                id=job.job_id,
                trigger=trigger,
                args=[job.job_id],
                replace_existing=True,
                misfire_grace_time=300,
            )
            create_tracked_task(
                self._background_tasks,
                self.db.update_cron_job(
                    job.job_id, next_run_time=self._get_next_run_time(job.job_id)
                ),
                name=f"cron:update-next-run:{job.job_id}",
            )
        except (ValueError, TypeError) as e:
            logger.exception("Failed to schedule cron job %s", job.job_id)
            raise CronJobSchedulingError(str(e)) from e

    def _get_next_run_time(self, job_id: str):
        aps_job = self.scheduler.get_job(job_id)
        if not aps_job or aps_job.next_run_time is None:
            return None
        return aps_job.next_run_time.astimezone(UTC)

    def get_next_run_time(self, job_id: str) -> datetime | None:
        """Return the live scheduler next-run time in UTC.

        The database update is intentionally tracked in the background, so a
        freshly created job may not have its ``next_run_time`` persisted yet.
        Callers that need an immediate value should read the scheduler.
        """
        return self._get_next_run_time(job_id)

    async def run_job_now(self, job_id: str) -> None:
        await self._run_job(job_id, ignore_enabled=True, delete_run_once=False)

    async def _run_job(
        self,
        job_id: str,
        *,
        ignore_enabled: bool = False,
        delete_run_once: bool = True,
    ) -> None:
        running = self._running_job_ids
        if job_id in running:
            logger.warning(
                "Cron job %s is already running; skipping duplicate run",
                job_id.replace("\r", "").replace("\n", ""),
            )
            return
        running.add(job_id)
        try:
            await self._run_job_once(
                job_id,
                ignore_enabled=ignore_enabled,
                delete_run_once=delete_run_once,
            )
        finally:
            running.discard(job_id)

    async def _run_job_once(
        self,
        job_id: str,
        *,
        ignore_enabled: bool,
        delete_run_once: bool,
    ) -> None:
        task = asyncio.current_task()
        if task is None or job_id in self._deleting_jobs:
            return
        # Register before the first await so delete_job always snapshots a run
        # that has passed the deletion-marker check.
        self._running_tasks.setdefault(job_id, set()).add(task)
        try:
            job = await self.db.get_cron_job(job_id)
            if not job or (not job.enabled and not ignore_enabled):
                return
            start_time = datetime.now(UTC)
            await self.db.update_cron_job(
                job_id, status="running", last_run_at=start_time, last_error=None
            )
            status = "completed"
            last_error = None
            try:
                if job.job_type == "basic":
                    await self._run_basic_job(job)
                elif job.job_type == "active_agent":
                    await self._run_active_agent_job(job, start_time=start_time)
                else:
                    raise ValueError(f"Unknown cron job type: {job.job_type}")
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            except Exception as e:  # noqa: BLE001
                status = "failed"
                last_error = safe_error("", e)
                log_job_id = job_id.replace("\r", "").replace("\n", "")
                logger.error(
                    "Cron job %s failed: %s", log_job_id, last_error, exc_info=True
                )
            finally:
                next_run = self._get_next_run_time(job_id)
                await self.db.update_cron_job(
                    job_id,
                    status=status,
                    last_run_at=start_time,
                    last_error=last_error,
                    next_run_time=next_run,
                )
                if job.run_once and delete_run_once and status != "cancelled":
                    # Only auto-delete if the job was not converted to another
                    # schedule while this run was in flight.
                    async with self._lock:
                        latest = await self.db.get_cron_job(job_id)
                        if (
                            latest
                            and latest.run_once
                            and (latest.payload or {}).get("run_at")
                            == (job.payload or {}).get("run_at")
                        ):
                            await self.delete_job(job_id)
        finally:
            running = self._running_tasks.get(job_id)
            if running is not None:
                running.discard(task)
                if not running:
                    del self._running_tasks[job_id]

    async def _run_basic_job(self, job: CronJob) -> None:
        handler = self._basic_handlers.get(job.job_id)
        if not handler:
            raise RuntimeError(f"Basic cron job handler not found for {job.job_id}")
        payload = job.payload or {}
        result = handler(**payload) if payload else handler()
        if asyncio.iscoroutine(result):
            await result

    async def _run_active_agent_job(self, job: CronJob, start_time: datetime) -> None:
        payload = job.payload or {}
        delivery_session_str = str(payload.get("session") or "").strip()
        session_str = delivery_session_str or str(
            MessageSession(
                platform_name="cron",
                message_type=MessageType.OTHER_MESSAGE,
                session_id=job.job_id,
            )
        )
        note = payload.get("note") or job.description or job.name

        extras = {
            "cron_job": {
                "id": job.job_id,
                "name": job.name,
                "type": job.job_type,
                "run_once": job.run_once,
                "description": job.description,
                "note": note,
                "run_started_at": start_time.isoformat(),
                "run_at": (
                    job.payload.get("run_at") if isinstance(job.payload, dict) else None
                ),
                "session": delivery_session_str,
            },
            "cron_payload": payload,
        }

        await self._woke_main_agent(
            message=note,
            session_str=session_str,
            extras=extras,
            delivery_session_str=delivery_session_str,
            targetless=not delivery_session_str,
            group_id=str(payload.get("group_id") or ""),
        )

    async def _woke_main_agent(
        self,
        *,
        message: str,
        session_str: str,
        extras: dict,
        delivery_session_str: str = "",
        targetless: bool = False,
        group_id: str = "",
    ) -> None:
        """Woke the main agent to handle the cron job message."""
        from astrbot.core.astr_agent_runtime.main_agent.builder import (
            build_main_agent,
            local_agent_runtime_from_profile,
        )
        from astrbot.core.astr_agent_runtime.main_agent.request import (
            _get_session_conv,
        )
        from astrbot.core.astr_agent_runtime.tools.message_tools import (
            SendMessageToUserTool,
        )
        from astrbot.core.astr_main_agent_resources import (
            PROACTIVE_AGENT_CRON_WOKE_SYSTEM_PROMPT,
            PROACTIVE_AGENT_CRON_WOKE_USER_PROMPT,
        )

        try:
            session = (
                session_str
                if isinstance(session_str, MessageSession)
                else MessageSession.from_str(session_str)
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"Invalid session for cron job: {e}")
            return

        cron_event = CronMessageEvent(
            context=self.ctx,
            session=session,
            message=message,
            extras=extras or {},
            message_type=session.message_type,
            targetless=targetless,
            source="cron",
            group_id=group_id,
        )

        with (
            log_context(cron_event.get_platform_id(), cron_event.get_platform_name()),
            event_context(cron_event, self.ctx.active_event_registry),
            trace_execution(cron_event.trace),
        ):
            umo = cron_event.unified_msg_origin
            attach_cron_authorization(
                cron_event,
                config_id=_cron_config_id(self.ctx, umo),
            )
            cfg = self.ctx.get_config(umo=umo)
            enabled_plugins_name = cfg.get("plugin_set", ["*"])
            cron_event.plugins_name = (
                None if enabled_plugins_name == ["*"] else enabled_plugins_name
            )

            config, max_agent_step = local_agent_runtime_from_profile(
                cfg,
                streaming_response=False,
            )
            req = ProviderRequest()
            conv = await _get_session_conv(event=cron_event, plugin_context=self.ctx)
            req.conversation = conv
            req.contexts = load_sanitized_history(conv.history)
            cron_job_str = json.dumps(extras.get("cron_job", {}), ensure_ascii=False)
            req.system_prompt += PROACTIVE_AGENT_CRON_WOKE_SYSTEM_PROMPT
            # Keep per-run metadata after history so it does not invalidate its cache.
            req.prompt = interpolate_placeholders(
                PROACTIVE_AGENT_CRON_WOKE_USER_PROMPT,
                {"cron_job": cron_job_str},
            )
            if delivery_session_str:
                if not req.func_tool:
                    req.func_tool = ToolSet()
                req.func_tool.add_tool(
                    self.ctx.get_llm_tool_manager().get_builtin_tool(
                        SendMessageToUserTool
                    )
                )

            result = await build_main_agent(
                event=cron_event, plugin_context=self.ctx, config=config, req=req
            )
            if not result:
                raise RuntimeError("Failed to build main agent for cron job.")

            runner = result.agent_runner
            async for _ in runner.step_until_done(max_agent_step):
                # agent will send message to user via using tools
                pass
            llm_resp = runner.get_final_llm_resp()
            if getattr(runner, "state", AgentState.DONE) == AgentState.ERROR:
                detail = (
                    f": {llm_resp.completion_text}"
                    if llm_resp and llm_resp.completion_text
                    else ""
                )
                raise RuntimeError(f"Cron agent run ended in ERROR state{detail}")
            cron_meta = extras.get("cron_job", {}) if extras else {}
            summary_note = (
                f"[CronJob] {cron_meta.get('name') or cron_meta.get('id', 'unknown')}: {cron_meta.get('description', '')} "
                f" triggered at {cron_meta.get('run_started_at', 'unknown time')}, "
            )
            if llm_resp and llm_resp.role == "assistant":
                summary_note += f"I finished this job, here is the result: {llm_resp.completion_text}"

            await persist_agent_history(
                self.ctx.conversation_manager,
                event=cron_event,
                req=req,
                summary_note=summary_note,
                assistant_history_committer=getattr(
                    self.ctx, "assistant_history_committer", None
                ),
            )
            if not llm_resp:
                logger.warning("Cron job agent got no response")
                return


__all__ = ["CronJobManager"]
