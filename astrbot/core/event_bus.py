"""事件总线, 用于处理事件的分发和处理
事件总线是一个异步队列, 用于接收各种消息事件, 并将其发送到Scheduler调度器进行处理
其中包含了一个无限循环的调度函数, 用于从事件队列中获取新的事件, 并创建一个新的异步任务来执行管道调度器的处理逻辑

class:
    EventBus: 事件总线, 用于处理事件的分发和处理

工作流程:
1. 维护一个异步队列, 来接受各种消息事件
2. 无限循环的调度函数, 从事件队列中获取新的事件, 打印日志并创建一个新的异步任务来执行管道调度器的处理逻辑
"""

import asyncio
import re
import time
from collections.abc import Callable
from contextlib import nullcontext

from astrbot import logger
from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
from astrbot.core.config import AstrBotConfig
from astrbot.core.observability import get_observability
from astrbot.core.pipeline.scheduler import PipelineScheduler, send_closing_frame
from astrbot.core.pipeline.turn_router import is_passthrough_notice_event
from astrbot.core.platform.message_type import MessageType
from astrbot.core.utils.error_redaction import redact_sensitive_text

from .platform import AstrMessageEvent

_MISSING_SCHEDULER_TRACE_ERROR = (
    "Message discarded: no pipeline scheduler for the selected profile."
)

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_IDENTITY_LOG_LIMIT = 64


def _sanitize_log_identity(value: object | None, *, fallback: str = "") -> str:
    text = str(value) if value is not None else ""
    text = _CONTROL_CHARS.sub("", redact_sensitive_text(text)).strip()
    if not text:
        return fallback
    return text[:_IDENTITY_LOG_LIMIT]


UNIQUE_SESSION_ID_BUILDERS: dict[str, Callable[[AstrMessageEvent], str | None]] = {
    "aiocqhttp": lambda e: f"{e.get_sender_id()}_{e.get_group_id()}",
    "napcat": lambda e: f"{e.get_sender_id()}_{e.get_group_id()}",
    "slack": lambda e: f"{e.get_sender_id()}_{e.get_group_id()}",
    "dingtalk": lambda e: f"{e.get_sender_id()}_{e.get_group_id()}",
    "qq_official": lambda e: f"{e.get_sender_id()}_{e.get_group_id()}",
    "qq_official_webhook": lambda e: f"{e.get_sender_id()}_{e.get_group_id()}",
    "lark": lambda e: f"{e.get_sender_id()}%{e.get_group_id()}",
    "misskey": lambda e: f"{e.get_session_id()}_{e.get_sender_id()}",
    "matrix": lambda e: f"{e.get_sender_id()}_{e.get_group_id() or e.get_session_id()}",
}


def build_unique_session_id(event: AstrMessageEvent) -> str | None:
    """Build the per-member session ID for the event's platform, if any."""
    builder = UNIQUE_SESSION_ID_BUILDERS.get(event.get_platform_name())
    return builder(event) if builder else None


