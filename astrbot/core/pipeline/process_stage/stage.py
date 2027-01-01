import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing

from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.message.components import Json, UIInteraction
from astrbot.core.message.interactive_ui import (
    ViewResult,
    resolve_view_spec,
    view_store,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.star.star_handler import StarHandlerMetadata
from astrbot.core.utils.active_event_registry import ActiveEventControl

from ..context import PipelineContext
from ..stage import Stage
from ..turn_router import is_passthrough_notice_event
from .method.agent_request import AgentRequestSubStage
from .method.star_request import StarRequestSubStage


class ProcessStage(Stage):
    async def initialize(self, ctx: PipelineContext) -> None:
        self.ctx = ctx
        self.config = ctx.astrbot_config

        self.agent_sub_stage = AgentRequestSubStage()
        btw = self.config.get("btw", {})
        if isinstance(btw, dict) and btw.get("enabled", False):
            from astrbot.core.agent.conversation_loop import ConversationLoop

            self.conversation_loop = ConversationLoop(self.agent_sub_stage)
            await self.conversation_loop.initialize(ctx)
        else:
            self.conversation_loop = None
            await self.agent_sub_stage.initialize(ctx)

        # initialize star request sub stage
        self.star_request_sub_stage = StarRequestSubStage()
        await self.star_request_sub_stage.initialize(ctx)
        if self.conversation_loop is not None:
            from astrbot.core.agent.btw import runtime_registry

            runtime_registry.register(
                ctx.astrbot_config_id, self.conversation_loop.work_sessions
            )
            if self.conversation_loop.work_loop is not None:
                runtime_registry.register_work_loop(
                    ctx.astrbot_config_id, self.conversation_loop.work_loop
                )

    def configure_detached_work(
        self,
        *,
        background_tasks: set[asyncio.Task],
        result_dispatcher: Callable[[AstrMessageEvent], Awaitable[None]],
        event_finalizer: Callable[[AstrMessageEvent], Awaitable[None]],
        active_event_registry: ActiveEventControl | None = None,
    ) -> None:
        """Attach runtime services only to an enabled conversation loop."""
        if self.conversation_loop is not None:
            self.conversation_loop.configure_detached_work(
                background_tasks=background_tasks,
                result_dispatcher=result_dispatcher,
                event_finalizer=event_finalizer,
                active_event_registry=active_event_registry,
            )

    async def close(self) -> None:
        """Reclaim work before this profile's scheduler is replaced."""
        if self.conversation_loop is not None:
            from astrbot.core.agent.btw import runtime_registry

            try:
                await self.conversation_loop.close()
            finally:
                runtime_registry.unregister(
                    self.ctx.astrbot_config_id,
                    self.conversation_loop.work_sessions,
                )
                if self.conversation_loop.work_loop is not None:
                    runtime_registry.unregister_work_loop(
                        self.ctx.astrbot_config_id,
                        self.conversation_loop.work_loop,
                    )

    async def process(
        self,
        event: AstrMessageEvent,
    ) -> AsyncGenerator[None]:
        """处理事件"""
        # View actions arrive authenticated by the Dashboard host and are
        # dispatched only to the owning plugin's action handlers.
        get_ui_interaction = getattr(event, "get_ui_interaction", None)
        if callable(get_ui_interaction) and isinstance(
            get_ui_interaction(),
            UIInteraction,
        ):
            async for _ in self._process_ui_interaction(event):
                yield
            return
        # Dispatch after access/safety checks and preprocessing, before plugins.
        execution_context = getattr(self.ctx, "execution_context", None)
        registry = getattr(execution_context, "session_waiter_registry", None)
        if (
            registry is not None
            and not is_passthrough_notice_event(event)
            and await registry.dispatch(event)
        ):
            event.stop_event()
            return

        activated_handlers: list[StarHandlerMetadata] = event.get_extra(
            "activated_handlers",
        )
        handled_plugin_provider_request = False
        # 有插件 Handler 被激活
        if activated_handlers:
            async for resp in self.star_request_sub_stage.process(event):
                # 生成器返回值处理
                if isinstance(resp, ProviderRequest):
                    # Handler 的 LLM 请求
                    handled_plugin_provider_request = True
                    event.set_extra("provider_request", resp)
                    _t = False
                    async for _ in self.agent_sub_stage.process(event):
                        _t = True
                        yield
                    if not _t:
                        yield
                else:
                    yield
        if handled_plugin_provider_request:
            return

        # 调用 LLM 相关请求
        if not self.ctx.astrbot_config["provider_settings"].get("enable", True):
            return

        if (
            not event._has_send_oper
            and event.get_extra("should_run_llm")
            and not event.call_llm
        ):
            # Skip the default Agent after a handler has already produced output.
            if (
                event.get_result() and not event.is_stopped()
            ) or not event.get_result():
                async for _ in self._dispatch_agent(event):
                    yield

    async def _ui_action_results(
        self,
        event: AstrMessageEvent,
    ) -> AsyncIterator[ViewResult | ProviderRequest | None]:
        """Run the owning plugin's action handlers for one view interaction."""
        async with aclosing(self.star_request_sub_stage.process(event)) as results:
            while True:
                try:
                    yield await asyncio.wait_for(
                        anext(results),
                        timeout=max(
                            0, self._ui_deadline - asyncio.get_running_loop().time()
                        ),
                    )
                except StopAsyncIteration:
                    break

    async def _process_ui_interaction(
        self,
        event: AstrMessageEvent,
    ) -> AsyncGenerator[None]:
        """Handle one authenticated interactive-view action.

        Args:
            event: Event carrying the UI interaction component.
        """
        interaction = event.get_ui_interaction()
        if not isinstance(interaction, UIInteraction):
            return
        update: dict | None = None
        request: ProviderRequest | None = None
        self._ui_deadline = asyncio.get_running_loop().time() + 120
        try:
            resolve_view_spec(
                event.get_extra("ui_plugin_module"),
                interaction.view.name,
                interaction.view.version,
                plugins=self.ctx.plugins,
            )
            if not event.get_extra("activated_handlers"):
                raise ValueError("No UI action handler was activated.")
            async for result in self._ui_action_results(event):
                if isinstance(result, ViewResult):
                    if update is not None:
                        raise ValueError(
                            "Only one view update is permitted per action."
                        )
                    update = result.data
                elif isinstance(result, ProviderRequest):
                    if request is not None or result.conversation is not None:
                        raise ValueError(
                            "Only one request in the current conversation is permitted."
                        )
                    request = result
                else:
                    yield
            error = event.get_extra("ui_action_error")
        except Exception:
            error = {
                "code": "ACTION_FAILED",
                "message": "The plugin action failed or timed out.",
            }
        receipt = await asyncio.to_thread(
            view_store.finish,
            interaction.view.id,
            interaction.interaction_id,
            update,
            error,
        )
        await event.send(MessageChain(chain=[Json(receipt)], type="ui_action_result"))
        event.set_extra("ui_action_acknowledged", True)
        if request is not None and not error:
            await asyncio.to_thread(view_store.get, interaction.view.id)
            event.set_extra("provider_request", request)
            async with aclosing(self.agent_sub_stage.process(event)) as responses:
                async for _ in responses:
                    yield

    def _dispatch_agent(self, event: AstrMessageEvent) -> AsyncGenerator[None]:
        """Use the conversation entry only when the profile enables BTW."""
        if self.conversation_loop is not None:
            return self.conversation_loop.process(event)
        return self.agent_sub_stage.process(event)
