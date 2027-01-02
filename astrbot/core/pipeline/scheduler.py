import asyncio
from collections.abc import AsyncGenerator, Awaitable
from contextlib import asynccontextmanager
from time import time
from typing import Protocol, cast

from astrbot import logger
from astrbot.core.log import log_context
from astrbot.core.message.components import Json, UIInteraction
from astrbot.core.message.interactive_ui import view_store
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import (
    AstrMessageEvent,
    event_context,
)
from astrbot.core.utils.trace import trace_execution

from .bootstrap import builtin_stage_classes
from .context import PipelineContext
from .result_decorate.stage import ResultDecorateStage
from .stage import Stage

_UNWIND_CLOSE_TIMEOUT = 2.0


class _EmptyCompletionEvent(Protocol):
    """An adapter event that accepts an empty completion signal."""

    def send(self, message: MessageChain | None) -> Awaitable[object]: ...


def _drop_webchat_back_queue(event: AstrMessageEvent) -> None:
    queue_manager = getattr(event, "_webchat_queue_manager", None)
    remove_back_queue = getattr(queue_manager, "remove_back_queue", None)
    if callable(remove_back_queue):
        message_id = getattr(event.message_obj, "message_id", None)
        if message_id is not None:
            remove_back_queue(str(message_id))


@asynccontextmanager
async def _preserving_aclosing(agen: AsyncGenerator[None]):
    """Close a stage generator without masking an active exception.

    A close failure while an exception or cancellation is already unwinding
    is logged instead of replacing the original failure. Without an active
    exception the close failure propagates, and cancellation is never
    swallowed.

    Args:
        agen: Async generator returned by a stage's ``process`` method.
    """
    body_raised = False
    try:
        try:
            yield agen
        except BaseException:
            body_raised = True
            raise
    finally:
        try:
            await agen.aclose()
        except asyncio.CancelledError:
            raise
        except Exception:
            if not body_raised:
                raise
            logger.warning(
                "Failed to close stage generator after a pipeline failure.",
                exc_info=True,
            )


async def send_closing_frame(event: AstrMessageEvent, *, unwinding: bool) -> None:
    """Send the transport closing frame once for stream-oriented events.

    Args:
        event: Event whose response stream should close.
        unwinding: Whether the pipeline is unwinding from an error or cancellation.
    """
    if event.get_extra("_pipeline_closing_handled"):
        return
    if event.get_extra("skip_empty_completion"):
        return
    event.set_extra("_pipeline_closing_handled", True)
    if not event.requires_empty_completion:
        return
    try:
        async with asyncio.timeout(_UNWIND_CLOSE_TIMEOUT if unwinding else None):
            await cast(_EmptyCompletionEvent, event).send(None)
    except asyncio.CancelledError:
        _drop_webchat_back_queue(event)
        raise
    except Exception:
        _drop_webchat_back_queue(event)
        if not unwinding:
            raise
        logger.exception("Failed to send closing frame after pipeline failure.")


