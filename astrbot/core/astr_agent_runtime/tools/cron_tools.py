from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field
from pydantic.dataclasses import dataclass

from astrbot import logger
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_runtime.context import AstrAgentContext
from astrbot.core.astr_agent_runtime.tools.registry import builtin_tool
from astrbot.core.auth.models import Resource
from astrbot.core.auth.rules import PermissionPolicy, policy_for_event
from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.cron.manager import CronJobSchedulingError, shortest_cron_gap
from astrbot.core.platform.message_type import MessageType
from astrbot.core.utils.error_redaction import safe_error

_CRON_TOOL_CONFIG = {
    "provider_settings.proactive_capability.add_cron_tools": True,
}

# The whole tool is admitted by ``tool.schedule_read``; this message is the
# answer when create fails the narrower ``tool.schedule_write`` check.
_SCHEDULE_WRITE_DENIED = (
    "error: Permission denied. Only the session owner or an AstrBot admin can "
    "create scheduled tasks in this chat."
)


def _extract_job_session(job: Any) -> str | None:
    payload = getattr(job, "payload", None)
    if not isinstance(payload, dict):
        return None
    session = payload.get("session")
    return str(session) if session is not None else None


def _extract_job_sender(job: Any) -> str | None:
    payload = getattr(job, "payload", None)
    if not isinstance(payload, dict):
        return None
    sender_id = payload.get("sender_id")
    return str(sender_id) if sender_id is not None else None


def _job_belongs_to_current_sender(
    job: Any, current_umo: str, current_sender_id: str
) -> bool:
    return (
        _extract_job_session(job) == current_umo
        and _extract_job_sender(job) == current_sender_id
    )


def _is_cron_originated_run(event: Any) -> bool:
    """Return whether this run descends from a scheduled cron job."""
    if not isinstance(event, CronMessageEvent):
        return False
    return bool(
        getattr(event, "cron_origin", False) or getattr(event, "source", "") == "cron"
    )


async def _manages_current_session(context: ContextWrapper[AstrAgentContext]) -> bool:
    """Return whether the event's actor may manage the current session.

    ``session.manage`` requires session administrator or above, which is the
    single authorization path for "AstrBot admin" checks. Any missing context
    denies instead of falling back to a platform role field.

    Args:
        context: Agent context whose event carries the actor and session.

    Returns:
        True when the actor may manage the current session.
    """
    event = context.context.event
    authorization = getattr(context.context.context, "authorization", None)
    if (
        authorization is None
        or event.subject is None
        or event.resource is None
        or event.auth_context is None
    ):
        return False
    return (
        await authorization.authorize(
            event.subject,
            "session.manage",
            event.resource,
            event.auth_context,
        )
    ).allowed


async def _authorize_tool_action(
    context: ContextWrapper[AstrAgentContext], tool_name: str, action: str
) -> bool:
    """Authorize one action of this multi-action tool.

    The tool as a whole is admitted by ``tool.schedule_read`` so group members
    can list their group's tasks. Actions that change scheduled state
    re-authorize here against the same named tool resource the execution
    boundary uses. Any missing context denies instead of allowing.

    Args:
        context: Agent context whose event carries the actor and session.
        tool_name: Registered tool name used as the resource identity.
        action: Authorization action to evaluate.

    Returns:
        True when the actor may perform ``action`` on this tool.
    """
    event = context.context.event
    authorization = getattr(context.context.context, "authorization", None)
    if authorization is None or event.subject is None or event.auth_context is None:
        return False
    config_id = getattr(event.resource, "config_id", None)
    return (
        await authorization.authorize(
            event.subject,
            action,
            Resource.named("tool", tool_name, config_id=config_id),
            event.auth_context,
        )
    ).allowed


def _parse_run_at(run_at: Any) -> datetime | None:
    if run_at in (None, ""):
        return None
    return datetime.fromisoformat(str(run_at))


