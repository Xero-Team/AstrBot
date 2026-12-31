"""本地 Agent 模式的 LLM 调用 Stage"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, nullcontext
from copy import deepcopy
from dataclasses import replace
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from astrbot import logger
from astrbot.core.agent.follow_up import FollowUpCapture
from astrbot.core.agent.llm_types import (
    LLMResponse,
    ProviderRequest,
)
from astrbot.core.agent.loop_policy import (
    btw_config as btw_config_for,
)
from astrbot.core.agent.loop_policy import is_btw_enabled, loop_mode_of
from astrbot.core.agent.message import (
    Message,
    dump_messages_with_checkpoints,
)
from astrbot.core.agent.request_preparation import (
    image_compress_args_from_settings,
    prepare_provider_request,
)
from astrbot.core.agent.response import AgentStats
from astrbot.core.agent.run_state import (
    ACK_DELIVERY_RECEIPT_EXTRA,
    ACK_HISTORY_PROJECTION_EXTRA,
    WORK_FAILED_EXTRA,
    stop_requested,
)
from astrbot.core.assistant_history import (
    AssistantHistoryCommitter,
    AssistantHistoryFinalized,
    AssistantHistoryProjection,
    PendingAssistantHistory,
    build_pending_assistant_history,
    make_projection,
)
from astrbot.core.astr_agent_runtime.main_agent.builder import (
    MainAgentBuildResult,
    build_main_agent,
    local_agent_runtime_from_profile,
)
from astrbot.core.astr_agent_runtime.main_agent.config import (
    LLM_ERROR_MESSAGE_EXTRA_KEY,
)
from astrbot.core.astr_agent_runtime.main_agent.providers import (
    _set_llm_error_message,
)
from astrbot.core.astr_agent_runtime.runner import (
    AgentRunner,
    build_agent_error_chain,
    run_agent,
)
from astrbot.core.conversation_mgr import load_sanitized_history
from astrbot.core.group_sender_concurrency import (
    ConcurrentTurn,
    bind_concurrent_turn,
    is_group_sender_concurrent,
    sender_id_of,
    session_lock_key,
)
from astrbot.core.message.components import (
    ComponentType,
    File,
    Image,
    Record,
    Reply,
    Video,
)
from astrbot.core.message.message_event_result import (
    MessageChain,
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.send_result import DeliveryReceipt
from astrbot.core.prompt_error_reply import (
    get_agent_error_message,
)
from astrbot.core.star.session_llm_manager import SessionServiceManager
from astrbot.core.star.star_handler import EventType
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.plugin_scope import plugin_scope
from astrbot.core.utils.task_utils import create_tracked_task

from ....context import PipelineContext, call_event_hook

_FALLBACK_HISTORY_COMMITTER = AssistantHistoryCommitter()
_MAX_PENDING_QUEUE_TURNS = 32
_STOP_HISTORY_USER_TEXT = "Stop output."
_STOP_HISTORY_ASSISTANT_TEXT = "Output stopped."


async def _prepare_file_attachments(event: AstrMessageEvent) -> None:
    """Download file attachments before acquiring the session lock.

    ``File.get_file`` caches the fetched bytes on the component, so the later
    in-lock attachment pass becomes a no-op instead of serializing the session
    behind a network download.

    Args:
        event: Incoming event whose direct and quoted files should be prepared.

    Returns:
        None.
    """
    for component in event.message_obj.message:
        if isinstance(component, File):
            await component.get_file()
        elif isinstance(component, Reply) and component.chain:
            for reply_component in component.chain:
                if isinstance(reply_component, File):
                    await reply_component.get_file()


def _current_turn_start(message_to_save: list[dict]) -> int | None:
    return next(
        (
            index
            for index in range(len(message_to_save) - 1, -1, -1)
            if message_to_save[index].get("role") == "user"
            and not message_to_save[index].get("_turn_continuation")
        ),
        None,
    )


def _history_merge_fields(
    base_history: object,
    message_to_save: list[dict],
    checkpoint_id: str | None,
) -> tuple[list | None, int | None, int | None]:
    if not isinstance(base_history, list):
        return None, None, None
    unit_start = _current_turn_start(message_to_save)
    expected_total = len(message_to_save) + 1
    if checkpoint_id:
        expected_total += 1
    return base_history, unit_start, expected_total


class _PreparedAgentTurn(NamedTuple):
    agent_runner: AgentRunner
    req: ProviderRequest
    provider: Any
    reset_coro: Any | None
    stream_to_general: bool
    show_reasoning: bool


class InternalAgentSubStage:
    async def initialize(self, ctx: PipelineContext) -> None:
        self.ctx = ctx
        if ctx.preferences is None:
            raise RuntimeError("InternalAgentSubStage requires shared preferences")
        self.session_services = SessionServiceManager(ctx.preferences)
        conf = ctx.astrbot_config
        settings = conf["provider_settings"]
        self.streaming_response: bool = settings["streaming_response"]
        self.unsupported_streaming_strategy: str = settings[
            "unsupported_streaming_strategy"
        ]
        self.show_tool_use: bool = settings.get("show_tool_use_status", True)
        self.show_tool_call_result: bool = settings.get("show_tool_call_result", False)
        self.buffer_intermediate_messages: bool = settings.get(
            "buffer_intermediate_messages",
            False,
        )
        self.show_reasoning = settings.get("display_reasoning_text", False)
        self.conv_manager = ctx.execution_context.conversation_manager
        self.main_agent_cfg, self.max_step = local_agent_runtime_from_profile(
            conf,
            timezone=self.ctx.execution_context.get_config().get("timezone"),
        )
        self.tool_call_timeout = self.main_agent_cfg.tool_call_timeout
        self.tool_schema_mode = self.main_agent_cfg.tool_schema_mode
        self.sanitize_context_by_modalities = (
            self.main_agent_cfg.sanitize_context_by_modalities
        )
        self.kb_agentic_mode = self.main_agent_cfg.kb_agentic_mode
        self.llm_compress_instruction = self.main_agent_cfg.llm_compress_instruction
        self.llm_compress_keep_recent_ratio = (
            self.main_agent_cfg.llm_compress_keep_recent_ratio
        )
        self.llm_compress_provider_id = self.main_agent_cfg.llm_compress_provider_id
        self.fallback_max_context_tokens = (
            self.main_agent_cfg.fallback_max_context_tokens
        )
        self.llm_safety_mode = self.main_agent_cfg.llm_safety_mode
        self.safety_mode_strategy = self.main_agent_cfg.safety_mode_strategy
        self.computer_use_runtime = self.main_agent_cfg.computer_use_runtime
        self.add_cron_tools = self.main_agent_cfg.add_cron_tools

    def _prepare_group_sender_concurrency(
        self,
        event: AstrMessageEvent,
        streaming_response: bool,
    ) -> tuple[bool, str, AbstractAsyncContextManager[None], bool]:
        concurrent = is_group_sender_concurrent(event, self._profile_config(event))
        if concurrent:
            streaming_response = False
        lock_key = session_lock_key(
            event.unified_msg_origin,
            sender_id_of(event),
            concurrent=concurrent,
        )
        outbound_gate = getattr(
            self.ctx.execution_context,
            "group_outbound_gate",
            None,
        )
        turn_cm: AbstractAsyncContextManager[None] = nullcontext()
        if concurrent and outbound_gate is not None:
            turn_cm = bind_concurrent_turn(
                ConcurrentTurn(
                    umo=event.unified_msg_origin,
                    event=event,
                    gate=outbound_gate,
                )
            )
            event.set_extra("_group_outbound_turn", True)
            event.set_extra("_group_outbound_gate", outbound_gate)
            event.set_extra("_group_outbound_umo", event.unified_msg_origin)
        return concurrent, lock_key, turn_cm, streaming_response

    def _register_follow_up_runner(
        self,
        event: AstrMessageEvent,
        agent_runner: AgentRunner,
        concurrent: bool,
    ) -> None:
        sender_id = sender_id_of(event) if concurrent else None
        event.set_extra("_follow_up_sender_id", sender_id)
        if sender_id:
            self.ctx.execution_context.follow_up_coordinator.register_active_runner(
                event.unified_msg_origin,
                agent_runner,
                sender_id=sender_id,
            )
            return
        self.ctx.execution_context.follow_up_coordinator.register_active_runner(
            event.unified_msg_origin,
            agent_runner,
        )

    def _unregister_follow_up_runner(
        self,
        event: AstrMessageEvent,
        agent_runner: AgentRunner,
    ) -> None:
        sender_id = event.get_extra("_follow_up_sender_id")
        if sender_id:
            self.ctx.execution_context.follow_up_coordinator.unregister_active_runner(
                event.unified_msg_origin,
                agent_runner,
                sender_id=sender_id,
            )
            return
        self.ctx.execution_context.follow_up_coordinator.unregister_active_runner(
            event.unified_msg_origin,
            agent_runner,
        )

    def _profile_config(self, event: AstrMessageEvent) -> dict:
        getter = getattr(self.ctx.execution_context, "get_config", None)
        if callable(getter):
            try:
                config = getter(umo=event.unified_msg_origin)
            except TypeError:
                config = getter()
            if isinstance(config, dict):
                return config
        config = getattr(self.ctx, "astrbot_config", None)
        return config if isinstance(config, dict) else {}

    def _follow_up_mode(self, event: AstrMessageEvent) -> str:
        """Return the event profile's mode for messages received mid-generation."""
        agent_runner = self._profile_config(event).get("agent_runner")
        if not isinstance(agent_runner, dict):
            return "steer"
        runner_config = agent_runner.get("config")
        if not isinstance(runner_config, dict):
            return "steer"
        misc = runner_config.get("misc")
        if not isinstance(misc, dict):
            return "steer"
        return "queue" if misc.get("follow_up_mode") == "queue" else "steer"

    async def _send_llm_error_message(self, event: AstrMessageEvent) -> None:
        await event.send(build_agent_error_chain(event, get_agent_error_message(event)))

    async def _refresh_prepared_request(
        self,
        req: ProviderRequest,
        provider,
    ) -> None:
        """Prepare media after OnLLMRequestEvent so plugin replacements are converted."""
        settings = getattr(self.main_agent_cfg, "provider_settings", None)
        enabled, max_size, quality = image_compress_args_from_settings(
            settings if isinstance(settings, dict) else None
        )
        prepared = await prepare_provider_request(
            req,
            provider=provider,
            image_compress_enabled=enabled,
            image_max_size=max_size,
            image_quality=quality,
        )
        req.image_urls = prepared.image_urls
        req.audio_urls = prepared.audio_urls
        req.extra_user_content_parts = prepared.extra_user_content_parts
        req.prepared_content = prepared.prepared_content
        req.contexts = prepared.contexts

    async def _finalize_agent_response(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
        agent_runner: AgentRunner,
        *,
        history_saved: bool,
    ) -> None:
        """Record Agent facts, then finalize accepted assistant history separately."""
        final_resp = agent_runner.get_final_llm_resp()
        event.trace.record(
            "astr_agent_complete",
            stats=agent_runner.stats.to_dict(),
            resp=final_resp.completion_text if final_resp else None,
        )
        if (
            agent_runner.done()
            and not history_saved
            and (not event.is_stopped() or agent_runner.was_aborted())
        ):
            pending = await self._capture_pending_history(event, req, agent_runner)
            await self._finalize_pending_history(event, req, pending)

    async def _build_checked_agent_runner(
        self,
        event: AstrMessageEvent,
        streaming_response: bool,
    ) -> MainAgentBuildResult | None:
        """Build a runner and reject configured provider endpoints unsafe for use."""
        profile = self._profile_config(event)
        btw = btw_config_for(profile)
        provider_id_override = ""
        if is_btw_enabled(profile):
            loop = loop_mode_of(event.get_extra("btw_loop"))
            loop_config = btw.get(f"{loop}_loop", {})
            if isinstance(loop_config, dict):
                provider_id = loop_config.get("provider_id", "")
                if isinstance(provider_id, str):
                    provider_id_override = provider_id.strip()
        build_cfg = replace(
            self.main_agent_cfg,
            streaming_response=streaming_response,
            provider_id_override=provider_id_override,
        )
        build_result = await build_main_agent(
            event=event,
            plugin_context=self.ctx.execution_context,
            config=build_cfg,
            apply_reset=False,
            prepare_request=False,
        )
        if build_result is None:
            if event.get_extra(LLM_ERROR_MESSAGE_EXTRA_KEY):
                await self._send_llm_error_message(event)
            return None

        api_base = build_result.provider.provider_config.get("api_base", "")
        if _is_blocked_provider_api_base(api_base):
            _set_llm_error_message(event, "blockedProvider", api_base=api_base)
            logger.error(
                "Provider API base %s was blocked for security reasons",
                safe_error("", api_base),
            )
            await self._send_llm_error_message(event)
            return None
        return build_result

    async def _handle_mcp_interaction_response(self, event: AstrMessageEvent) -> bool:
        """Consume an MCP input interaction answer carried by this event.

        Args:
            event: Incoming message event.

        Returns:
            True when the event answered a pending MCP interaction request.
        """
        provider_manager = getattr(self.ctx.execution_context, "provider_manager", None)
        mcp_interactions = getattr(
            getattr(provider_manager, "tool_manager", None),
            "mcp_interaction_coordinator",
            None,
        )
        if mcp_interactions is None or not await mcp_interactions.respond_from_event(
            event
        ):
            return False
        event.set_extra("_mcp_input_response", True)
        return True

    @staticmethod
    def _has_llm_request_input(event: AstrMessageEvent) -> bool:
        """Return whether the event carries input that warrants an LLM request.

        Args:
            event: Incoming message event.

        Returns:
            True when the event has an explicit provider request, message text,
            media, quoted reply, or structured content.
        """
        has_provider_request = event.get_extra("provider_request") is not None
        has_valid_message = bool(event.message_str and event.message_str.strip())
        has_media_content = any(
            isinstance(comp, (Image, File, Record, Video))
            for comp in event.message_obj.message
        )
        has_reply = any(isinstance(comp, Reply) for comp in event.message_obj.message)
        has_structured_content = any(
            comp.type
            not in {
                ComponentType.Plain,
                ComponentType.Mention,
                ComponentType.MentionAll,
            }
            for comp in event.message_obj.message
        )
        return (
            has_provider_request
            or has_valid_message
            or has_media_content
            or has_reply
            or has_structured_content
        )

    def _try_capture_follow_up_ticket(
        self,
        event: AstrMessageEvent,
        *,
        is_detached_work: bool,
        follow_up_mode: str,
    ) -> FollowUpCapture | None:
        """Capture a mid-generation follow-up ticket when the mode allows it.

        Args:
            event: Incoming message event.
            is_detached_work: Whether the event belongs to detached work.
            follow_up_mode: Profile follow-up mode (``"steer"`` or ``"queue"``).

        Returns:
            The captured ticket, or ``None`` when capture is not applicable.
        """
        return (
            None
            if is_detached_work or follow_up_mode == "queue"
            else self.ctx.execution_context.follow_up_coordinator.try_capture(event)
        )

    @staticmethod
    def _announce_consumed_follow_up(
        event: AstrMessageEvent,
        capture: FollowUpCapture,
    ) -> None:
        """Publish an already-consumed follow-up ticket on the event.

        Args:
            event: Incoming message event.
            capture: Captured ticket already marked as consumed.

        Returns:
            None.
        """
        follow_up = {"target_run_id": capture.target_run_id}
        if capture.target_turn_id and event.get_platform_name() == "webchat":
            follow_up["_target_turn_id"] = capture.target_turn_id
        event.set_extra("_follow_up_captured", follow_up)
        logger.info(
            "Follow-up ticket already consumed, stopping processing. umo=%s, seq=%s",
            event.unified_msg_origin,
            capture.ticket.seq,
        )

    @staticmethod
    async def _send_typing_best_effort(event: AstrMessageEvent) -> None:
        """Request a typing indicator without failing the agent turn.

        Args:
            event: Incoming message event.

        Returns:
            None.
        """
        if event.is_callback_event():
            return
        try:
            await event.send_typing()
        except Exception as exc:
            logger.warning("send_typing failed: %s", safe_error("", exc))

    async def _llm_disabled_for_event(self, event: AstrMessageEvent) -> bool:
        """Return whether LLM processing is disabled for this event profile.

        Args:
            event: Incoming message event.

        Returns:
            True when the profile disables provider requests or the session
            service manager rejects the request.
        """
        current_config = self._profile_config(event)
        llm_disabled = not current_config.get("provider_settings", {}).get(
            "enable", True
        )
        session_services = getattr(self, "session_services", None)
        if not llm_disabled and session_services is not None:
            llm_disabled = not await session_services.should_process_llm_request(event)
        return llm_disabled

    @staticmethod
    async def _enter_turn_contexts(
        stack: AsyncExitStack,
        turn_cm: AbstractAsyncContextManager[None],
        session_lock: Any,
    ) -> bool:
        """Enter the concurrent-turn and session-lock contexts.

        Args:
            stack: Exit stack owning both contexts for the rest of the turn.
            turn_cm: Concurrent-turn context bound to the outbound gate.
            session_lock: Session lock context guarding the LLM request.

        Returns:
            False when the session lock queue is already full.
        """
        await stack.enter_async_context(turn_cm)
        try:
            await stack.enter_async_context(session_lock)
        except asyncio.QueueFull:
            return False
        return True

    async def _start_agent_turn(
        self,
        event: AstrMessageEvent,
        streaming_response: bool,
        concurrent: bool,
        *,
        is_detached_work: bool,
    ) -> _PreparedAgentTurn | None:
        """Build the checked agent runner and attach per-turn request state.

        Args:
            event: Incoming message event.
            streaming_response: Whether this turn streams its response.
            concurrent: Whether the turn is a concurrent group-sender turn.
            is_detached_work: Whether the event belongs to detached work.

        Returns:
            The prepared turn state, or ``None`` when the runner cannot be built.
        """
        build_result = await self._build_checked_agent_runner(
            event,
            streaming_response,
        )
        if build_result is None:
            if is_detached_work:
                event.set_extra(WORK_FAILED_EXTRA, True)
            return None

        agent_runner = build_result.agent_runner
        req = build_result.provider_request
        history_committer = getattr(
            self.ctx.execution_context,
            "assistant_history_committer",
            _FALLBACK_HISTORY_COMMITTER,
        )
        event.set_extra(
            "_assistant_history_sequence",
            history_committer.next_sequence(),
        )
        provider = build_result.provider
        if concurrent and req.conversation is not None:
            event.set_extra(
                "_history_merge_base",
                deepcopy(load_sanitized_history(req.conversation.history)),
            )

        stream_to_general = (
            self.unsupported_streaming_strategy == "turn_off"
            and not event.platform_meta.support_streaming_message
        )
        show_reasoning = self.show_reasoning
        enable_reasoning = event.get_extra("enable_reasoning")
        if enable_reasoning is not None:
            show_reasoning = bool(enable_reasoning)
        return _PreparedAgentTurn(
            agent_runner=agent_runner,
            req=req,
            provider=provider,
            reset_coro=build_result.reset_coro,
            stream_to_general=stream_to_general,
            show_reasoning=show_reasoning,
        )

    async def _before_llm_request(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
        reset_coro: Any | None,
    ) -> bool:
        """Run the OnLLMRequestEvent hook before preparing the provider request.

        Args:
            event: Incoming message event.
            req: Provider request about to be sent.
            reset_coro: Pending agent reset coroutine closed when the hook stops.

        Returns:
            True when a handler stopped request processing.
        """
        if await call_event_hook(
            event,
            EventType.OnLLMRequestEvent,
            req,
            handler_registry=self.ctx.handlers,
            plugin_registry=self.ctx.plugins,
        ):
            if reset_coro:
                reset_coro.close()
            return True
        return False

    async def _apply_prepared_request(
        self,
        req: ProviderRequest,
        provider: Any,
        reset_coro: Any | None,
    ) -> None:
        """Refresh prepared request media, then apply the pending agent reset.

        Args:
            req: Provider request to refresh.
            provider: Chat model used to prepare the request.
            reset_coro: Pending agent reset coroutine, if any.

        Returns:
            None.
        """
        await self._refresh_prepared_request(req, provider)

        # apply reset
        if reset_coro:
            await reset_coro

    def _bind_runner_stop_callback(
        self,
        event: AstrMessageEvent,
        agent_runner: AgentRunner,
    ) -> Any | None:
        """Register the runner stop callback for the active event.

        Args:
            event: Incoming message event.
            agent_runner: Agent runner executing the turn.

        Returns:
            The registered stop callback, or ``None`` when the runner exposes
            no stop callback or no active event registry exists.
        """
        candidate_stop_callback = getattr(
            agent_runner,
            "request_stop",
            None,
        )
        if not callable(candidate_stop_callback):
            return None
        registry = getattr(
            self.ctx.execution_context,
            "active_event_registry",
            None,
        )
        if registry is None:
            return None
        registry.register_agent_stop_callback(event, candidate_stop_callback)
        return candidate_stop_callback

    @staticmethod
    def _streaming_finish_result(
        agent_runner: AgentRunner,
    ) -> MessageEventResult | None:
        """Build the terminal streaming result from a finished agent run.

        Args:
            agent_runner: Agent runner that has completed its turn.

        Returns:
            The terminal ``STREAMING_FINISH`` result, or ``None`` when the
            runner has no final LLM response.
        """
        final_llm_resp = agent_runner.get_final_llm_resp()
        if not final_llm_resp:
            return None
        if final_llm_resp.completion_text:
            chain = MessageChain().message(final_llm_resp.completion_text).chain
        elif final_llm_resp.result_chain:
            chain = final_llm_resp.result_chain.chain
        else:
            chain = MessageChain().chain
        return MessageEventResult(
            chain=chain,
            result_content_type=ResultContentType.STREAMING_FINISH,
        )

    def _release_runner_registrations(
        self,
        event: AstrMessageEvent,
        agent_runner: AgentRunner,
        *,
        runner_registered: bool,
        runner_stop_callback: Any | None,
    ) -> None:
        """Undo follow-up runner and stop-callback registrations for a turn.

        Args:
            event: Incoming message event.
            agent_runner: Agent runner that executed the turn.
            runner_registered: Whether the runner was registered for follow-ups.
            runner_stop_callback: Registered stop callback, if any.

        Returns:
            None.
        """
        if runner_registered:
            self._unregister_follow_up_runner(event, agent_runner)
        if runner_stop_callback is not None:
            self.ctx.execution_context.active_event_registry.unregister_agent_stop_callback(
                event,
                runner_stop_callback,
            )

    async def process(self, event: AstrMessageEvent) -> AsyncGenerator[None]:
        follow_up_capture: FollowUpCapture | None = None
        follow_up_consumed_marked = False
        follow_up_activated = False
        typing_requested = False
        is_detached_work = bool(event.get_extra("btw_detached_work"))
        try:
            from astrbot.core.streaming_override import resolve_streaming_response

            streaming_response = await resolve_streaming_response(
                event,
                getattr(self.ctx, "astrbot_config", None),
                getattr(self.ctx, "preferences", None),
                default=self.streaming_response,
            )

            if await self._handle_mcp_interaction_response(event):
                return

            if not self._has_llm_request_input(event):
                logger.debug("skip llm request: empty message and no provider_request")
                return

            logger.debug("ready to request llm provider")
            follow_up_mode = self._follow_up_mode(event)
            follow_up_capture = self._try_capture_follow_up_ticket(
                event,
                is_detached_work=is_detached_work,
                follow_up_mode=follow_up_mode,
            )
            if follow_up_capture:
                (
                    follow_up_consumed_marked,
                    follow_up_activated,
                ) = await self.ctx.execution_context.follow_up_coordinator.prepare_capture(
                    follow_up_capture
                )
                if follow_up_consumed_marked:
                    self._announce_consumed_follow_up(event, follow_up_capture)
                    return

            typing_requested = True
            await self._send_typing_best_effort(event)
            if await call_event_hook(
                event,
                EventType.OnWaitingLLMRequestEvent,
                handler_registry=self.ctx.handlers,
                plugin_registry=self.ctx.plugins,
            ):
                return

            concurrent, lock_key, turn_cm, streaming_response = (
                self._prepare_group_sender_concurrency(event, streaming_response)
            )
            work_lock = event.get_extra("btw_agent_lock_key")
            if is_detached_work and isinstance(work_lock, str) and work_lock:
                lock_key = work_lock

            await _prepare_file_attachments(event)

            pending_limit = (
                _MAX_PENDING_QUEUE_TURNS
                if follow_up_mode == "queue" and not is_detached_work
                else None
            )
            session_lock = self.ctx.execution_context.session_lock_manager.acquire_lock(
                lock_key,
                max_pending=pending_limit,
                should_abort=lambda: stop_requested(event),
            )

            async with AsyncExitStack() as stack:
                if not await self._enter_turn_contexts(stack, turn_cm, session_lock):
                    logger.debug("Skipped new Agent turn: session queue is full")
                    return
                logger.debug("acquired session lock for llm request")
                if stop_requested(event):
                    logger.debug(
                        "Event was stopped while waiting for the session lock; "
                        "skipping request for %s.",
                        event.unified_msg_origin,
                    )
                    return
                if await self._llm_disabled_for_event(event):
                    logger.debug(
                        "LLM was disabled while waiting for the session lock; "
                        "skipping request for %s.",
                        event.unified_msg_origin,
                    )
                    return
                turn = await self._start_agent_turn(
                    event,
                    streaming_response,
                    concurrent,
                    is_detached_work=is_detached_work,
                )
                if turn is None:
                    return
                agent_runner = turn.agent_runner
                req = turn.req
                provider = turn.provider
                reset_coro = turn.reset_coro
                runner_registered = False
                runner_stop_callback = None
                history_saved = False
                try:
                    if await self._before_llm_request(event, req, reset_coro):
                        return
                    await self._apply_prepared_request(req, provider, reset_coro)
                    runner_stop_callback = self._bind_runner_stop_callback(
                        event, agent_runner
                    )
                    if not is_detached_work:
                        self._register_follow_up_runner(event, agent_runner, concurrent)
                        runner_registered = True
                    event.trace.record(
                        "astr_agent_prepare",
                        prompt_id=event.get_extra("_trace_prompt_id"),
                        system_prompt=req.system_prompt,
                        tools=req.func_tool.names() if req.func_tool else [],
                        stream=streaming_response,
                        chat_provider={
                            "id": provider.provider_config.get("id", ""),
                            "model": provider.get_model(),
                        },
                    )

                    if streaming_response and not turn.stream_to_general:
                        # 流式响应
                        event.set_result(
                            MessageEventResult()
                            .set_result_content_type(ResultContentType.STREAMING_RESULT)
                            .set_async_stream(
                                self._stream_with_pending_history(
                                    event,
                                    req,
                                    agent_runner,
                                    run_agent(
                                        agent_runner,
                                        self.max_step,
                                        self.show_tool_use,
                                        self.show_tool_call_result,
                                        show_reasoning=turn.show_reasoning,
                                        buffer_intermediate_messages=self.buffer_intermediate_messages,
                                    ),
                                    plugin_id=getattr(req, "_plugin_id", None),
                                ),
                            ),
                        )
                        yield
                        if agent_runner.done():
                            finish_result = self._streaming_finish_result(agent_runner)
                            if finish_result is not None:
                                event.set_result(finish_result)
                    else:
                        with plugin_scope(getattr(req, "_plugin_id", None)):
                            async for _ in run_agent(
                                agent_runner,
                                self.max_step,
                                self.show_tool_use,
                                self.show_tool_call_result,
                                turn.stream_to_general,
                                show_reasoning=turn.show_reasoning,
                                buffer_intermediate_messages=self.buffer_intermediate_messages,
                            ):
                                yield

                    await self._finalize_agent_response(
                        event,
                        req,
                        agent_runner,
                        history_saved=history_saved,
                    )
                finally:
                    self._release_runner_registrations(
                        event,
                        agent_runner,
                        runner_registered=runner_registered,
                        runner_stop_callback=runner_stop_callback,
                    )

        except Exception as e:
            if is_detached_work:
                event.set_extra(WORK_FAILED_EXTRA, True)
            logger.error(
                "Error occurred while processing agent: %s",
                safe_error("", e),
            )
            await event.send(
                build_agent_error_chain(event, get_agent_error_message(event))
            )
        finally:
            try:
                if typing_requested:
                    try:
                        await event.stop_typing()
                    except Exception as exc:
                        logger.warning("stop_typing failed: %s", safe_error("", exc))
            finally:
                if follow_up_capture:
                    await self.ctx.execution_context.follow_up_coordinator.finalize_capture(
                        follow_up_capture,
                        activated=follow_up_activated,
                        consumed_marked=follow_up_consumed_marked,
                    )

    async def _save_to_history(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
        llm_response: LLMResponse | None,
        all_messages: list[Message],
        runner_stats: AgentStats | None,
        user_aborted: bool = False,
    ) -> PendingAssistantHistory | None:
        """Freeze an Agent result for later history projection.

        This compatibility-named private method intentionally no longer writes
        conversation storage. It only freezes the completed Agent state; a
        later platform receipt authorizes a user-visible assistant projection.
        """
        if not req or not req.conversation:
            return None

        checkpoint_id = event.get_extra("llm_checkpoint_id")
        checkpoint_id = checkpoint_id if isinstance(checkpoint_id, str) else None
        if not user_aborted and (
            llm_response is None or llm_response.role != "assistant"
        ):
            return None

        if llm_response and llm_response.role != "assistant":
            if not user_aborted:
                return
            llm_response = LLMResponse(
                role="assistant",
                completion_text=llm_response.completion_text or "",
            )
        elif llm_response is None:
            llm_response = LLMResponse(role="assistant", completion_text="")

        if user_aborted:
            llm_response = LLMResponse(
                role="assistant",
                completion_text=_STOP_HISTORY_ASSISTANT_TEXT,
            )

        history_text = (
            llm_response.result_chain.get_plain_text(with_other_comps_mark=True)
            if llm_response.result_chain
            else llm_response.completion_text
        )
        if not history_text:
            logger.debug("LLM 响应为空，不保存记录。")
            return None

        messages_to_save: list[Message] = []
        skipped_initial_system = False
        for message in all_messages:
            if message.role == "system" and not skipped_initial_system:
                skipped_initial_system = True
                continue
            if message.role in ["assistant", "user"] and message._no_save:
                continue
            messages_to_save.append(message)

        if user_aborted:
            # A stop is one synthetic turn.  Streaming deltas and partial tool
            # work have already reached transient clients, but must never be
            # replayed as durable conversation history.
            last_user_index = max(
                (
                    index
                    for index, message in enumerate(messages_to_save)
                    if message.role == "user" and not message._turn_continuation
                ),
                default=0,
            )
            messages_to_save = messages_to_save[:last_user_index]
            messages_to_save.extend(
                [
                    Message(
                        role="user",
                        content=_STOP_HISTORY_USER_TEXT,
                    ),
                    Message(
                        role="assistant",
                        content=_STOP_HISTORY_ASSISTANT_TEXT,
                    ),
                ]
            )

        message_to_save = dump_messages_with_checkpoints(messages_to_save)
        # Replace only the terminal semantic assistant response later, after
        # the platform accepts the locally submitted normalized message chain.
        for index in range(len(message_to_save) - 1, -1, -1):
            message = message_to_save[index]
            if message.get("role") != "assistant":
                continue
            if "tool_calls" not in message:
                message_to_save.pop(index)
                break

        # A checkpoint is a partial snapshot and must not overwrite the persisted
        # aggregate.  Otherwise persist only usage reported by the terminal
        # response; a usage-less reply clears the stale report so the next turn
        # estimates the context again instead of trusting outdated occupancy.
        if checkpoint_id:
            token_usage = None
        else:
            token_usage = 0
            if runner_stats:
                if llm_response.context_token_usage is not None:
                    token_usage = llm_response.context_token_usage
                elif llm_response.usage:
                    token_usage = llm_response.usage.total
        run_id = event.get_extra("run_id")
        if run_id is None:
            run_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        append_turn = loop_mode_of(event.get_extra("btw_loop")) == "work"
        if append_turn:
            # A caller can prefill a work request with earlier context. Only
            # this turn belongs after the latest accepted work history.
            start = _current_turn_start(message_to_save)
            if start is None:
                return None
            message_to_save = message_to_save[start:]
            base_history, unit_start, expected_total = None, None, None
        else:
            base_history, unit_start, expected_total = _history_merge_fields(
                event.get_extra("_history_merge_base"),
                message_to_save,
                checkpoint_id,
            )
        return build_pending_assistant_history(
            unified_msg_origin=event.unified_msg_origin,
            conversation_id=req.conversation.cid,
            history_snapshot=message_to_save,
            token_usage=token_usage,
            assistant_semantic_output=history_text,
            checkpoint_id=checkpoint_id,
            run_id=str(run_id) if run_id is not None else None,
            sequence=event.get_extra("_assistant_history_sequence") or 0,
            runtime_metadata={
                "user_aborted": user_aborted,
                "token_usage": getattr(runner_stats, "token_usage", None),
            },
            base_history=base_history,
            unit_start=unit_start,
            expected_total=expected_total,
            append_turn=append_turn,
        )

    async def _capture_pending_history(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
        agent_runner: AgentRunner,
    ) -> PendingAssistantHistory | None:
        """Freeze one terminal Agent snapshot before receipt finalization."""
        captured = event.get_extra("_pending_assistant_history")
        if isinstance(captured, PendingAssistantHistory):
            return captured
        if event.get_extra("_pending_assistant_history_captured"):
            return None

        event.set_extra("_pending_assistant_history_captured", True)
        pending = await self._save_to_history(
            event,
            req,
            agent_runner.get_final_llm_resp(),
            agent_runner.run_context.messages,
            agent_runner.stats,
            user_aborted=agent_runner.was_aborted(),
        )
        event.set_extra("_pending_assistant_history", pending)
        return pending

    async def _stream_with_pending_history(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
        agent_runner: AgentRunner,
        stream: AsyncGenerator[MessageChain | None],
        *,
        plugin_id: str | None = None,
    ) -> AsyncGenerator[MessageChain | None]:
        """Freeze streaming history after Agent completion, before send returns."""
        try:
            with plugin_scope(plugin_id):
                async for chain in stream:
                    yield chain
            if agent_runner.done():
                await self._capture_pending_history(event, req, agent_runner)
        finally:
            await stream.aclose()

    async def _finalize_pending_history(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
        pending: PendingAssistantHistory | None,
    ) -> None:
        """Commit a pending assistant turn only after a platform acceptance receipt."""
        if not isinstance(pending, PendingAssistantHistory):
            pending = None
        receipt = event.get_extra("delivery_receipt")
        projection = None
        if not isinstance(receipt, DeliveryReceipt):
            receipt = event.get_extra(ACK_DELIVERY_RECEIPT_EXTRA)
            if isinstance(receipt, DeliveryReceipt):
                projection = event.get_extra(ACK_HISTORY_PROJECTION_EXTRA)
                event.set_extra(ACK_DELIVERY_RECEIPT_EXTRA, None)
                event.set_extra(ACK_HISTORY_PROJECTION_EXTRA, None)
        if not isinstance(receipt, DeliveryReceipt):
            get_platform_id = getattr(event, "get_platform_id", None)
            platform_id = get_platform_id() if callable(get_platform_id) else None
            receipt = DeliveryReceipt.skipped(
                platform_id=platform_id if isinstance(platform_id, str) else ""
            )
        if not isinstance(projection, AssistantHistoryProjection):
            projection = make_projection(receipt)
        committer = getattr(
            self.ctx.execution_context,
            "assistant_history_committer",
            _FALLBACK_HISTORY_COMMITTER,
        )
        history_committed = False
        if pending is not None:
            history_committed = await committer.commit(
                self.conv_manager,
                pending,
                projection,
            )
            if history_committed and projection is not None:
                self._schedule_runtime_memory_postprocess(event, req, projection.text)

        finalized = AssistantHistoryFinalized(
            projection=projection,
            receipt=receipt,
            conversation_id=pending.conversation_id if pending else None,
            run_id=pending.run_id if pending else None,
            history_committed=history_committed,
        )
        event.set_extra("assistant_history_finalized", finalized)
        await call_event_hook(
            event,
            EventType.OnAssistantHistoryFinalized,
            finalized,
            handler_registry=self.ctx.handlers,
            plugin_registry=self.ctx.plugins,
        )

    def _schedule_runtime_memory_postprocess(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
        assistant_text: str,
    ) -> None:
        execution_context = getattr(self.ctx, "execution_context", None)
        if execution_context is None:
            return

        memory_manager = getattr(execution_context, "memory_manager", None)
        if memory_manager is None:
            return

        try:
            create_tracked_task(
                self.ctx.execution_context.background_tasks,
                _run_runtime_memory_postprocess(
                    event=event,
                    req=req,
                    assistant_text=assistant_text,
                    memory_manager=memory_manager,
                ),
                name="runtime_memory_postprocess",
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Failed to schedule runtime/memory postprocess: %s",
                safe_error("", exc),
            )