class EventBus:
    """用于处理事件的分发和处理"""

    _QUEUE_WAIT_LOG_THRESHOLD_S = 0.5

    def __init__(
        self,
        event_queue: asyncio.Queue,
        pipeline_scheduler_mapping: dict[str, PipelineScheduler],
        astrbot_config_mgr: AstrBotConfigManager,
        max_concurrency: int = 128,
    ) -> None:
        self.event_queue = event_queue  # 事件队列
        # abconf uuid -> scheduler
        self.pipeline_scheduler_mapping = pipeline_scheduler_mapping
        self.astrbot_config_mgr = astrbot_config_mgr
        # 持有正在执行的 pipeline 任务的强引用, 防止 task 在 pending 状态被 GC 回收
        self._pending_tasks: dict[asyncio.Task, AstrMessageEvent] = {}
        self.stopped_platforms: set[str] = set()
        self._closed = False
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))

    async def dispatch(self) -> None:
        while not self._closed:
            event: AstrMessageEvent = await self.event_queue.get()
            if self._closed or event.get_platform_id() in self.stopped_platforms:
                event.trace.record("pipeline_end", status="cancelled")
                await send_closing_frame(event, unwinding=True)
                continue
            get_observability().record_event(event.get_platform_name())
            try:
                routing_umo = self._routing_umo(event)
                conf_info = self.astrbot_config_mgr.get_conf_info(routing_umo)
                conf_id = conf_info["id"]
                conf_name = conf_info.get("name") or conf_id
                event.trace.record("config_routed", config_name=conf_name)
                with event.trace.context():
                    self._print_event(event, conf_name)
                scheduler = self.pipeline_scheduler_mapping.get(conf_id)
                if not scheduler:
                    logger.error(
                        f"PipelineScheduler not found for id: {conf_id}, event ignored."
                    )
                    event.trace.record(
                        "pipeline_end",
                        status="error",
                        error=_MISSING_SCHEDULER_TRACE_ERROR,
                    )
                    await send_closing_frame(event, unwinding=True)
                    continue
                self._apply_session_isolation(event, scheduler.ctx.astrbot_config)
                await self._semaphore.acquire()
                if event.get_platform_id() in self.stopped_platforms:
                    self._semaphore.release()
                    event.trace.record("pipeline_end", status="cancelled")
                    await send_closing_frame(event, unwinding=True)
                    continue
                task = asyncio.create_task(
                    self._execute_scheduler(scheduler, event),
                    name=f"pipeline:{conf_id}",
                )
                self._pending_tasks[task] = event
                task.add_done_callback(self._on_task_done)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("事件总线分发异常", exc_info=True)

    async def stop_platform(self, platform_id: str) -> None:
        """Block queued messages and drain an adapter's active executions.

        Args:
            platform_id: Exact adapter instance being deleted.
        """
        self.stopped_platforms.add(platform_id)
        retained = []
        dropped: list[AstrMessageEvent] = []
        while not self.event_queue.empty():
            event = self.event_queue.get_nowait()
            if event.get_platform_id() == platform_id:
                event.trace.record("pipeline_end", status="cancelled")
                dropped.append(event)
            else:
                retained.append(event)
        for event in retained:
            self.event_queue.put_nowait(event)
        pending = [
            (task, event)
            for task, event in self._pending_tasks.items()
            if event.get_platform_id() == platform_id
        ]
        for task, _ in pending:
            if not task.done():
                task.cancel()
        try:
            if pending:
                await asyncio.gather(
                    *(task for task, _ in pending), return_exceptions=True
                )
        finally:
            to_close = [*(event for _, event in pending), *dropped]
            if to_close:
                await asyncio.gather(
                    *(send_closing_frame(event, unwinding=True) for event in to_close),
                    return_exceptions=True,
                )
        registries = {
            id(scheduler.ctx.execution_context.active_event_registry): (
                scheduler.ctx.execution_context.active_event_registry
            )
            for scheduler in self.pipeline_scheduler_mapping.values()
        }
        for registry in registries.values():
            await registry.stop_platform(platform_id)

    @staticmethod
    def _apply_session_isolation(
        event: AstrMessageEvent,
        config: AstrBotConfig,
    ) -> None:
        """Finalize the session before pipeline registration and stop lookup.

        Isolating here, rather than in a pipeline stage, keeps the unified
        message origin used to register the event in ``ActiveEventRegistry``
        identical to the one used for stop lookup and unregistration.

        Args:
            event: Incoming event whose original UMO selected the profile.
            config: Selected profile's configuration controlling isolation.
        """
        platform_settings = config.get("platform_settings", {})
        if not platform_settings.get("unique_session", False):
            return
        if event.message_obj.type != MessageType.GROUP_MESSAGE:
            return
        if is_passthrough_notice_event(event):
            return
        sid = build_unique_session_id(event)
        if sid:
            event.session_id = sid
            event.trace.umo = event.unified_msg_origin

    @staticmethod
    def _routing_umo(event: AstrMessageEvent) -> str:
        """Resolve a trusted WebChat thread to its parent config route."""

        parent_session_id = event.get_extra("webchat_parent_session_id")
        if (
            event.get_platform_name() == "webchat"
            and isinstance(parent_session_id, str)
            and parent_session_id
        ):
            sender_id = str(event.get_sender_id())
            return f"webchat:FriendMessage:webchat!{sender_id}!{parent_session_id}"
        return event.unified_msg_origin

    async def _execute_scheduler(
        self,
        scheduler: PipelineScheduler,
        event: AstrMessageEvent,
    ) -> None:
        observability = get_observability()
        # Only build the span attributes when tracing is actually enabled.
        span = (
            observability.span(
                "pipeline.execute",
                {"platform": event.get_platform_name()},
            )
            if observability.tracing_enabled
            else nullcontext()
        )
        try:
            with span:
                await scheduler.execute(event)
        finally:
            observability.record_event_processed()

    def _on_task_done(self, task: asyncio.Task) -> None:
        """pipeline 任务结束回调: 释放并发额度并暴露未捕获的异常"""
        self._pending_tasks.pop(task, None)
        # Release here, not in the coroutine: a task cancelled before its first
        # step never runs its finally block.
        self._semaphore.release()
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("pipeline 任务执行异常", exc_info=exc)

    async def close(self) -> None:
        """Stop dispatching and let active message pipelines finish cancellation."""
        self._closed = True
        dropped: list[AstrMessageEvent] = []
        while not self.event_queue.empty():
            event = self.event_queue.get_nowait()
            event.trace.record("pipeline_end", status="cancelled")
            dropped.append(event)
        pending = list(self._pending_tasks.items())
        for task, _ in pending:
            task.cancel()
        try:
            if pending:
                await asyncio.gather(
                    *(task for task, _ in pending), return_exceptions=True
                )
        finally:
            self._pending_tasks.clear()
            to_close = [*(event for _, event in pending), *dropped]
            if to_close:
                await asyncio.gather(
                    *(send_closing_frame(event, unwinding=True) for event in to_close),
                    return_exceptions=True,
                )

    def _print_event(self, event: AstrMessageEvent, conf_name: str) -> None:
        """用于记录事件信息

        Args:
            event (AstrMessageEvent): 事件对象

        """
        queue_wait_suffix = ""
        created_at = getattr(event, "created_at", None)
        if isinstance(created_at, int | float):
            queue_wait = max(0.0, time.time() - created_at)
            if queue_wait >= self._QUEUE_WAIT_LOG_THRESHOLD_S:
                queue_wait_suffix = f" (queued {queue_wait:.2f}s)"

        raw_sender_id = str(event.get_sender_id())
        sender_id = _sanitize_log_identity(raw_sender_id, fallback="unknown")
        sender_name = _sanitize_log_identity(event.get_sender_name())
        platform_id = event.get_platform_id()
        platform_name = event.get_platform_name()
        outline = redact_sensitive_text(str(event.get_message_outline()))[:160]
        summary = f"{conf_name} event from {sender_name or sender_id}: {outline}{queue_wait_suffix}"
        sender_label = f"{sender_name}/{sender_id}" if sender_name else sender_id
        logger.info(
            f"[{conf_name}] Inbound platform event from {sender_label}: {outline}",
            extra={
                "category": "user_chat",
                "privacy": "private",
                "platform": str(platform_id or platform_name),
                "platform_id": platform_id,
                "platform_type": platform_name,
                "conversation_id": event.unified_msg_origin,
                "sender_id": sender_id,
                "summary": summary,
            },
        )