def _get_configured_timezone(context: ContextWrapper[AstrAgentContext]):
    """Return the configured display timezone, or ``None`` on invalid input."""
    event = context.context.event
    get_config = getattr(context.context.context, "get_config", None)
    if not callable(get_config):
        return None, None
    config = get_config(umo=event.unified_msg_origin)
    if not isinstance(config, dict):
        return None, None
    tz_name = str(config.get("timezone") or "").strip()
    if not tz_name:
        return None, None
    try:
        return tz_name, ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        logger.warning("Invalid timezone %r in config; using system timezone.", tz_name)
        return None, None


def _display_next_run_time(value: datetime | None, tzinfo) -> datetime | None:
    """Convert a scheduler/DB UTC value to the configured display timezone."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(tzinfo) if tzinfo else value.astimezone()


def _permission_policy(
    context: ContextWrapper[AstrAgentContext], event: Any
) -> PermissionPolicy:
    """Resolve the event's permission-rule policy from its routed profile."""
    ctx = context.context.context
    config: object = getattr(ctx, "astrbot_config", None) or getattr(
        ctx, "_config", None
    )
    get_config = getattr(ctx, "get_config", None)
    if callable(get_config):
        try:
            routed = get_config(umo=event.unified_msg_origin)
        except Exception as exc:  # noqa: BLE001 - never block a tool on rule lookup
            logger.warning(
                "Permission rule config lookup failed: %s", safe_error("", exc)
            )
        else:
            if isinstance(routed, dict):
                config = routed
    return policy_for_event(event, config)


def _event_group_id(event: Any) -> str:
    getter = getattr(event, "get_group_id", None)
    return str(getter() or "") if callable(getter) else ""


def _min_interval_error(
    expression: str | None, timezone_name: str | None, min_interval: int
) -> str | None:
    """Return the refusal for a schedule that runs more often than allowed."""
    if not (min_interval and expression):
        return None
    gap = shortest_cron_gap(expression, timezone_name)
    if gap is None or gap >= min_interval:
        return None
    return (
        "error: your scheduled tasks may run at most every "
        f"{min_interval / 3600:g} hours; '{expression}' runs every "
        f"{gap / 3600:g} hours."
    )