class PipelineScheduler:
    """管道调度器，负责调度各个阶段的执行"""

    _PIPELINE_SLOW_LOG_THRESHOLD_S = 1.0

    def __init__(self, context: PipelineContext) -> None:
        self.ctx = context  # 上下文对象
        self.stage_classes = builtin_stage_classes()
        self.stages: list[Stage] = []  # 存储阶段实例

    async def initialize(self) -> None:
        """初始化管道调度器时, 初始化所有阶段"""
        for stage_cls in self.stage_classes:
            stage_instance = stage_cls()  # 创建实例
            await stage_instance.initialize(self.ctx)
            self.stages.append(stage_instance)
        for stage in self.stages:
            configure = getattr(stage, "configure_detached_work", None)
            if callable(configure):
                configure(
                    background_tasks=self.ctx.execution_context.background_tasks,
                    active_event_registry=self.ctx.execution_context.active_event_registry,
                    result_dispatcher=self.deliver_detached_result,
                    event_finalizer=self.finalize_detached_event,
                )

    async def close(self) -> None:
        """Close profile-owned background work before replacing this scheduler."""
        for stage in reversed(self.stages):
            close = getattr(stage, "close", None)
            if callable(close):
                await cast(Awaitable[None], close())

    async def deliver_detached_result(self, event: AstrMessageEvent) -> None:
        """Replay response decoration and delivery with onion ordering intact."""
        index = next(
            (
                i
                for i, stage in enumerate(self.stages)
                if isinstance(stage, ResultDecorateStage)
            ),
            None,
        )
        if index is None:
            raise RuntimeError("ResultDecorateStage is not configured")
        if not event.is_stopped():
            await self._process_stages(event, index)

    async def finalize_detached_event(self, event: AstrMessageEvent) -> None:
        """Complete a retained request once, then release its resources."""
        if event.get_extra("btw_detached_work_finished"):
            return
        event.set_extra("btw_detached_work_finished", True)
        try:
            await send_closing_frame(event, unwinding=False)
        finally:
            self.ctx.execution_context.active_event_registry.cleanup_or_defer_temp_files(
                event
            )
            self.ctx.execution_context.active_event_registry.unregister(event)

    async def _settle_ui_interaction(self, event: AstrMessageEvent) -> None:
        """Finish an unanswered view action with a safe failure receipt.

        Args:
            event: Event that may still carry an unacknowledged interaction.
        """
        get_ui_interaction = getattr(event, "get_ui_interaction", None)
        if not callable(get_ui_interaction):
            return
        interaction = get_ui_interaction()
        if not isinstance(interaction, UIInteraction):
            return
        if event.get_extra("ui_action_acknowledged"):
            return
        receipt = await asyncio.to_thread(
            view_store.finish,
            interaction.view.id,
            interaction.interaction_id,
            error={
                "code": "ACTION_FAILED",
                "message": "The action was not completed.",
            },
        )
        await event.send(MessageChain(chain=[Json(receipt)], type="ui_action_result"))

    async def _process_stages(self, event: AstrMessageEvent, from_stage=0) -> None:
        """依次执行各个阶段

        Args:
            event (AstrMessageEvent): 事件对象
            from_stage (int): 从第几个阶段开始执行, 默认从0开始

        """
        for i in range(from_stage, len(self.stages)):
            stage = self.stages[i]  # 获取当前要执行的阶段
            # logger.debug(f"执行阶段 {stage.__class__.__name__}")
            coroutine = stage.process(
                event,
            )  # 调用阶段的process方法, 返回协程或者异步生成器

            if isinstance(coroutine, AsyncGenerator):
                # 如果返回的是异步生成器, 实现洋葱模型的核心
                agen = cast(AsyncGenerator[None], coroutine)
                async with _preserving_aclosing(agen) as closing_agen:
                    async for _ in closing_agen:
                        # 此处是前置处理完成后的暂停点(yield), 下面开始执行后续阶段
                        was_stopped = event.is_stopped()
                        if was_stopped and event.get_result() is None:
                            logger.debug(
                                f"阶段 {stage.__class__.__name__} 已终止事件传播。",
                            )
                            return

                        # 递归调用, 处理所有后续阶段
                        await self._process_stages(event, i + 1)

                        # 此处是后续所有阶段处理完毕后返回的点, 执行后置处理
                        if was_stopped or event.is_stopped():
                            logger.debug(
                                f"阶段 {stage.__class__.__name__} 已终止事件传播。",
                            )
                            return
            else:
                # 如果返回的是普通协程(不含yield的async函数), 则不进入下一层(基线条件)
                # 简单地等待它执行完成, 然后继续执行下一个阶段
                await coroutine

                if event.is_stopped():
                    logger.debug(f"阶段 {stage.__class__.__name__} 已终止事件传播。")
                    break

    async def execute(self, event: AstrMessageEvent) -> None:
        """执行 pipeline

        Args:
            event (AstrMessageEvent): 事件对象

        """
        self.ctx.execution_context.active_event_registry.register(event)
        started_at = time()
        with (
            log_context(event.get_platform_id(), event.get_platform_name()),
            event_context(event, self.ctx.execution_context.active_event_registry),
            trace_execution(event.trace),
        ):
            try:
                unwinding = False
                try:
                    await self._process_stages(event)
                except BaseException:
                    unwinding = True
                    raise
                finally:
                    await self._settle_ui_interaction(event)
                    # Only adapters whose send implementation accepts ``None`` set
                    # ``requires_empty_completion``. The base event contract
                    # deliberately remains message-only. Coalesced fragments skip
                    # this so WebChat does not emit ``end`` before the later flush
                    # event replies.
                    if not event.get_extra("btw_detached_work"):
                        await send_closing_frame(event, unwinding=unwinding)

                elapsed = time() - started_at
                if elapsed >= self._PIPELINE_SLOW_LOG_THRESHOLD_S:
                    logger.info(
                        "pipeline completed in %.2fs. platform=%s session=%s message=%s",
                        elapsed,
                        event.get_platform_id(),
                        event.unified_msg_origin,
                        event.get_message_outline(),
                    )
                else:
                    logger.debug("pipeline execution completed.")
            finally:
                try:
                    if not event.get_extra("btw_detached_work"):
                        self.ctx.execution_context.active_event_registry.unregister(
                            event
                        )
                    # A work submission acknowledges its request before the work loop
                    # registers the background run.  Ending the event is the last chance
                    # to reclaim a queued task whose request stopped in between.
                    if event.get_extra("btw_work_session_id"):
                        from astrbot.core.agent.btw import runtime_registry

                        await runtime_registry.cancel_pending_work(event)
                finally:
                    if not event.get_extra("btw_detached_work"):
                        await send_closing_frame(event, unwinding=True)
