import asyncio
from collections import defaultdict
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

from astrbot import logger
from astrbot.core.utils.error_redaction import safe_error

if TYPE_CHECKING:
    from astrbot.core.platform.astr_message_event import AstrMessageEvent


class ActiveEventControl(Protocol):
    """Narrow control port for active event cancellation."""

    def stop_all(
        self,
        umo: str,
        exclude: AstrMessageEvent | None = None,
    ) -> int: ...

    def request_agent_stop_all(
        self,
        umo: str,
        exclude: AstrMessageEvent | None = None,
    ) -> int: ...

    def get_background_stop_signal(self, event: AstrMessageEvent) -> asyncio.Event: ...

    def register_background_task(
        self,
        event: AstrMessageEvent,
        task: asyncio.Task,
    ) -> None: ...


class ActiveEventRegistry:
    """维护 unified_msg_origin 到活跃事件的映射。

    用于在 reset 等场景下终止该会话正在处理的事件。
    """

    def __init__(self) -> None:
        self._events: dict[str, set[AstrMessageEvent]] = defaultdict(set)
        self._agent_stop_callbacks: dict[
            AstrMessageEvent, set[Callable[[], object]]
        ] = defaultdict(set)
        self._background_tasks: dict[str, dict[asyncio.Task, AstrMessageEvent]] = (
            defaultdict(dict)
        )
        self._background_cancel_requested: set[asyncio.Task] = set()
        self._pending_temp_cleanup: set[AstrMessageEvent] = set()
        self._stopping_platforms: set[str] = set()

    def register(self, event: AstrMessageEvent) -> None:
        self._pending_temp_cleanup.discard(event)
        self._events[event.unified_msg_origin].add(event)

    def unregister(self, event: AstrMessageEvent) -> None:
        umo = event.unified_msg_origin
        self._events[umo].discard(event)
        if not self._events[umo]:
            del self._events[umo]
        self._agent_stop_callbacks.pop(event, None)

    def register_agent_stop_callback(
        self,
        event: AstrMessageEvent,
        callback: Callable[[], object],
    ) -> None:
        """Register the current runner's stop callback for one active event."""
        self._agent_stop_callbacks[event].add(callback)

    def unregister_agent_stop_callback(
        self,
        event: AstrMessageEvent,
        callback: Callable[[], object],
    ) -> None:
        """Remove a runner stop callback after its lifecycle has ended."""
        callbacks = self._agent_stop_callbacks.get(event)
        if callbacks is None:
            return
        callbacks.discard(callback)
        if not callbacks:
            self._agent_stop_callbacks.pop(event, None)

    def get_background_stop_signal(self, event: AstrMessageEvent) -> asyncio.Event:
        """Return the stop signal shared with an event's background wakeups."""
        signal = event.get_extra("_background_stop_signal")
        if not isinstance(signal, asyncio.Event):
            signal = asyncio.Event()
            event.set_extra("_background_stop_signal", signal)
        if event.get_extra("agent_stop_requested"):
            signal.set()
        return signal

    def register_background_task(
        self,
        event: AstrMessageEvent,
        task: asyncio.Task,
    ) -> None:
        """Retain a background task by session until it finishes."""
        if task.done():
            return
        umo = event.unified_msg_origin
        self._background_tasks[umo][task] = event

        def remove_task(done_task: asyncio.Task) -> None:
            tasks = self._background_tasks.get(umo)
            if tasks is not None:
                tasks.pop(done_task, None)
                if not tasks:
                    del self._background_tasks[umo]
            self._background_cancel_requested.discard(done_task)
            if event in self._pending_temp_cleanup and not self.has_background_tasks(
                event
            ):
                self._pending_temp_cleanup.discard(event)
                event.cleanup_temporary_local_files()

        task.add_done_callback(remove_task)
        if (
            self.get_background_stop_signal(event).is_set()
            or umo.partition(":")[0] in self._stopping_platforms
        ):
            self._background_cancel_requested.add(task)
            task.cancel()

    def has_background_tasks(self, event: AstrMessageEvent) -> bool:
        """Return whether the event still owns active background tasks."""
        tasks = self._background_tasks.get(event.unified_msg_origin)
        return bool(tasks) and any(owner is event for owner in tasks.values())

    def cleanup_or_defer_temp_files(self, event: AstrMessageEvent) -> None:
        """Clean up event temp files now, or defer until its background tasks finish.

        Args:
            event: Event exiting its outermost ``event_context()``.
        """
        if self.has_background_tasks(event):
            self._pending_temp_cleanup.add(event)
            return
        self._pending_temp_cleanup.discard(event)
        event.cleanup_temporary_local_files()

    @staticmethod
    def _is_targetless(event: AstrMessageEvent) -> bool:
        return getattr(event, "targetless", False) is True

    def _events_for_umo(
        self, umo: str, *, skip_targetless: bool = False
    ) -> set[AstrMessageEvent]:
        events = {
            event
            for event in self._events.get(umo, ())
            if not (skip_targetless and self._is_targetless(event))
        }
        events.update(
            event
            for task, event in self._background_tasks.get(umo, {}).items()
            if not task.done() and not (skip_targetless and self._is_targetless(event))
        )
        return events

    def _stop_events(
        self,
        umo: str,
        *,
        exclude: AstrMessageEvent | None = None,
        skip_targetless: bool = False,
    ) -> int:
        for event in self._events_for_umo(umo, skip_targetless=skip_targetless):
            if event is not exclude:
                event.stop_event()
                event.clear_result()
        return self._request_agent_stop(
            umo, exclude=exclude, skip_targetless=skip_targetless
        )

    def stop_all(
        self,
        umo: str,
        exclude: AstrMessageEvent | None = None,
    ) -> int:
        """终止指定 UMO 的所有活跃事件。

        取消操作不应投递被取消事件里尚未发送的回复。停止后再清空结果，
        使调度器把事件视为无待发送内容，也避免流式结果在取消后继续输出。

        Args:
            umo: 统一消息来源标识符。
            exclude: 需要排除的事件（通常是发起 reset 的事件本身）。

        Returns:
            被终止的事件数量。
        """
        return self._stop_events(umo, exclude=exclude)

    async def stop_platform(self, platform_id: str) -> None:
        """Stop and drain background executions owned by an adapter.

        Targetless sessions (such as internal cron runs) are never owned by an
        adapter and stay untouched even when they share a UMO with real traffic.
        Work that registers while this teardown is in progress is cancelled
        immediately and drained before teardown completes.

        Args:
            platform_id: Exact adapter instance whose data is being removed.
        """
        self._stopping_platforms.add(platform_id)
        try:
            while True:
                tasks = []
                for umo in set(self._events) | set(self._background_tasks):
                    if umo.partition(":")[0] != platform_id:
                        continue
                    owned_events = self._events_for_umo(umo, skip_targetless=True)
                    owned_background = [
                        task
                        for task, event in self._background_tasks.get(umo, {}).items()
                        if not task.done() and not self._is_targetless(event)
                    ]
                    if owned_events or owned_background:
                        tasks.extend(owned_background)
                        self._stop_events(umo, skip_targetless=True)
                if not tasks:
                    return
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._stopping_platforms.discard(platform_id)

    def _request_agent_stop(
        self,
        umo: str,
        *,
        exclude: AstrMessageEvent | None = None,
        skip_targetless: bool = False,
    ) -> int:
        tasks = self._background_tasks.get(umo, {})
        count = 0
        for event in self._events_for_umo(umo, skip_targetless=skip_targetless):
            if event is exclude:
                continue
            event.set_extra("agent_stop_requested", True)
            self.get_background_stop_signal(event).set()
            for callback in tuple(self._agent_stop_callbacks.get(event, ())):
                try:
                    callback()
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "Failed to stop active Agent for %s: %s",
                        umo,
                        safe_error("", exc),
                    )
            count += 1
        for task, event in tuple(tasks.items()):
            if skip_targetless and self._is_targetless(event):
                continue
            if (
                event is not exclude
                and not task.done()
                and task not in self._background_cancel_requested
            ):
                self._background_cancel_requested.add(task)
                task.cancel()
        return count

    def request_agent_stop_all(
        self,
        umo: str,
        exclude: AstrMessageEvent | None = None,
    ) -> int:
        """请求停止指定 UMO 的所有活跃事件中的 Agent 运行。

        与 stop_all 不同，这里不会调用 event.stop_event()，
        因此不会中断事件传播，后续流程（如历史记录保存）仍可继续。
        """
        return self._request_agent_stop(umo, exclude=exclude)