@builtin_tool(config=_CRON_TOOL_CONFIG, required_actions=("tool.schedule_read",))
@dataclass
class FutureTaskTool(FunctionTool[AstrAgentContext]):
    name: str = "future_task"
    description: str = (
        "Manage your future tasks. "
        "Use action='create' to schedule a recurring cron task or one-time run_at task. "
        "Use action='edit' to update an existing task. "
        "Use action='list' to inspect existing tasks. "
        "Use action='delete' to remove a task by job_id. "
        "Group members can list all tasks in the current group, including their creators. "
        "Regular members can edit or delete their own tasks. "
        "AstrBot admins can edit or delete any task in the current group."
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "edit", "delete", "list"],
                    "description": "Action to perform. 'list' takes no parameters. 'delete' requires only 'job_id'. 'edit' requires 'job_id' plus the fields to change.",
                },
                "name": {
                    "type": "string",
                    "description": "Optional task label.",
                },
                "cron_expression": {
                    "type": "string",
                    "description": "Cron expression for a recurring schedule, e.g. '0 8 * * *' or '0 23 * * mon-fri'. Prefer named weekdays like 'mon-fri' or 'sat,sun' over numeric ranges like '1-5'.",
                },
                "note": {
                    "type": "string",
                    "description": "Detailed instructions for your future agent to execute when it wakes.",
                },
                "run_once": {
                    "type": "boolean",
                    "description": "Run only once and delete after execution. Use with run_at.",
                },
                "run_at": {
                    "type": "string",
                    "description": "ISO datetime for one-time execution, e.g. 2026-02-02T08:00:00+08:00.",
                },
                "job_id": {
                    "type": "string",
                    "description": "Task ID. Required for 'delete' and 'edit'.",
                },
            },
            "required": ["action"],
        }
    )

    async def _create_future_task(
        self,
        context: ContextWrapper[AstrAgentContext],
        cron_mgr,
        event,
        kwargs: dict[str, Any],
    ) -> ToolExecResult:
        cron_expression = kwargs.get("cron_expression")
        run_at = kwargs.get("run_at")
        run_once = bool(kwargs.get("run_once", False))
        note = str(kwargs.get("note", "")).strip()
        name = str(kwargs.get("name") or "").strip() or "active_agent_task"
        if not note:
            return "error: note is required when action=create."
        if run_once and not run_at:
            return "error: run_at is required when run_once=true."
        if not run_once and not cron_expression:
            return "error: cron_expression is required when run_once=false."
        if run_once and cron_expression:
            cron_expression = None
        try:
            run_at_dt = _parse_run_at(run_at)
        except Exception:
            return "error: run_at must be ISO datetime, e.g., 2026-02-02T08:00:00+08:00"
        timezone_name, timezone_info = _get_configured_timezone(context)
        is_targetless = getattr(event, "targetless", False) is True
        payload = {
            "session": "" if is_targetless else event.unified_msg_origin,
            "sender_id": event.get_sender_id(),
            "group_id": _event_group_id(event),
            "note": note,
            "origin": "tool",
        }
        role = str(getattr(event, "platform_member_role", "") or "unknown")
        max_tasks, min_interval = _permission_policy(context, event).cron_limits(role)
        if max_tasks:
            list_jobs = getattr(cron_mgr, "list_jobs", None)
            if callable(list_jobs):
                platform = event.unified_msg_origin.split(":", 1)[0]
                sender_id = str(event.get_sender_id())
                jobs = cast(Awaitable[list[Any]], list_jobs("active_agent"))
                owned = [
                    job
                    for job in await jobs
                    if _extract_job_sender(job) == sender_id
                    and (_extract_job_session(job) or "").split(":", 1)[0] == platform
                ]
                if len(owned) >= max_tasks:
                    return (
                        f"error: you may keep at most {max_tasks} scheduled task(s) "
                        f"and have {len(owned)} on this platform (a chat's "
                        "action='list' shows the ones there); edit or delete "
                        "one instead."
                    )
        if not run_once and (
            problem := _min_interval_error(
                str(cron_expression) if cron_expression else None,
                timezone_name or None,
                min_interval,
            )
        ):
            return problem
        try:
            job = await cron_mgr.add_active_job(
                name=name,
                cron_expression=str(cron_expression) if cron_expression else None,
                payload=payload,
                description=note,
                timezone=timezone_name,
                run_once=run_once,
                run_at=run_at_dt,
            )
        except CronJobSchedulingError:
            return "error: failed to schedule task due to invalid configuration."
        next_run = (
            cron_mgr.get_next_run_time(job.job_id)
            if hasattr(cron_mgr, "get_next_run_time")
            else None
        ) or job.next_run_time
        if next_run is not None:
            next_run = _display_next_run_time(next_run, timezone_info)
        elif run_at_dt is not None:
            if run_at_dt.tzinfo is None and timezone_info:
                next_run = run_at_dt.replace(tzinfo=timezone_info)
            elif run_at_dt.tzinfo is not None and timezone_info:
                next_run = run_at_dt.astimezone(timezone_info)
        suffix = (
            f"one-time at {next_run}"
            if run_once
            else f"expression '{cron_expression}' (next {next_run})"
        )
        return f"Scheduled future task {job.job_id} ({job.name}) {suffix}."

    async def _delete_future_task(
        self,
        context: ContextWrapper[AstrAgentContext],
        cron_mgr,
        job_id: object,
        current_umo: str,
        current_sender_id: str,
    ) -> ToolExecResult:
        if not job_id:
            return "error: job_id is required when action=delete."
        job = await cron_mgr.db.get_cron_job(str(job_id))
        if not job:
            return f"error: cron job {job_id} not found."
        same_session = _extract_job_session(job) == current_umo
        can_delete = _job_belongs_to_current_sender(
            job, current_umo, current_sender_id
        ) or (
            same_session
            and context.context.event.get_message_type() == MessageType.GROUP_MESSAGE
            and await _manages_current_session(context)
        )
        if not can_delete:
            if same_session and not _extract_job_sender(job):
                return (
                    f"error: cron job {job_id} has no chat member as its creator "
                    "(it was created outside this chat, e.g. from the dashboard), "
                    "so you cannot delete it here."
                )
            if (
                same_session
                and context.context.event.get_message_type()
                == MessageType.GROUP_MESSAGE
            ):
                return (
                    f"error: cron job {job_id} was created by another member of "
                    "this group chat, so you cannot delete it. Only the member who "
                    "created it or an AstrBot admin can delete it; tell the user "
                    "to ask that member."
                )
            return (
                f"error: cron job {job_id} was not created by you, so you cannot "
                "delete it. Only whoever created it can delete it."
            )
        await cron_mgr.delete_job(str(job_id))
        return f"Deleted cron job {job_id}."

    async def _list_future_tasks(
        self,
        context: ContextWrapper[AstrAgentContext],
        cron_mgr,
        current_umo: str,
        current_sender_id: str,
    ) -> ToolExecResult:
        all_jobs = await cron_mgr.list_jobs()
        is_group = context.context.event.get_message_type() == MessageType.GROUP_MESSAGE
        jobs = [
            job
            for job in all_jobs
            if _job_belongs_to_current_sender(job, current_umo, current_sender_id)
            or (is_group and _extract_job_session(job) == current_umo)
        ]
        # Private chats retain sender isolation. Explain hidden tasks so the
        # agent does not mistake a filtered list for a missing task.
        hidden_note = ""
        if not is_group:
            for job in all_jobs:
                if _extract_job_session(job) != current_umo:
                    continue
                if _job_belongs_to_current_sender(job, current_umo, current_sender_id):
                    continue
                hidden_note = (
                    "\n\nNote: tasks in this chat that were not created by you "
                    "are not listed here. Only their creators can edit or delete them."
                )
                break
        if not jobs:
            return "No cron jobs found." + hidden_note
        _, timezone_info = _get_configured_timezone(context)
        lines = []
        for job in jobs:
            line = (
                f"{job.job_id} | {job.name} | {job.job_type} | "
                f"run_once={getattr(job, 'run_once', False)} | enabled={job.enabled} | "
                f"next={_display_next_run_time(job.next_run_time, timezone_info)}"
            )
            if is_group:
                line += f" | creator={_extract_job_sender(job) or 'unknown'}"
            lines.append(line)
        return "\n".join(lines) + hidden_note

    async def _edit_future_task(
        self,
        context: ContextWrapper[AstrAgentContext],
        cron_mgr,
        kwargs: dict[str, Any],
        current_umo: str,
        current_sender_id: str,
    ) -> ToolExecResult:
        job_id = kwargs.get("job_id")
        if not job_id:
            return "error: job_id is required when action=edit."
        if not any(
            key in kwargs
            for key in ("name", "note", "run_once", "cron_expression", "run_at")
        ):
            return "error: no editable fields were provided."
        job = await cron_mgr.db.get_cron_job(str(job_id))
        if not job:
            return f"error: cron job {job_id} not found."
        same_session = _extract_job_session(job) == current_umo
        can_manage = _job_belongs_to_current_sender(
            job, current_umo, current_sender_id
        ) or (
            same_session
            and context.context.event.get_message_type() == MessageType.GROUP_MESSAGE
            and await _manages_current_session(context)
        )
        if not can_manage:
            if same_session and not _extract_job_sender(job):
                return (
                    f"error: cron job {job_id} has no chat member as its creator "
                    "(it was created outside this chat, e.g. from the dashboard), "
                    "so you cannot edit it here."
                )
            if (
                same_session
                and context.context.event.get_message_type()
                == MessageType.GROUP_MESSAGE
            ):
                return (
                    f"error: cron job {job_id} was created by another member of "
                    "this group chat, so you cannot edit it. Only the member who "
                    "created it or an AstrBot admin can edit it; tell the user "
                    "to ask that member."
                )
            return (
                f"error: cron job {job_id} was not created by you, so you cannot "
                "edit it. Only whoever created it can edit it."
            )

        # The permission check above may have read an older schedule.
        # Leave omitted fields for the manager to resolve under its lock.
        updates: dict[str, Any] = {}
        patch: dict[str, Any] = {}
        if "name" in kwargs:
            name = str(kwargs.get("name") or "").strip()
            if not name:
                return "error: name cannot be empty when action=edit."
            updates["name"] = name
        if "note" in kwargs:
            note = str(kwargs.get("note") or "").strip()
            if not note:
                return "error: note cannot be empty when action=edit."
            patch["note"] = note
            updates["description"] = note

        if "run_at" in kwargs:
            try:
                run_at_dt = _parse_run_at(kwargs["run_at"])
            except ValueError, TypeError:
                return "error: run_at must be ISO datetime, e.g., 2026-02-02T08:00:00+08:00"
            patch["run_at"] = run_at_dt.isoformat() if run_at_dt else None
        if patch:
            updates["payload_patch"] = patch
        if "run_once" in kwargs:
            updates["run_once"] = bool(kwargs["run_once"])
        if "cron_expression" in kwargs:
            updates["cron_expression"] = (
                str(kwargs["cron_expression"] or "").strip() or None
            )
        if updates.get("run_once") or updates.get("cron_expression"):
            updates["interval_seconds"] = None

        if updates.get("cron_expression") and not updates.get("run_once"):
            event = context.context.event
            role = str(getattr(event, "platform_member_role", "") or "unknown")
            _max_tasks, min_interval = _permission_policy(context, event).cron_limits(
                role
            )
            timezone_name = getattr(job, "timezone", None)
            if not timezone_name:
                timezone_name, _ = _get_configured_timezone(context)
            if problem := _min_interval_error(
                str(updates["cron_expression"]), timezone_name, min_interval
            ):
                return problem

        try:
            job = await cron_mgr.update_job(str(job_id), **updates)
        except CronJobSchedulingError:
            return "error: failed to update task due to invalid configuration."
        if not job:
            return f"error: cron job {job_id} not found."
        return f"Updated future task {job.job_id} ({job.name})."

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        cron_mgr = context.context.context.cron_manager
        if cron_mgr is None:
            return "error: cron manager is not available."

        action = str(kwargs.get("action") or "").strip().lower()
        event = context.context.event
        if _is_cron_originated_run(event):
            if action in ("edit", "delete"):
                return (
                    "error: a scheduled run cannot edit or delete future tasks; "
                    "tasks must be scheduled from a normal chat request."
                )
            # A targetless cron run is the one intentional internal scheduling
            # caller: it carries no delivery target, so it may chain another
            # targetless task. Editing and deleting stay blocked for it.
            if action == "create" and getattr(event, "targetless", False) is not True:
                return (
                    "error: a scheduled run cannot create future tasks; "
                    "tasks must be scheduled from a normal chat request."
                )
        if action == "create":
            if not await _authorize_tool_action(
                context, self.name, "tool.schedule_write"
            ):
                return _SCHEDULE_WRITE_DENIED
            return await self._create_future_task(
                context, cron_mgr, context.context.event, kwargs
            )

        current_umo = context.context.event.unified_msg_origin
        current_sender_id = str(context.context.event.get_sender_id())
        if action == "edit":
            # Editing is gated per task, not by tool-level permission: the task's
            # creator or a same-session group administrator may change it, which
            # ``_edit_future_task`` enforces via ``session.manage`` before any
            # update. Regular members can still edit the tasks they created.
            return await self._edit_future_task(
                context, cron_mgr, kwargs, current_umo, current_sender_id
            )

        if action == "delete":
            return await self._delete_future_task(
                context,
                cron_mgr,
                kwargs.get("job_id"),
                current_umo,
                current_sender_id,
            )

        if action == "list":
            return await self._list_future_tasks(
                context, cron_mgr, current_umo, current_sender_id
            )

        return "error: action must be one of create, edit, delete, or list."


__all__ = [
    "FutureTaskTool",
]