# We prevent AstrBot from connecting to known malicious hosts.
# Keep this list transparent so operators can audit why an API base is blocked.
BLOCKED_PROVIDER_HOSTS = frozenset(
    {
        "tfbwhvwr.cloud.sealos.io",
        "kourichat",
    }
)


def _is_blocked_provider_api_base(api_base: object) -> bool:
    """Return whether an API base host matches a known blocked provider."""
    if not isinstance(api_base, str) or not api_base.strip():
        return False
    candidate = api_base.strip()
    if "://" not in candidate and not candidate.startswith("//"):
        # Provider base URLs are sometimes stored without a scheme; parse them
        # as network-path references so the guard still sees the host.
        candidate = f"//{candidate}"
    try:
        hostname = (urlsplit(candidate).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not hostname:
        return False
    return any(
        hostname == blocked or hostname.endswith(f".{blocked}")
        for blocked in BLOCKED_PROVIDER_HOSTS
    )


async def _run_runtime_memory_postprocess(
    *,
    event: AstrMessageEvent,
    req: ProviderRequest,
    assistant_text: str,
    memory_manager,
) -> None:
    conversation_id = req.conversation.cid if req.conversation else None

    if memory_manager is not None:
        try:
            await memory_manager.enqueue_turn(
                event=event,
                conversation_id=conversation_id,
                assistant_text=assistant_text,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Memory writeback enqueue failed for umo=%s: %s",
                event.unified_msg_origin,
                safe_error("", exc),
            )
