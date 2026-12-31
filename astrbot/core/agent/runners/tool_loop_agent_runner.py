import asyncio
import base64
import copy
import inspect
import json
import time
import typing as T
import uuid
from contextlib import aclosing, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast, override

from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from astrbot import logger
from astrbot.core.agent.hooks import LLMCallInfo
from astrbot.core.agent.mcp_wire_types import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
    TextResourceContents,
)
from astrbot.core.agent.message import ImageURLPart, TextPart
from astrbot.core.agent.tool import (
    FunctionTool,
    ToolSet,
    get_parallel_blocked_reason,
    get_tool_id,
)
from astrbot.core.agent.tool_image_cache import ToolImageCache
from astrbot.core.exceptions import (
    EmptyModelOutputError,
    LLMContentFilteredError,
    ProviderResponseError,
)
from astrbot.core.i18n import translate
from astrbot.core.message.components import Json
from astrbot.core.message.message_event_result import (
    MessageChain,
)
from astrbot.core.prompt_error_reply import (
    extract_prompt_custom_error_message_from_event,
)
from astrbot.core.tools.tool_search import (
    DEFAULT_TOOL_SEARCH_MAX_RESULTS,
    DEFAULT_TOOL_SEARCH_THRESHOLD,
    DiscoveryState,
    ToolSearchCatalog,
    ToolSearchIndex,
    ToolSearchTool,
    assemble_discovery_tool_set,
    partition_tool_set,
)
from astrbot.core.utils.async_generator import iterate_in_task
from astrbot.core.utils.error_redaction import redact_sensitive_text, safe_error
from astrbot.core.utils.string_utils import interpolate_placeholders

from ..chat_model import ChatModel
from ..context.config import ContextConfig
from ..context.manager import ContextManager
from ..context.modalities import (
    log_context_sanitize_stats,
    sanitize_contexts_by_modalities,
)
from ..context.token_counter import EstimateTokenCounter
from ..hooks import BaseAgentRunHooks
from ..llm_types import LLMResponse, ProviderRequest, ToolCallsResult
from ..message import (
    AssistantMessageSegment,
    ContentPart,
    Message,
    ToolCallMessageSegment,
    bind_checkpoint_messages,
)
from ..response import AgentResponseData, AgentResponseType, AgentStats
from ..run_context import ContextWrapper, TContext
from ..tool_executor import BaseFunctionToolExecutor
from ..tool_history_compactor import compact_consumed_tool_history
from .base import AgentResponse, AgentState, BaseAgentRunner

_LLM_HOOK_USER_TEXT_MAX_CHARS = 200


def _latest_user_text_for_hook(messages: list[T.Any]) -> str:
    """Return the newest user text, redacted and bounded for hook logging."""
    for message in reversed(messages):
        if getattr(message, "role", None) != "user":
            continue
        content = getattr(message, "content", None)
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            fragments = [
                part_text
                for part in content
                if isinstance(part_text := getattr(part, "text", None), str)
            ]
            text = " ".join(fragment for fragment in fragments if fragment)
        text = text.strip()
        if not text:
            continue
        redacted = redact_sensitive_text(text)
        if len(redacted) > _LLM_HOOK_USER_TEXT_MAX_CHARS:
            return redacted[:_LLM_HOOK_USER_TEXT_MAX_CHARS] + "…"
        return redacted
    return ""


_RESERVED_TOOL_ARG_NAMES = frozenset(
    {
        "tool",
        "run_context",
        "context",
        "handler",
        "method_name",
        "task_id",
        "tool_call_timeout",
    }
)


@dataclass(slots=True)
class _HandleFunctionToolsResult:
    kind: T.Literal["message_chain", "tool_call_result_blocks", "image_parts"]
    message_chain: MessageChain | None = None
    tool_call_result_blocks: list[ToolCallMessageSegment] | None = None
    image_parts: list[ContentPart] | None = None

    @classmethod
    def from_message_chain(cls, chain: MessageChain) -> _HandleFunctionToolsResult:
        return cls(kind="message_chain", message_chain=chain)

    @classmethod
    def from_tool_call_result_blocks(
        cls, blocks: list[ToolCallMessageSegment]
    ) -> _HandleFunctionToolsResult:
        return cls(kind="tool_call_result_blocks", tool_call_result_blocks=blocks)

    @classmethod
    def from_image_parts(
        cls, image_parts: list[ContentPart]
    ) -> _HandleFunctionToolsResult:
        return cls(kind="image_parts", image_parts=image_parts)


@dataclass(slots=True)
class FollowUpTicket:
    seq: int
    text: str
    temp_text: str | None = None
    """Temporary reminder text appended beside the follow-up; it stays visible
    for the current run but is excluded from restored long-term history."""
    consumed: bool = False
    resolved: asyncio.Event = field(default_factory=asyncio.Event)


class AgentStopRequested(Exception):
    """Raised when a user asks an active Agent run to stop."""


class _ModelInterruptedBySteering(Exception):
    """Restart generation within the current step using queued steering input."""


@dataclass(slots=True)
class _ParallelToolOutcome:
    """Ordered, provider-neutral outcome of one concurrently executed call."""

    tool_name: str
    tool_call_id: str
    tool_call_streak: int
    content: str
    cached_images: list[T.Any] = field(default_factory=list)
    final_response: CallToolResult | None = None


@dataclass(slots=True)
class _LLMFallbackState:
    """Mutable fallback bookkeeping shared across candidate attempts."""

    total_candidates: int
    primary_failure: tuple[str, LLMResponse | Exception] | None = None
    # Set once any candidate is blocked by provider content policy, even when
    # a later candidate fails differently and becomes the primary failure.
    content_filtered: bool = False
    skipped_for_context: list[tuple[str, int, int]] = field(default_factory=list)
    context_tokens: int | None = None
    succeeded: bool = False
    stream_emitted: bool = False


ToolExecutorResultT = T.TypeVar("ToolExecutorResultT")


def _tool_image_preview_note(
    source_path: Path,
    preview_bytes: bytes,
    frame_count: int,
) -> str:
    """Describe how a prepared tool-result preview maps back to its original."""
    from io import BytesIO

    from PIL import Image

    try:
        with Image.open(source_path) as original:
            original_size = original.size
        with Image.open(BytesIO(preview_bytes)) as preview:
            preview_size = preview.size
    except Exception:  # noqa: BLE001 - preview note is best-effort metadata
        return ""
    notes: list[str] = []
    if preview_size != original_size:
        scale = max(original_size) / max(preview_size)
        notes.append(
            f"preview resized to {preview_size[0]}x{preview_size[1]} "
            f"from original {original_size[0]}x{original_size[1]} "
            f"(multiply coordinates by {scale:.2f} for original)"
        )
    if frame_count > 1:
        notes.append(f"preview {frame_count} sampled frames")
    return "".join(f", {note}" for note in notes)


class ToolLoopAgentRunner(BaseAgentRunner[TContext]):
    TOOL_RESULT_MAX_ESTIMATED_TOKENS = 27_500
    TOOL_RESULT_PREVIEW_MAX_ESTIMATED_TOKENS = 7000
    TOOL_RESULT_IMAGES_MAX_CONTEXT_BYTES = 2 * 1024 * 1024
    EMPTY_OUTPUT_RETRY_ATTEMPTS = 3
    EMPTY_OUTPUT_RETRY_WAIT_MIN_S = 1
    EMPTY_OUTPUT_RETRY_WAIT_MAX_S = 4
    MAX_CONSECUTIVE_TOOL_ARG_ERROR_ROUNDS = 2
    STOP_HISTORY_USER_TEXT = "Stop output."
    STOP_HISTORY_ASSISTANT_TEXT = "Output stopped."
    STOP_CLEANUP_GRACE_SECONDS = 0.25
    MAX_STEPS_REACHED_PROMPT = (
        "[SYSTEM NOTICE: Agent step budget exhausted] "
        "Remaining steps: 0. Stop using tools; summarize results and unfinished work. "
        "If unfinished, tell the user they can simply ask you to continue with a fresh "
        "step budget. Optionally, they can raise the tool-call round limit in "
        "AstrBot WebUI to allow longer runs."
    )
    SKILLS_LIKE_REQUERY_INSTRUCTION_TEMPLATE = (
        "You have decided to call tool(s): {{tool_names}}. Now call the tool(s) "
        "with required arguments using the tool schema, and follow the existing "
        "tool-use rules."
    )
    SKILLS_LIKE_REQUERY_REPAIR_INSTRUCTION = (
        "This is the second-stage tool execution step. "
        "You must do exactly one of the following: "
        "1. Call one of the selected tools using the provided tool schema. "
        "2. If calling a tool is no longer possible or appropriate, reply to the user "
        "with a brief explanation of why. "
        "Do not return an empty response. "
        "Do not ignore the selected tools without explanation."
    )
    REPEATED_TOOL_NOTICE_L1_THRESHOLD = 3
    REPEATED_TOOL_NOTICE_L2_THRESHOLD = 4
    REPEATED_TOOL_NOTICE_L3_THRESHOLD = 5
    MALFORMED_TOOL_NAME_PLACEHOLDER = "__malformed_tool_name__"
    REPEATED_TOOL_NOTICE_L1_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] By the way, you have executed the same tool "
        "`{{tool_name}}` with the same arguments {{streak}} times consecutively. "
        "Double-check whether another tool, different arguments, or a summary would "
        "move the task forward better."
    )
    REPEATED_TOOL_NOTICE_L2_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] Important: you have executed the same tool "
        "`{{tool_name}}` with the same arguments {{streak}} times consecutively. "
        "Unless this repetition is clearly necessary, stop repeating the same action "
        "and either switch tools, refine parameters, or summarize what is still "
        "missing."
    )
    REPEATED_TOOL_NOTICE_L3_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] Important: you have executed the same tool "
        "`{{tool_name}}` with the same arguments {{streak}} times consecutively. "
        "Repetition is now very high. Continue only if each call is clearly producing "
        "new information. Otherwise, change strategy, adjust arguments, or explain "
        "the limitation to the user."
    )
    TOOL_RESULT_OVERFLOW_NOTICE_TEMPLATE = (
        "Truncated tool output preview shown above. "
        "The tool output was too large to include directly and was written to "
        "`{{overflow_path}}`. Use {{read_tool_hint}} to inspect it. "
        "Use a narrower window when reading large files."
    )

    def __init__(self, tool_image_cache: ToolImageCache) -> None:
        """Create a runner with its runtime-owned tool image cache."""
        self.tool_image_cache = tool_image_cache
        # reset() replaces these sets for every run.  Initializing them here keeps
        # the runner safe for focused internal consumers that exercise tool
        # execution before a full agent reset.
        self._inflight_operations: set[asyncio.Future[T.Any]] = set()
        self._stop_cleanup_tasks: set[asyncio.Future[T.Any]] = set()
        self._stream_to_general = False
        self._tool_search_catalog: ToolSearchCatalog | None = None
        self._tool_search_discovery_state: DiscoveryState | None = None
        self._tool_search_tool: ToolSearchTool | None = None

    def _get_prompt_custom_error_message(self) -> str | None:
        """Read prompt-level custom error message from event extras when available."""
        event = getattr(self.run_context.context, "event", None)
        return extract_prompt_custom_error_message_from_event(event)

    async def _run_locale(self) -> str:
        """Return the effective reply language for the active run context."""
        run_context = getattr(self, "run_context", None)
        context = getattr(run_context, "context", None)
        execution = getattr(context, "context", None)
        get_locale = getattr(execution, "get_locale", None)
        if callable(get_locale):
            event = getattr(context, "event", None)
            try:
                locale = get_locale(getattr(event, "unified_msg_origin", None))
                if inspect.isawaitable(locale):
                    locale = await locale
                return str(locale)
            except Exception:  # noqa: BLE001
                return "zh-CN"
        return "zh-CN"

    def _reject_stage1_invalid_tool_calls(self, llm_resp: LLMResponse) -> bool:
        """Propagate one stage-1 argument error to every tool call in the batch."""
        if self.tool_schema_mode != "skills_like" or not (
            llm_resp.is_truncated or bool(llm_resp.tools_call_errors)
        ):
            return False
        if llm_resp.is_truncated:
            return True
        first_err = next(iter(llm_resp.tools_call_errors.values()))
        for call_id in llm_resp.tools_call_ids:
            llm_resp.tools_call_errors.setdefault(
                call_id,
                "Skipped because another tool call in the tool-selection stage "
                f"had invalid arguments ({first_err})",
            )
        return True

    async def _resolve_tool_calls_for_step(
        self, llm_resp: LLMResponse
    ) -> tuple[LLMResponse, bool]:
        """Resolve the model's tool calls before executing or rejecting them."""
        if self._reject_stage1_invalid_tool_calls(llm_resp):
            return llm_resp, True
        if self.tool_schema_mode == "skills_like":
            self._usage_prefix_length = None
        return await self._resolve_skills_like_tool_call(llm_resp)

    def _record_tool_arg_error_round(self, llm_resp: LLMResponse) -> str | None:
        """Track invalid tool-argument rounds and return the limit error text."""
        all_tool_args_invalid = llm_resp.is_truncated or (
            bool(llm_resp.tools_call_errors)
            and bool(llm_resp.tools_call_ids)
            and all(
                call_id in llm_resp.tools_call_errors
                for call_id in llm_resp.tools_call_ids
            )
        )
        if not all_tool_args_invalid:
            self._consecutive_tool_arg_error_rounds = 0
            return None
        self._consecutive_tool_arg_error_rounds += 1
        if (
            self._consecutive_tool_arg_error_rounds
            < self.MAX_CONSECUTIVE_TOOL_ARG_ERROR_ROUNDS
        ):
            return None
        if llm_resp.is_truncated:
            return (
                "Tool call failed repeatedly: model output reached the "
                "output token limit (max_tokens) and truncated tool "
                "arguments. Please shorten the request or increase "
                "max_tokens."
            )
        first_error = next(iter(llm_resp.tools_call_errors.values()))
        return (
            f"Tool call failed repeatedly due to invalid tool arguments: {first_error}"
        )

    async def _fail_step(self, error_resp: LLMResponse) -> AgentResponse:
        """Mark the run as failed and build its terminal error response."""
        self.final_llm_resp = error_resp
        self.stats.end_time = time.time()
        self._transition_state(AgentState.ERROR)
        self._resolve_unconsumed_follow_ups()
        return await self._error_response(error_resp)

    async def _error_response(self, llm_resp: LLMResponse) -> AgentResponse:
        """Build the terminal error response for a failed model call."""
        custom_error_message = self._get_prompt_custom_error_message()
        locale = await self._run_locale()
        error_text = custom_error_message or translate(
            "llm_response_error",
            locale,
            detail=llm_resp.completion_text or translate("unknown_error", locale),
        )
        return AgentResponse(
            type="err",
            data=AgentResponseData(
                chain=MessageChain().message(error_text),
            ),
        )

    async def _complete_with_assistant_response(self, llm_resp: LLMResponse) -> None:
        """Record a plain reply and continue if accepted steering is still pending.

        Args:
            llm_resp: Assistant response without tool calls.
        """
        self.final_llm_resp = llm_resp
        self.stats.end_time = time.time()

        parts = []
        if think_part := llm_resp.to_think_part():
            parts.append(think_part)
        history_text = (
            llm_resp.result_chain.get_plain_text(with_other_comps_mark=True)
            if llm_resp.result_chain
            else llm_resp.completion_text
        )
        if history_text:
            parts.append(TextPart(text=history_text))
        if len(parts) == 0:
            logger.warning("LLM returned empty assistant message with no tool calls.")
        self.run_context.messages.append(
            Message(
                role="assistant",
                content=parts,
                provider_state=llm_resp.provider_state,
            )
        )

        # step() counts before each request, and the forced final request runs
        # one step past the regular budget.
        step_budget_exhausted = (
            self._step_budget_max is not None
            and self._step_budget_used > self._step_budget_max
        )
        if self._pending_follow_ups and not step_budget_exhausted:
            # A plain reply is also a safe boundary for accepted user input.
            self._append_pending_follow_ups()
            self.final_llm_resp = None
            return

        self._transition_state(AgentState.DONE)
        await self._notify_agent_done(llm_resp)
        self._resolve_unconsumed_follow_ups()

    async def _notify_agent_done(self, llm_resp: LLMResponse) -> None:
        """Run the terminal hook once for either completion or user stop."""
        if self._agent_done_notified:
            return
        self._agent_done_notified = True
        try:
            await self.agent_hooks.on_agent_done(self.run_context, llm_resp)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("Error in on_agent_done hook: %s", exc, exc_info=True)

    @override
    async def reset(
        self,
        provider: ChatModel,
        request: ProviderRequest,
        run_context: ContextWrapper[TContext],
        tool_executor: BaseFunctionToolExecutor[TContext],
        agent_hooks: BaseAgentRunHooks[TContext],
        streaming: bool = False,
        # llm compressor
        llm_compress_instruction: str | None = None,
        llm_compress_keep_recent_ratio: float = 0.15,
        llm_compress_provider: ChatModel | None = None,
        tool_schema_mode: str | None = "full",
        tool_search_threshold: int = DEFAULT_TOOL_SEARCH_THRESHOLD,
        tool_search_max_results: int = DEFAULT_TOOL_SEARCH_MAX_RESULTS,
        tool_search_auto_load_builtin: bool = True,
        fallback_providers: list[ChatModel] | None = None,
        fallback_context_limits: dict[str, int] | None = None,
        request_max_retries: int | None = None,
        tool_result_overflow_dir: str | None = None,
        read_tool: FunctionTool | None = None,
        **kwargs: T.Any,
    ) -> None:
        self.req = request
        self.streaming = streaming
        self.llm_compress_instruction = llm_compress_instruction
        self.llm_compress_keep_recent_ratio = llm_compress_keep_recent_ratio
        self.llm_compress_provider = llm_compress_provider or provider
        self.request_max_retries = request_max_retries
        self.tool_result_overflow_dir = tool_result_overflow_dir
        self.read_tool = read_tool
        self._tool_result_token_counter = EstimateTokenCounter()
        self.request_context_manager_config = ContextConfig(
            # <=0 disables token-based guarding.
            max_context_tokens=provider.provider_config.get("max_context_tokens", 0),
            llm_compress_instruction=self.llm_compress_instruction,
            llm_compress_keep_recent_ratio=self.llm_compress_keep_recent_ratio,
            llm_compress_provider=self.llm_compress_provider,
            compress_old_turns=request.compress_old_turns,
            compress_keep_recent_turns=request.compress_keep_recent_turns,
            compress_batch_size=request.compress_batch_size,
        )
        self.request_context_manager = ContextManager(
            self.request_context_manager_config
        )

        self.provider = provider
        self._primary_provider = provider
        self.fallback_providers: list[ChatModel] = []
        self._fallback_context_limits: dict[str, int] = {
            str(provider_id): limit
            for provider_id, limit in (fallback_context_limits or {}).items()
            if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0
        }
        seen_provider_ids: set[str] = {str(provider.provider_config.get("id", ""))}
        for fallback_provider in fallback_providers or []:
            fallback_id = str(fallback_provider.provider_config.get("id", ""))
            if fallback_provider is provider:
                continue
            if fallback_id and fallback_id in seen_provider_ids:
                continue
            self.fallback_providers.append(fallback_provider)
            if fallback_id:
                seen_provider_ids.add(fallback_id)
        self.final_llm_resp = None
        self._state = AgentState.IDLE
        self.tool_executor = tool_executor
        self.agent_hooks = agent_hooks
        self.run_context = run_context
        self.run_context.tools = request.func_tool
        self._aborted = False
        self._abort_signal = asyncio.Event()
        self._steering_signal = asyncio.Event()
        self._pending_follow_ups: list[FollowUpTicket] = []
        self._follow_up_seq = 0
        self._last_tool_name: str | None = None
        self._last_tool_args: dict[str, T.Any] | None = None
        self._same_tool_streak = 0
        self._consecutive_tool_arg_error_rounds = 0
        self._step_budget_max: int | None = None
        self._step_budget_used = 0
        self._context_compaction_steps = 0
        self._step_budget_notified: set[int] = set()
        self._stream_to_general = False
        self._inflight_operations: set[asyncio.Future[T.Any]] = set()
        self._stop_cleanup_tasks: set[asyncio.Future[T.Any]] = set()
        self._agent_done_notified = False

        # Tool schema modes:
        # - "full": use full tool schema for LLM calls, default.
        # - "skills_like": expose light schemas to the LLM and re-query with
        #   param-only schemas when needed. The executable request tool set is
        #   kept intact so tool calls resolve real tool instances.
        self.tool_schema_mode = tool_schema_mode
        self._tool_schema_param_set = None
        self._light_tool_set = None
        self.tool_search_threshold = tool_search_threshold
        self.tool_search_max_results = tool_search_max_results
        self.tool_search_auto_load_builtin = tool_search_auto_load_builtin
        request.func_tool = self._configure_tool_search(request.func_tool)
        self.run_context.tools = request.func_tool
        self._reported_tool_tokens = self._current_tool_token_usage()

        # append existing messages in the run context
        contexts = request.contexts or []
        if request.tool_history_mode == "compact_consumed":
            contexts = compact_consumed_tool_history(
                contexts,
                request.tool_history_placeholder
                or "[Stale tool result omitted, call the tool again if needed]",
            )
        messages = bind_checkpoint_messages(contexts)
        if request.system_prompt:
            messages.insert(
                0,
                Message(role="system", content=request.system_prompt),
            )
        # The previous report covers history and the system prompt.
        self._usage_prefix_length: int | None = len(messages)
        if (
            request.prompt is not None
            or request.image_urls
            or request.audio_urls
            or request.extra_user_content_parts
        ):
            m = await self._assemble_request_context_for_provider(request)
            messages.append(Message.model_validate(m))
        self.run_context.messages = messages

        self.stats = AgentStats()
        self.stats.start_time = time.time()

    def _track_inflight_operation(self, task: asyncio.Future[T.Any]) -> None:
        self._inflight_operations.add(task)
        task.add_done_callback(self._inflight_operations.discard)

    def _detach_stop_cleanup(self, task: asyncio.Future[T.Any]) -> None:
        """Keep a cancellation-resistant operation owned until it finishes."""
        self._stop_cleanup_tasks.add(task)

        def _consume_result(completed: asyncio.Future[T.Any]) -> None:
            self._stop_cleanup_tasks.discard(completed)
            try:
                completed.result()
            except asyncio.CancelledError:
                # Cleanup futures are cancelled on purpose when the run stops.
                pass
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Agent stop cleanup task failed: %s", safe_error("", exc)
                )

        task.add_done_callback(_consume_result)

    async def _cancel_operation_with_grace(
        self,
        task: asyncio.Future[T.Any],
    ) -> None:
        if not task.done():
            task.cancel()
        try:
            await asyncio.wait_for(
                asyncio.shield(task),
                timeout=self.STOP_CLEANUP_GRACE_SECONDS,
            )
        except TimeoutError:
            self._detach_stop_cleanup(task)
        except asyncio.CancelledError, StopAsyncIteration:
            # The stop cleanup already timed out or finished; the caller handles it.
            pass
        except Exception:
            # The caller handles the original operation result.
            logger.debug(
                "Stop cleanup operation failed before grace expiry",
                exc_info=True,
            )

    async def _close_after_operation(
        self,
        operation: asyncio.Future[T.Any],
        close: T.Callable[[], T.Awaitable[None]],
    ) -> None:
        """Close a generator once a cancellation-resistant anext finishes."""
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError, StopAsyncIteration:
            # Closing is best-effort after the shielded operation is cancelled.
            pass
        except Exception:
            logger.debug(
                "Shielded operation failed before generator close",
                exc_info=True,
            )
        await close()

    def _detach_close_after_operation(
        self,
        operation_task: asyncio.Future[T.Any],
        close_after_stop: T.Callable[[], T.Awaitable[None]] | None,
    ) -> None:
        """Close a generator after a detached cancellation-resistant read ends."""
        if close_after_stop is None or operation_task.done():
            return
        cleanup_task = asyncio.create_task(
            self._close_after_operation(operation_task, close_after_stop)
        )
        self._detach_stop_cleanup(cleanup_task)

    @staticmethod
    def _discard_unstarted_awaitable(awaitable: T.Awaitable[T.Any]) -> None:
        """Close a coroutine that will not be awaited after a preflight raise."""
        if inspect.iscoroutine(awaitable):
            awaitable.close()

    async def _await_stop_interruptibly(
        self,
        awaitable: T.Awaitable[T.Any],
        *,
        close_after_stop: T.Callable[[], T.Awaitable[None]] | None = None,
        interrupt_for_steering: bool = False,
    ) -> T.Any:
        """Await one provider/compressor operation while honoring stop or steer.

        Args:
            awaitable: Operation to execute.
            close_after_stop: Optional cleanup scheduled if cancellation detaches.
            interrupt_for_steering: Allow pending input to preempt model generation.

        Raises:
            AgentStopRequested: If a stop request wins the race.
            _ModelInterruptedBySteering: If steering preempts the operation.
        """
        if self._is_stop_requested():
            self._discard_unstarted_awaitable(awaitable)
            raise AgentStopRequested("Agent stop requested before operation start.")
        if interrupt_for_steering and self._steering_signal.is_set():
            self._discard_unstarted_awaitable(awaitable)
            raise _ModelInterruptedBySteering

        operation_task = asyncio.ensure_future(awaitable)
        self._track_inflight_operation(operation_task)
        stop_task = asyncio.create_task(self._abort_signal.wait())
        steering_task = (
            asyncio.create_task(self._steering_signal.wait())
            if interrupt_for_steering
            else None
        )
        waiters: set[asyncio.Future[T.Any]] = {stop_task}
        if steering_task is not None:
            waiters.add(steering_task)
        try:
            await asyncio.wait(
                {operation_task, *waiters},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not self._is_stop_requested() and not (
                interrupt_for_steering and self._steering_signal.is_set()
            ):
                return operation_task.result()
            await self._cancel_operation_with_grace(operation_task)
            self._detach_close_after_operation(operation_task, close_after_stop)
            if self._is_stop_requested():
                raise AgentStopRequested("Agent stop requested during operation.")
            raise _ModelInterruptedBySteering
        except asyncio.CancelledError:
            await self._cancel_operation_with_grace(operation_task)
            raise
        finally:
            for waiter in waiters:
                waiter.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.gather(*waiters, return_exceptions=True)

    async def _close_async_generator(self, generator: T.Any) -> None:
        close = getattr(generator, "aclose", None)
        if not callable(close):
            return
        close_task = asyncio.create_task(
            cast(T.Coroutine[T.Any, T.Any, T.Any], close())
        )
        try:
            await asyncio.wait_for(
                asyncio.shield(close_task),
                timeout=self.STOP_CLEANUP_GRACE_SECONDS,
            )
        except TimeoutError:
            self._detach_stop_cleanup(close_task)
        except RuntimeError, StopAsyncIteration:
            # The close task was already cancelled or completed.
            pass

    def _read_tool_hint(self) -> str:
        if self.read_tool is not None:
            return f"`{self.read_tool.name}`"
        return "the available file-read tool"

    async def _assemble_request_context_for_provider(
        self,
        request: ProviderRequest,
    ) -> dict[str, T.Any]:
        modalities = self.provider.provider_config.get("modalities", None)
        if modalities is None or not isinstance(modalities, list):
            return await request.assemble_context()

        supports_image = "image" in modalities
        supports_audio = "audio" in modalities
        if supports_image and supports_audio:
            return await request.assemble_context()

        adjusted_request = replace(
            request,
            image_urls=request.image_urls if supports_image else [],
            audio_urls=request.audio_urls if supports_audio else [],
        )
        context = await adjusted_request.assemble_context()
        content = context.get("content")
        if isinstance(content, str):
            content_blocks: list[dict[str, T.Any]] = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            content_blocks = content
        else:
            content_blocks = []

        if not supports_image:
            for _ in request.image_urls:
                content_blocks.append({"type": "text", "text": "[Image]"})
        if not supports_audio:
            for _ in request.audio_urls:
                content_blocks.append({"type": "text", "text": "[Audio]"})

        return {"role": "user", "content": content_blocks}

    async def _write_tool_result_overflow_file(
        self,
        *,
        tool_call_id: str,
        content: str,
    ) -> str:
        if self.tool_result_overflow_dir is None:
            raise ValueError("tool_result_overflow_dir is not configured")

        overflow_dir = Path(self.tool_result_overflow_dir).resolve(strict=False)
        safe_tool_call_id = (
            "".join(
                ch if ch.isalnum() or ch in {"-", "_", "."} else "_"
                for ch in tool_call_id
            ).strip("._")
            or "tool_call"
        )
        file_name = f"{safe_tool_call_id}_{uuid.uuid4().hex[:8]}.txt"
        overflow_path = overflow_dir / file_name

        def _run() -> str:
            overflow_dir.mkdir(parents=True, exist_ok=True)
            overflow_path.write_text(content, encoding="utf-8")
            return str(overflow_path)

        return await asyncio.to_thread(_run)

    async def _materialize_large_tool_result(
        self,
        *,
        tool_call_id: str,
        content: str,
    ) -> str:
        if self.tool_result_overflow_dir is None or self.read_tool is None:
            return content

        estimated_tokens = self._tool_result_token_counter.count_tokens(
            [Message(role="tool", content=content, tool_call_id=tool_call_id)]
        )
        if estimated_tokens <= self.TOOL_RESULT_MAX_ESTIMATED_TOKENS:
            return content

        preview = self._truncate_tool_result_preview(content, tool_call_id=tool_call_id)
        try:
            overflow_path = await self._write_tool_result_overflow_file(
                tool_call_id=tool_call_id,
                content=content,
            )
        except Exception as exc:
            logger.warning(
                "Failed to spill oversized tool result for %s: %s",
                tool_call_id,
                exc,
                exc_info=True,
            )
            error_notice = (
                "Tool output exceeded the inline result limit "
                f"({estimated_tokens} estimated tokens > "
                f"{self.TOOL_RESULT_MAX_ESTIMATED_TOKENS}) and could not be written "
                f"to `{self.tool_result_overflow_dir}`: {exc}"
            )
            if not preview:
                return error_notice
            return f"{preview}\n\n{error_notice}"

        notice = interpolate_placeholders(
            self.TOOL_RESULT_OVERFLOW_NOTICE_TEMPLATE,
            {
                "overflow_path": overflow_path,
                "read_tool_hint": self._read_tool_hint(),
            },
        )
        if not preview:
            return notice
        return f"{preview}\n\n{notice}"

    def _truncate_tool_result_preview(
        self,
        content: str,
        *,
        tool_call_id: str,
    ) -> str:
        preview = content
        while preview:
            estimated_tokens = self._tool_result_token_counter.count_tokens(
                [Message(role="tool", content=preview, tool_call_id=tool_call_id)]
            )
            if estimated_tokens <= self.TOOL_RESULT_PREVIEW_MAX_ESTIMATED_TOKENS:
                return preview
            next_len = len(preview) // 2
            if next_len <= 0:
                break
            preview = preview[:next_len]
        return preview

    def _llm_hook_call_info(self) -> LLMCallInfo:
        """Build privacy-trimmed metadata for the active provider request."""
        provider_id = str(self.provider.provider_config.get("id", "<unknown>"))
        get_model = getattr(self.provider, "get_model", None)
        model = self.req.model or (get_model() if callable(get_model) else "")
        conversation = getattr(self.req, "conversation", None)
        session_id = self.req.session_id or getattr(conversation, "cid", "") or ""
        return LLMCallInfo(
            session_id=str(session_id),
            provider_id=provider_id,
            model=str(model or ""),
            latest_user_text=_latest_user_text_for_hook(
                list(getattr(self.run_context, "messages", []) or [])
            ),
        )

    async def _notify_llm_start(self, call: LLMCallInfo) -> None:
        try:
            await self.agent_hooks.on_llm_start(self.run_context, call)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - hook failures must not abort a run
            logger.error(
                "Error in on_llm_start hook: %s", safe_error("", exc), exc_info=True
            )

    async def _notify_llm_end(self, call: LLMCallInfo, response: LLMResponse) -> None:
        try:
            await self.agent_hooks.on_llm_end(self.run_context, response, call)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - hook failures must not abort a run
            logger.error(
                "Error in on_llm_end hook: %s", safe_error("", exc), exc_info=True
            )

    async def _iter_llm_responses(
        self, *, include_model: bool = True
    ) -> T.AsyncGenerator[LLMResponse]:
        """Yields chunks *and* a final LLMResponse."""
        if self._is_stop_requested():
            raise AgentStopRequested("Agent stop requested before model request.")
        if self._steering_signal.is_set():
            raise _ModelInterruptedBySteering
        payload = {
            "contexts": self._sanitize_contexts_for_provider(self.run_context.messages),
            "func_tool": self._func_tool_for_provider(),
            "session_id": self.req.session_id,
            "conversation_id": (
                self.req.conversation.cid if self.req.conversation else None
            ),
            "extra_user_content_parts": self.req.extra_user_content_parts,  # list[ContentPart]
            "abort_signal": self._abort_signal,
            "request_max_retries": self.request_max_retries,
        }
        if include_model:
            # For primary provider we keep explicit model selection if provided.
            payload["model"] = self.req.model
        # Request the provider in streaming mode even when the caller asked for
        # a single non-streaming response. Long-thinking models can stay silent
        # for well over a minute before the first byte; a non-streaming request
        # sends nothing until the whole reply is ready, so gateways and proxies
        # (e.g. Cloudflare's 60s first-response limit) cut it off. Streaming
        # upstream keeps bytes flowing while the output layer stays the same:
        # chunks are only yielded when the caller wants incremental output,
        # otherwise the stream is drained and only the final response is yielded.
        # Providers that do not implement text_chat_stream keep using the
        # non-streaming API.
        supports_streaming_fn = getattr(
            self.provider, "supports_streaming_request", None
        )
        if callable(supports_streaming_fn):
            supports_streaming = supports_streaming_fn() is True
        else:
            supports_streaming = callable(
                getattr(self.provider, "text_chat_stream", None)
            )
        call_info = self._llm_hook_call_info()
        await self._notify_llm_start(call_info)
        if supports_streaming:
            received_any = False
            try:
                raw_stream = self.provider.text_chat_stream(**payload)
            except NotImplementedError:
                supports_streaming = False
            else:
                stream = raw_stream
                try:
                    while True:
                        if self._is_stop_requested():
                            raise AgentStopRequested(
                                "Agent stop requested before reading model stream."
                            )
                        if self._steering_signal.is_set():
                            raise _ModelInterruptedBySteering
                        try:
                            response = await self._await_stop_interruptibly(
                                anext(stream),
                                close_after_stop=lambda: self._close_async_generator(
                                    stream
                                ),
                                interrupt_for_steering=True,
                            )
                        except StopAsyncIteration:
                            break
                        except NotImplementedError:
                            if received_any:
                                raise
                            # Provider delegates text_chat_stream to the base stub.
                            supports_streaming = False
                            break
                        received_any = True
                        if not response.is_chunk:
                            await self._notify_llm_end(call_info, response)
                        if self.streaming or not response.is_chunk:
                            yield response
                finally:
                    await self._close_async_generator(stream)
        if not supports_streaming:
            response = await self._await_stop_interruptibly(
                self.provider.text_chat(**payload),
                interrupt_for_steering=True,
            )
            await self._notify_llm_end(call_info, response)
            yield response

    async def _iter_llm_responses_with_fallback(
        self,
        *,
        trusted_token_usage: int = 0,
    ) -> T.AsyncGenerator[LLMResponse]:
        """Wrap _iter_llm_responses with provider fallback handling."""
        if not self.run_context.messages:
            logger.warning(
                "Skipping LLM request because no messages remain after agent/request "
                "hooks and context processing."
            )
            yield LLMResponse(
                role="err",
                completion_text="No messages remain for the LLM request.",
            )
            return

        initial_provider = self.provider
        candidates = list(
            {id(p): p for p in (initial_provider, *self.fallback_providers)}.values()
        )
        state = _LLMFallbackState(total_candidates=len(candidates))

        try:
            for idx, candidate in enumerate(candidates):
                if self._is_stop_requested():
                    return
                is_primary = candidate is self._primary_provider
                candidate_id = str(candidate.provider_config.get("id", "<unknown>"))
                candidate_label = self._llm_candidate_label(
                    candidate,
                    candidate_id,
                    is_primary=is_primary,
                )
                if not is_primary and self._skip_fallback_for_context(
                    candidate=candidate,
                    candidate_id=candidate_id,
                    candidate_label=candidate_label,
                    state=state,
                    trusted_token_usage=trusted_token_usage,
                ):
                    continue
                if idx > 0:
                    logger.warning(
                        "Switched from %s to fallback chat provider: %s",
                        self.provider.provider_config.get("id", "<unknown>"),
                        candidate_id,
                    )
                self.provider = candidate
                state.stream_emitted = False
                has_visible_stream_output = False
                try:
                    retrying = AsyncRetrying(
                        sleep=self._wait_before_llm_retry,
                        retry=retry_if_exception(
                            lambda exc: (
                                isinstance(exc, EmptyModelOutputError)
                                and not state.stream_emitted
                            )
                        ),
                        stop=stop_after_attempt(self.EMPTY_OUTPUT_RETRY_ATTEMPTS),
                        wait=wait_exponential(
                            multiplier=1,
                            min=self.EMPTY_OUTPUT_RETRY_WAIT_MIN_S,
                            max=self.EMPTY_OUTPUT_RETRY_WAIT_MAX_S,
                        ),
                        reraise=True,
                    )

                    async for attempt in retrying:
                        if self._is_stop_requested():
                            return
                        has_visible_stream_output = False
                        with attempt:
                            try:
                                async with aclosing(
                                    self._iter_llm_responses(include_model=is_primary)
                                ) as responses:
                                    async for resp in responses:
                                        if resp.is_chunk:
                                            if (
                                                resp.completion_text
                                                or resp.reasoning_content
                                                or (
                                                    resp.result_chain
                                                    and resp.result_chain.chain
                                                )
                                            ):
                                                has_visible_stream_output = True
                                                state.stream_emitted = True
                                            yield resp
                                            continue

                                        if (
                                            resp.role == "err"
                                            and not has_visible_stream_output
                                        ):
                                            self._record_primary_failure(
                                                state,
                                                candidate_label,
                                                resp,
                                            )
                                            logger.warning(
                                                "Chat Model %s returned an error response.",
                                                candidate_label,
                                            )
                                            break

                                        self._sanitize_malformed_tool_calls(resp)
                                        state.succeeded = resp.role != "err"
                                        yield resp
                                        return

                                if has_visible_stream_output:
                                    state.succeeded = not self._is_stop_requested()
                                    yield LLMResponse(
                                        role="err",
                                        completion_text=(
                                            "The model stream ended without a final response."
                                        ),
                                    )
                                    return
                            except EmptyModelOutputError:
                                if has_visible_stream_output:
                                    logger.warning(
                                        "Chat Model %s returned empty output after streaming started; skipping empty-output retry.",
                                        candidate_label,
                                    )
                                else:
                                    logger.warning(
                                        "Chat Model %s returned empty output on attempt %s/%s.",
                                        candidate_label,
                                        attempt.retry_state.attempt_number,
                                        self.EMPTY_OUTPUT_RETRY_ATTEMPTS,
                                    )
                                raise
                        if self._is_stop_requested():
                            return
                except AgentStopRequested:
                    raise
                except asyncio.CancelledError:
                    raise
                except _ModelInterruptedBySteering:
                    raise
                except LLMContentFilteredError as exc:
                    self._record_primary_failure(state, candidate_label, exc)
                    logger.warning(
                        "Chat Model %s blocked content under provider policy: %s",
                        candidate_label,
                        safe_error("", exc),
                    )
                    if state.stream_emitted or has_visible_stream_output:
                        yield LLMResponse(
                            role="err",
                            completion_text=(
                                "The model stream was interrupted after partial output."
                            ),
                        )
                        return
                    continue
                except ProviderResponseError as exc:
                    self._record_primary_failure(state, candidate_label, exc)
                    logger.warning(
                        "Chat Model %s returned a terminal provider response: %s",
                        candidate_label,
                        safe_error("", exc),
                    )
                    break
                except Exception as exc:  # noqa: BLE001
                    self._record_primary_failure(state, candidate_label, exc)
                    if state.stream_emitted or has_visible_stream_output:
                        logger.warning(
                            "Chat Model %s stream failed after visible output: %s",
                            candidate_label,
                            exc,
                            exc_info=True,
                        )
                        yield LLMResponse(
                            role="err",
                            completion_text=(
                                "The model stream was interrupted after partial output."
                            ),
                        )
                        return
                    logger.warning(
                        "Chat Model %s request error: %s",
                        candidate_label,
                        exc,
                        exc_info=True,
                    )
                    continue

            yield self._llm_fallback_failure_response(state)
        finally:
            if not state.succeeded:
                self.provider = initial_provider

    def _llm_candidate_label(
        self,
        candidate: ChatModel,
        candidate_id: str,
        *,
        is_primary: bool,
    ) -> str:
        """Build the provider label used in fallback logs for one candidate."""
        effective_model = (
            (self.req.model or candidate.get_model())
            if is_primary
            else candidate.get_model()
        )
        return (
            f"{candidate_id} ({effective_model})" if effective_model else candidate_id
        )

    def _skip_fallback_for_context(
        self,
        *,
        candidate: ChatModel,
        candidate_id: str,
        candidate_label: str,
        state: _LLMFallbackState,
        trusted_token_usage: int,
    ) -> bool:
        """Return whether a fallback must be skipped for exceeding its context window."""
        raw_limit = candidate.provider_config.get("max_context_tokens", 0)
        candidate_limit = (
            raw_limit
            if isinstance(raw_limit, int)
            and not isinstance(raw_limit, bool)
            and raw_limit > 0
            else self._fallback_context_limits.get(candidate_id, 0)
        )
        if candidate_limit <= 0:
            return False
        if state.context_tokens is None:
            fresh_tokens = self.request_context_manager.token_counter.count_tokens(
                self.run_context.messages
            )
            state.context_tokens = max(fresh_tokens, trusted_token_usage)
        if state.context_tokens <= candidate_limit:
            return False
        state.skipped_for_context.append(
            (candidate_label, state.context_tokens, candidate_limit)
        )
        logger.warning(
            "Skipping fallback chat provider %s: context (~%d tokens) exceeds its window (%d).",
            candidate_label,
            state.context_tokens,
            candidate_limit,
        )
        return True

    async def _wait_before_llm_retry(self, delay: float) -> None:
        """Sleep between empty-output retries while honoring stop and steering."""
        await self._await_stop_interruptibly(
            asyncio.sleep(delay),
            interrupt_for_steering=True,
        )

    @staticmethod
    def _record_primary_failure(
        state: _LLMFallbackState,
        candidate_label: str,
        failure: LLMResponse | Exception,
    ) -> None:
        """Keep the first failure that explains why the fallback chain ended."""
        if isinstance(failure, LLMContentFilteredError):
            state.content_filtered = True
        if state.primary_failure is None:
            state.primary_failure = (candidate_label, failure)

    @staticmethod
    def _llm_fallback_failure_response(state: _LLMFallbackState) -> LLMResponse:
        """Build the terminal error response once every candidate has failed."""
        skip_note = (
            f" ({len(state.skipped_for_context)} fallback(s) skipped due to context limit)"
            if state.skipped_for_context
            else ""
        )
        if state.content_filtered:
            return LLMResponse(
                role="err",
                completion_text=(
                    "The request was blocked by the model provider's content policy."
                ),
            )
        if state.primary_failure is not None:
            failed_label, failure = state.primary_failure
            if isinstance(failure, LLMResponse):
                if not skip_note and state.total_candidates == 1:
                    return failure
                return LLMResponse(
                    role="err",
                    completion_text=(
                        f"[{failed_label}] {failure.completion_text}{skip_note}"
                    ),
                )
            return LLMResponse(
                role="err",
                completion_text=(
                    "All chat models failed: "
                    f"[{failed_label}] {type(failure).__name__}{skip_note}"
                ),
            )
        if state.skipped_for_context:
            first_label, tokens, limit = state.skipped_for_context[0]
            return LLMResponse(
                role="err",
                completion_text=(
                    f"All chat models failed: [{first_label}] context "
                    f"(~{tokens} tokens) exceeds its window ({limit})"
                ),
            )
        return LLMResponse(
            role="err",
            completion_text="All available chat models are unavailable.",
        )

    def _sanitize_contexts_for_provider(
        self,
        contexts: list[Message] | list[dict[str, T.Any]],
    ) -> list[Message] | list[dict[str, T.Any]]:
        modalities = self.provider.provider_config.get("modalities", None)
        if (
            not modalities
        ):  # Unconfigured (None or empty list) defaults to support all modalities
            return contexts
        sanitized_contexts, stats = sanitize_contexts_by_modalities(
            contexts,
            self.provider.provider_config.get("modalities", None),
        )
        log_context_sanitize_stats(stats)
        return sanitized_contexts

    def _func_tool_for_provider(self) -> ToolSet | None:
        tool_set = self.req.func_tool
        if not tool_set:
            return None
        modalities = self.provider.provider_config.get("modalities", None)
        if isinstance(modalities, list) and modalities and "tool_use" not in modalities:
            logger.debug(
                "Provider %s does not support tool_use, clearing tools for request.",
                self.provider,
            )
            return None
        if self.tool_schema_mode == "skills_like":
            if self._light_tool_set is None:
                self._light_tool_set = tool_set.get_light_tool_set()
            return self._light_tool_set or None
        if self._tool_search_catalog is not None:
            return assemble_discovery_tool_set(
                self._tool_search_catalog,
                self._tool_search_discovery_state,
                self._tool_search_tool,
            )
        return tool_set

    def _configure_tool_search(self, tool_set: ToolSet | None) -> ToolSet | None:
        """Partition a large tool set behind the deferred discovery tool.

        Args:
            tool_set: The request's tool set, which callers may reuse.

        Returns:
            A run-local tool set that also resolves ``tool_search``, or the
            original tool set when discovery is not configured.
        """
        self._tool_search_catalog = None
        self._tool_search_discovery_state = None
        self._tool_search_tool = None
        if tool_set is None or self.tool_schema_mode != "full":
            return tool_set
        catalog = partition_tool_set(
            tool_set,
            threshold=self.tool_search_threshold,
            auto_load_builtin=self.tool_search_auto_load_builtin,
        )
        if catalog is None:
            return tool_set
        discovery_state = DiscoveryState()
        search_tool = ToolSearchTool(
            ToolSearchIndex(catalog.deferred_tools),
            discovery_state,
            max_results=self.tool_search_max_results,
        )
        # The discovery tool joins a copy of the request set so existing
        # resolution and authorization handle it like any other tool without
        # leaking this run's search tool into a reused caller ToolSet.
        request_tool_set = ToolSet(
            tools=list(tool_set.tools),
            preserve_order=tool_set.preserve_order,
        )
        request_tool_set.add_tool(search_tool)
        self._tool_search_catalog = catalog
        self._tool_search_discovery_state = discovery_state
        self._tool_search_tool = search_tool
        return request_tool_set

    def _simple_print_message_role(self, tag: str, messages: list):
        roles = [m.role for m in messages]
        n = len(roles)
        if n > 10:
            summary = ",".join(roles[:4]) + ",...," + ",".join(roles[-4:])
        else:
            summary = ",".join(roles)
        logger.debug(f"{tag} messages -> [{n}] {summary}")

    def follow_up(
        self,
        *,
        message_text: str,
        temp_text: str | None = None,
    ) -> FollowUpTicket | None:
        """Queue user input and interrupt any in-progress model generation.

        Args:
            message_text: Additional user input to append without modification.
            temp_text: Optional temporary reminder stored beside the input.

        Returns:
            A consumption ticket, or None if the input cannot be accepted.
        """
        if self.done() or self._is_stop_requested():
            return None
        text = message_text or ""
        if not text.strip():
            return None
        ticket = FollowUpTicket(
            seq=self._follow_up_seq,
            text=text,
            temp_text=temp_text,
        )
        self._follow_up_seq += 1
        self._pending_follow_ups.append(ticket)
        self._steering_signal.set()
        return ticket

    def _append_pending_follow_ups(self) -> None:
        """Persist queued steering inputs as one user message in the current turn."""
        if not self._pending_follow_ups:
            return
        follow_ups = list(self._pending_follow_ups)
        content: list[ContentPart] = []
        for index, ticket in enumerate(follow_ups):
            content.append(TextPart(text=("\n" if index else "") + ticket.text))
            if ticket.temp_text:
                content.append(TextPart(text=ticket.temp_text).mark_as_temp())
        content.append(
            TextPart(
                text=(
                    "\n<system_reminder>\n"
                    "This is a steer for the current turn. If it changes your plan, "
                    "first explain the adjustment in 1–2 sentences of user-visible text, "
                    "then continue.\n"
                    "</system_reminder>"
                )
            ).mark_as_temp()
        )
        message = Message(role="user", content=content)
        message._turn_continuation = True
        self.run_context.messages.append(message)
        # Keep inputs accepted while the context was being updated.
        del self._pending_follow_ups[: len(follow_ups)]
        if not self._pending_follow_ups:
            self._steering_signal.clear()
        for ticket in follow_ups:
            ticket.consumed = True
            ticket.resolved.set()

    def _resolve_unconsumed_follow_ups(self) -> None:
        if not self._pending_follow_ups:
            return
        follow_ups = self._pending_follow_ups
        self._pending_follow_ups = []
        self._steering_signal.clear()
        for ticket in follow_ups:
            ticket.resolved.set()

    def _track_tool_call_streak(
        self,
        tool_name: str,
        tool_args: dict[str, T.Any] | None,
    ) -> int:
        """Track consecutive tool calls with the same name and arguments."""
        normalized_args = {} if tool_args is None else tool_args
        if (
            tool_name == self._last_tool_name
            and normalized_args == self._last_tool_args
        ):
            self._same_tool_streak += 1
        else:
            self._last_tool_name = tool_name
            self._last_tool_args = copy.deepcopy(normalized_args)
            self._same_tool_streak = 1
        return self._same_tool_streak

    def _build_repeated_tool_call_guidance(self, tool_name: str, streak: int) -> str:
        if streak < self.REPEATED_TOOL_NOTICE_L1_THRESHOLD:
            return ""

        if streak >= self.REPEATED_TOOL_NOTICE_L3_THRESHOLD:
            return interpolate_placeholders(
                self.REPEATED_TOOL_NOTICE_L3_TEMPLATE,
                {"tool_name": tool_name, "streak": streak},
            )

        if streak >= self.REPEATED_TOOL_NOTICE_L2_THRESHOLD:
            return interpolate_placeholders(
                self.REPEATED_TOOL_NOTICE_L2_TEMPLATE,
                {"tool_name": tool_name, "streak": streak},
            )

        return interpolate_placeholders(
            self.REPEATED_TOOL_NOTICE_L1_TEMPLATE,
            {"tool_name": tool_name, "streak": streak},
        )

    def _sanitize_malformed_tool_calls(
        self,
        llm_resp: LLMResponse,
    ) -> None:
        """Normalize malformed tool call names.

        Args:
            llm_resp: The LLM response whose tool call lists should be sanitized.
        """
        llm_resp.tools_call_name = [
            self.MALFORMED_TOOL_NAME_PLACEHOLDER
            if tool_name is None or tool_name.strip() == ""
            else tool_name
            for tool_name in llm_resp.tools_call_name
        ]

    def _current_tool_token_usage(self) -> int:
        """Estimate the fixed tokens of the tool schemas for the next request."""
        tool_set = self._func_tool_for_provider()
        return tool_set.estimate_token_count() if tool_set is not None else 0

    def _trusted_token_usage(self) -> int:
        """Return the last reported usage plus tokens added since that report."""
        conversation = self.req.conversation if self.req else None
        reported = (conversation.token_usage or 0) if conversation else 0
        prefix = self._usage_prefix_length
        if reported <= 0 or prefix is None or prefix > len(self.run_context.messages):
            return 0
        token_usage = reported
        if prefix < len(self.run_context.messages):
            token_usage += self.request_context_manager.token_counter.count_tokens(
                self.run_context.messages[prefix:]
            )
        # Deferred tool discovery changes the request's tool schemas after the
        # last report, so the schema delta belongs to the same trusted estimate.
        token_usage += max(
            0,
            self._current_tool_token_usage() - self._reported_tool_tokens,
        )
        return token_usage

    async def _prepare_step_request(self) -> None:
        """Run begin hooks and compact the request context for one step."""
        if self._is_stop_requested():
            raise AgentStopRequested("Agent stop requested before context preparation.")
        if self._state == AgentState.IDLE:
            try:
                await self.agent_hooks.on_agent_begin(self.run_context)
            except Exception as exc:  # noqa: BLE001
                logger.error("Error in on_agent_begin hook: %s", exc, exc_info=True)

        self._transition_state(AgentState.RUNNING)
        token_usage = self._trusted_token_usage()
        self._simple_print_message_role("[BefCompact]", self.run_context.messages)
        previous_snapshot = list(self.run_context.messages)
        tool_set = self._func_tool_for_provider()
        processed_messages = await self._await_stop_interruptibly(
            self.request_context_manager.process(
                self.run_context.messages,
                trusted_token_usage=token_usage,
                tool_token_usage=(
                    tool_set.estimate_token_count() if tool_set is not None else 0
                ),
                hard_limit_only=self._context_compaction_steps > 0,
            )
        )
        self._context_compaction_steps += 1
        self.run_context.messages = processed_messages
        if processed_messages != previous_snapshot:
            self._usage_prefix_length = None
        self._simple_print_message_role("[AftCompact]", self.run_context.messages)

    def _record_time_to_first_token(self) -> None:
        """Record the first streamed chunk's arrival time once per run."""
        if self.stats.time_to_first_token == 0:
            self.stats.time_to_first_token = time.time() - self.stats.start_time

    def _streaming_response_events(self, response: LLMResponse) -> list[AgentResponse]:
        """Translate a provider stream chunk into agent output events."""
        events: list[AgentResponse] = []
        if response.reasoning_content:
            events.append(
                AgentResponse(
                    type="streaming_delta",
                    data=AgentResponseData(
                        chain=MessageChain(type="reasoning").message(
                            response.reasoning_content,
                        ),
                    ),
                )
            )
        if response.result_chain:
            events.append(
                AgentResponse(
                    type="streaming_delta",
                    data=AgentResponseData(chain=response.result_chain),
                )
            )
        elif response.completion_text:
            events.append(
                AgentResponse(
                    type="streaming_delta",
                    data=AgentResponseData(
                        chain=MessageChain().message(response.completion_text),
                    ),
                )
            )
        return events

    def _streaming_segment_break(self) -> AgentResponse:
        """Emit a segment boundary so consumers separate abandoned output."""
        return AgentResponse(
            type="streaming_delta",
            data=AgentResponseData(chain=MessageChain(chain=[], type="break")),
        )

    def _record_final_response_usage(self, response: LLMResponse) -> None:
        """Update cumulative and current request usage from a final response."""
        self.stats.current_context_tokens = 0
        self._usage_prefix_length = None
        if response.usage:
            # Usage includes the assistant response about to be appended.
            self._usage_prefix_length = len(self.run_context.messages) + 1
            self._reported_tool_tokens = self._current_tool_token_usage()
            self.stats.token_usage += response.usage
            self.stats.current_context_tokens = response.usage.input
            if self.req.conversation:
                self.req.conversation.token_usage = (
                    response.context_token_usage
                    if response.context_token_usage is not None
                    else response.usage.total
                )

    def _final_response_events(
        self, response: LLMResponse, *, include_content: bool = True
    ) -> list[AgentResponse]:
        """Build source, reasoning, and final-content events for one response."""
        events: list[AgentResponse] = []
        if response.citations or response.sources:
            events.append(
                AgentResponse(
                    type="llm_sources",
                    data=AgentResponseData(
                        chain=MessageChain(
                            type="llm_sources",
                            chain=[
                                Json(
                                    data={
                                        "citations": [
                                            citation.__dict__
                                            for citation in response.citations
                                        ],
                                        "sources": [
                                            source.__dict__
                                            for source in response.sources
                                        ],
                                    }
                                )
                            ],
                        )
                    ),
                )
            )
        if response.reasoning_content:
            events.append(
                AgentResponse(
                    type="llm_result",
                    data=AgentResponseData(
                        chain=MessageChain(type="reasoning").message(
                            response.reasoning_content,
                        ),
                    ),
                )
            )
        if not include_content:
            return events
        chain = response.result_chain
        if not chain and response.completion_text:
            chain = MessageChain().message(response.completion_text)
        if chain:
            data = AgentResponseData(chain=chain)
            if response.tools_call_name:
                data["has_tool_calls"] = True
            events.append(AgentResponse(type="llm_result", data=data))
        return events

    def _apply_step_budget_notices(
        self, tool_call_result_blocks: list[ToolCallMessageSegment]
    ) -> None:
        if not tool_call_result_blocks or self._step_budget_max is None:
            return
        notices: list[str] = []
        max_steps = self._step_budget_max
        used_steps = self._step_budget_used
        remaining = max(0, max_steps - used_steps)
        if max_steps >= 16:
            for percent, guidance in (
                (80, "Focus on the core goal; avoid new exploration."),
                (
                    90,
                    "Wrap up; prioritize essential fixes and verification.",
                ),
                (
                    95,
                    "Finish verification and reply; report unfinished or unverified work.",
                ),
            ):
                if (
                    used_steps * 100 >= max_steps * percent
                    and percent not in self._step_budget_notified
                ):
                    self._step_budget_notified.add(percent)
                    notices.append(
                        f"[SYSTEM NOTICE: Agent step budget {percent}%] "
                        f"Steps used: {used_steps}/{max_steps}. Remaining steps: {remaining}. "
                        f"{guidance}"
                    )
        if used_steps >= max_steps and 100 not in self._step_budget_notified:
            self._step_budget_notified.add(100)
            notices.append(self.MAX_STEPS_REACHED_PROMPT)
        if not notices:
            return
        notice = "\n\n" + "\n".join(notices)
        last_result = tool_call_result_blocks[-1]
        if isinstance(last_result.content, str):
            last_result.content += notice
        elif isinstance(last_result.content, list):
            last_result.content = [*last_result.content, TextPart(text=notice)]
        else:
            last_result.content = [TextPart(text=notice)]

    def _append_tool_results_to_context(
        self,
        response: LLMResponse,
        result_blocks: list[ToolCallMessageSegment],
        image_parts: list[ContentPart],
    ) -> None:
        """Record tool calls and their results for the next provider round."""
        parts = []
        if think_part := response.to_think_part():
            parts.append(think_part)
        if response.completion_text:
            parts.append(TextPart(text=response.completion_text))
        tool_calls_result = ToolCallsResult(
            tool_calls_info=AssistantMessageSegment(
                tool_calls=response.to_function_tool_calls_model(),
                content=parts or None,
                provider_state=response.provider_state,
            ),
            tool_calls_result=result_blocks,
        )
        self.run_context.messages.extend(tool_calls_result.to_message_models())
        self._append_tool_result_images(image_parts)
        self.req.append_tool_calls_result(tool_calls_result)

        if result_blocks:
            self._append_pending_follow_ups()

    def _tool_result_image_settings(self) -> tuple[bool, int, int]:
        from astrbot.core.agent.request_preparation import (
            image_compress_args_from_settings,
        )

        agent_ctx = getattr(self.run_context, "context", None)
        execution_ctx = getattr(agent_ctx, "context", None)
        get_config = getattr(execution_ctx, "get_config", None)
        provider_settings: dict[str, object] | None = None
        if callable(get_config):
            event = getattr(agent_ctx, "event", None)
            umo = getattr(event, "unified_msg_origin", None)
            try:
                config = get_config(umo=umo)
            except TypeError:
                config = get_config()
            except Exception as exc:
                logger.warning(
                    "Failed to read image compression config: %s",
                    safe_error("", exc),
                )
                config = None
            if isinstance(config, dict):
                raw = config.get("provider_settings")
                if isinstance(raw, dict):
                    provider_settings = raw
        return image_compress_args_from_settings(provider_settings)

    async def _build_tool_result_image_parts(
        self,
        cached_images: list[T.Any],
        *,
        tool_result_index: int | None = None,
        max_bytes: int | None = None,
    ) -> tuple[list[ContentPart], int]:
        if not cached_images:
            return [], 0
        modalities = self.provider.provider_config.get("modalities", [])
        if not isinstance(modalities, list) or "image" not in modalities:
            return [], 0

        from astrbot.core.utils.media_utils import (
            MODEL_IMAGE_MAX_INPUT_BYTES,
            prepare_images_for_provider,
        )

        compress_enabled, max_size, quality = self._tool_result_image_settings()
        image_parts: list[ContentPart] = []
        batch_bytes = 0
        limit = (
            self.TOOL_RESULT_IMAGES_MAX_CONTEXT_BYTES
            if max_bytes is None
            else max_bytes
        )
        for cached_image in cached_images:
            file_path = getattr(cached_image, "file_path", "")
            tool_name = getattr(cached_image, "tool_name", "unknown")
            omit_reason: str | None = None
            prepared_paths: list[str] = []
            prepared_frames: list[bytes] = []
            preview_note = ""
            frame_bytes = 0
            try:
                source_path = self.tool_image_cache.resolve_image_path(file_path)
                if source_path is None or not source_path.is_file():
                    omit_reason = "cached image unavailable"
                else:
                    try:
                        input_size = source_path.stat().st_size
                    except OSError:
                        omit_reason = "cached image unavailable"
                    else:
                        if input_size > MODEL_IMAGE_MAX_INPUT_BYTES:
                            omit_reason = "exceeds input size limit"
                        else:
                            prepared_paths = await prepare_images_for_provider(
                                str(source_path),
                                max_size=max_size,
                                quality=quality,
                                resize=compress_enabled,
                            )
                            if not prepared_paths:
                                omit_reason = "could not be prepared within limits"
                            else:
                                try:
                                    prepared_frames = [
                                        Path(path).read_bytes()
                                        for path in prepared_paths
                                    ]
                                except OSError:
                                    omit_reason = "could not be prepared within limits"
                                    prepared_frames = []
                                else:
                                    frame_bytes = sum(
                                        len(frame) for frame in prepared_frames
                                    )
                                    if batch_bytes + frame_bytes > limit:
                                        omit_reason = "batch size limit reached"
                                        prepared_frames = []
                                        frame_bytes = 0
                                    else:
                                        preview_note = await asyncio.to_thread(
                                            _tool_image_preview_note,
                                            source_path,
                                            prepared_frames[0],
                                            len(prepared_frames),
                                        )
            finally:
                for prepared_path in prepared_paths:
                    with suppress(OSError):
                        Path(prepared_path).unlink(missing_ok=True)

            if omit_reason:
                logger.warning("Omitting tool image %s: %s", file_path, omit_reason)
                image_parts.append(
                    TextPart(
                        text=(
                            f"[Image from tool '{tool_name}', path='{file_path}' "
                            f"(omitted: {omit_reason})]"
                        )
                    )
                )
                continue
            if not prepared_frames:
                continue
            batch_bytes += frame_bytes
            image_parts.append(
                TextPart(
                    text=(
                        f"[Image from tool '{tool_name}', path='{file_path}'"
                        f"{preview_note}]"
                    )
                )
            )
            for frame in prepared_frames:
                encoded = base64.b64encode(frame).decode("ascii")
                image_parts.append(
                    ImageURLPart(
                        image_url=ImageURLPart.ImageURL(
                            url=f"data:image/jpeg;base64,{encoded}",
                            id=file_path,
                            tool_result_index=tool_result_index,
                        )
                    )
                )
        return image_parts, batch_bytes

    def _append_tool_result_images(self, image_parts: list[ContentPart]) -> None:
        if not image_parts:
            return
        image_message = Message(role="user", content=image_parts)
        image_message._turn_continuation = True
        self.run_context.messages.append(image_message)
        logger.debug(
            "Appended %d cached image(s) to context for LLM review",
            sum(isinstance(part, ImageURLPart) for part in image_parts),
        )

    async def _resolve_skills_like_tool_call(
        self,
        response: LLMResponse,
    ) -> tuple[LLMResponse, bool]:
        """Resolve the second provider pass required by skills-like tools."""
        if self.tool_schema_mode != "skills_like":
            return response, True
        requery_response, _ = await self._resolve_tool_exec(response)
        if requery_response is response:
            # No re-query ran (for example the selection named an unknown or
            # inactive tool), so the original response and its replay state stay
            # intact.
            return response, True
        if not requery_response.tools_call_name:
            return requery_response, False
        # The re-query produced the tool calls that actually run, so its provider
        # replay state moves as one bundle: call IDs, per-call metadata (e.g. Gemini
        # thought signatures) and the reasoning/signature pair. Mixing the two
        # responses replays a missing or stale signature to the provider on the next
        # turn. Unlike the no-tool-call fallback, which adopts the whole re-query
        # response, the first response's narration is kept.
        response.tools_call_name = requery_response.tools_call_name
        response.tools_call_args = requery_response.tools_call_args
        response.tools_call_ids = requery_response.tools_call_ids
        response.tools_call_extra_content = requery_response.tools_call_extra_content
        response.finish_reason = requery_response.finish_reason
        response.tools_call_errors = requery_response.tools_call_errors
        response.reasoning_content = requery_response.reasoning_content
        response.reasoning_signature = requery_response.reasoning_signature
        response.replay_origin = requery_response.replay_origin
        # The merged assistant turn keeps the selection response's narration but
        # replays the re-query's calls, so neither response's provider state matches
        # it. Drop the selection state instead of continuing from discarded calls.
        response.provider_state = None
        return response, True

    async def _fallback_assistant_response(
        self, resolved_response: LLMResponse
    ) -> T.AsyncGenerator[AgentResponse]:
        """Stream a plain assistant fallback after skills-like tool resolution."""
        logger.warning(
            "skills_like tool re-query returned no tool calls; fallback to assistant response."
        )
        # The re-query reply was not streamed, so in real streaming delivery the
        # trailing delta carries the whole final chain exactly once. Keeping the
        # content llm_result as well would replay its media components.
        emit_stream_delta = self.streaming and not self._stream_to_general
        for response_event in self._final_response_events(
            resolved_response, include_content=not emit_stream_delta
        ):
            yield response_event
        await self._complete_with_assistant_response(resolved_response)
        if self.streaming:
            if resolved_response.reasoning_content:
                yield AgentResponse(
                    type="streaming_delta",
                    data=AgentResponseData(
                        chain=MessageChain(type="reasoning").message(
                            resolved_response.reasoning_content,
                        ),
                    ),
                )
            chain = resolved_response.result_chain
            if not chain and resolved_response.completion_text:
                chain = MessageChain().message(resolved_response.completion_text)
            if chain:
                yield AgentResponse(
                    type="streaming_delta",
                    data=AgentResponseData(chain=chain),
                )

    @override
    async def step(self):
        """Process a single step of the agent.
        This method should return the result of the step.
        """
        if not self.req:
            raise ValueError("Request is not set. Please call reset() first.")

        if self._step_budget_max is not None:
            self._step_budget_used += 1

        if self._is_stop_requested():
            yield await self._finalize_aborted_step()
            return

        while True:
            self._append_pending_follow_ups()
            try:
                await self._prepare_step_request()
            except AgentStopRequested:
                yield await self._finalize_aborted_step()
                return

            trusted_token_usage = self._trusted_token_usage()
            llm_resp_result = None
            streamed_output = False
            try:
                async with aclosing(
                    self._iter_llm_responses_with_fallback(
                        trusted_token_usage=trusted_token_usage
                    )
                ) as responses:
                    async for llm_response in responses:
                        if llm_response.is_chunk:
                            self._record_time_to_first_token()

                            for response_event in self._streaming_response_events(
                                llm_response
                            ):
                                streamed_output = True
                                yield response_event
                            if self._is_stop_requested():
                                break
                            continue
                        llm_resp_result = llm_response

                        self._record_final_response_usage(llm_response)
                        # Agent statistics are serialized immediately below. Record the
                        # completed model-call boundary first so intermediate tool-loop
                        # updates and the final update carry a meaningful duration.
                        self.stats.end_time = time.time()
                        yield AgentResponse(
                            type="agent_stats",
                            data=AgentResponseData(
                                chain=MessageChain(
                                    type="agent_stats",
                                    chain=[Json(data=self.stats.to_dict())],
                                )
                            ),
                        )
                        break  # got final response
            except _ModelInterruptedBySteering:
                # Steering preempted model generation; close the abandoned
                # stream segment and restart this step with the queued input.
                if streamed_output:
                    yield self._streaming_segment_break()
                continue
            except AgentStopRequested:
                yield await self._finalize_aborted_step()
                return

            if not llm_resp_result:
                if self._is_stop_requested():
                    llm_resp_result = LLMResponse(role="assistant", completion_text="")
                else:
                    return

            if self._is_stop_requested():
                yield await self._finalize_aborted_step(llm_resp_result)
                return

            # 处理 LLM 响应
            llm_resp = llm_resp_result

            if llm_resp.role == "err":
                # 如果 LLM 响应错误，转换到错误状态
                yield await self._fail_step(llm_resp)
                return

            if not llm_resp.tools_call_name:
                self._consecutive_tool_arg_error_rounds = 0
                await self._complete_with_assistant_response(llm_resp)

            for response_event in self._final_response_events(llm_resp):
                yield response_event
            # 如果有工具调用，还需处理工具调用
            if llm_resp.tools_call_name:
                try:
                    (
                        resolved_response,
                        should_execute_tools,
                    ) = await self._resolve_tool_calls_for_step(llm_resp)
                except AgentStopRequested:
                    yield await self._finalize_aborted_step()
                    return
                except _ModelInterruptedBySteering:
                    if streamed_output:
                        yield self._streaming_segment_break()
                    continue
                if not should_execute_tools:
                    self._consecutive_tool_arg_error_rounds = 0
                    async for response_event in self._fallback_assistant_response(
                        resolved_response
                    ):
                        yield response_event
                    return
                llm_resp = resolved_response

                error_text = self._record_tool_arg_error_round(llm_resp)
                if error_text is not None:
                    yield await self._fail_step(
                        LLMResponse(role="err", completion_text=error_text)
                    )
                    return

                async for response_event in self._execute_tools_for_step(llm_resp):
                    yield response_event
            return

    async def _execute_tools_for_step(
        self,
        llm_resp: LLMResponse,
    ) -> T.AsyncGenerator[AgentResponse]:
        """Run step tool calls, yielding tool-phase events and recording results."""
        tool_call_result_blocks = []
        image_parts: list[ContentPart] = []
        try:
            async for result in self._handle_function_tools(self.req, llm_resp):
                if result.kind == "tool_call_result_blocks":
                    if result.tool_call_result_blocks is not None:
                        tool_call_result_blocks = result.tool_call_result_blocks
                elif result.image_parts:
                    image_parts.extend(result.image_parts)
                elif result.kind == "message_chain":
                    chain = result.message_chain
                    if chain is None or chain.type is None:
                        # should not happen
                        continue
                    ar_type: AgentResponseType = (
                        "tool_call_result"
                        if chain.type == "tool_direct_result"
                        else cast(AgentResponseType, chain.type)
                    )
                    yield AgentResponse(
                        type=ar_type,
                        data=AgentResponseData(chain=chain),
                    )
        except AgentStopRequested:
            yield await self._finalize_aborted_step(llm_resp)
            return

        self._apply_step_budget_notices(tool_call_result_blocks)
        self._append_tool_results_to_context(
            llm_resp,
            tool_call_result_blocks,
            image_parts,
        )

    @override
    async def step_until_done(
        self, max_step: int = 128
    ) -> T.AsyncGenerator[AgentResponse]:
        """Process steps until the agent is done."""
        self._step_budget_max = max_step
        self._step_budget_used = 0
        self._step_budget_notified = set()
        step_count = 0
        while not self.done() and step_count < max_step:
            step_count += 1
            async for resp in self.step():
                yield resp

        #  如果循环结束了但是 agent 还没有完成，说明是达到了 max_step
        if not self.done():
            logger.warning(
                f"Agent reached max steps ({max_step}), forcing a final response."
            )
            # 拔掉所有工具
            if self.req:
                self.req.func_tool = None
                self.run_context.tools = None
            # Keep the generated instruction in the active user turn.
            limit_message = Message(role="user", content=self.MAX_STEPS_REACHED_PROMPT)
            limit_message._turn_continuation = True
            self.run_context.messages.append(limit_message)
            # 再执行最后一步
            async for resp in self.step():
                yield resp

    def _resolve_function_tool(
        self,
        req: ProviderRequest,
        tool_name: str,
        tool_args: dict[str, T.Any] | None,
    ) -> tuple[FunctionTool | None, dict[str, T.Any], list[str]]:
        """Resolve a tool and discard arguments outside its declared schema."""
        tool_args = tool_args or {}
        tool_set = req.func_tool
        if not tool_set:
            return None, tool_args, []

        function_tool = tool_set.get_tool(tool_name)
        available_tools = tool_set.names()
        if not function_tool:
            return function_tool, tool_args, available_tools

        real_handler = function_tool.handler or getattr(
            getattr(function_tool, "_wrapped", None), "handler", None
        )
        if not real_handler:
            return function_tool, tool_args, available_tools

        params_schema = (
            function_tool.parameters
            if isinstance(function_tool.parameters, dict)
            else {}
        )
        accepts_var_kwargs = False
        first_positional_name: str | None = None
        try:
            handler_params = inspect.signature(real_handler).parameters.values()
        except TypeError, ValueError:
            handler_params = ()
        for param in handler_params:
            if param.kind is inspect.Parameter.VAR_KEYWORD:
                accepts_var_kwargs = True
            elif first_positional_name is None and param.kind in {
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            }:
                first_positional_name = param.name

        reserved_names = _RESERVED_TOOL_ARG_NAMES
        if first_positional_name:
            reserved_names = reserved_names | {first_positional_name}

        valid_params: dict[str, T.Any]
        if (
            accepts_var_kwargs
            and params_schema.get("additionalProperties") is not False
        ):
            valid_params = {
                key: value
                for key, value in tool_args.items()
                if key not in reserved_names
            }
        elif params_schema.get("properties"):
            expected_params = set(params_schema["properties"].keys()) - reserved_names
            valid_params = {
                key: value for key, value in tool_args.items() if key in expected_params
            }
        else:
            valid_params = {}
        ignored_params = set(tool_args) - set(valid_params)
        if ignored_params:
            logger.warning("工具 %s 忽略非期望参数: %s", tool_name, ignored_params)
        return function_tool, valid_params, available_tools

    async def _normalize_call_tool_result(
        self,
        result: CallToolResult,
        *,
        tool_call_id: str,
        tool_name: str,
    ) -> tuple[str, list[T.Any]]:
        """Turn MCP result content into text and cached image records."""
        result_parts: list[str] = []
        cached_images: list[T.Any] = []
        structured_content = getattr(result, "structured_content", None)
        if structured_content is None:
            structured_content = getattr(result, "structuredContent", None)
        if structured_content is not None:
            try:
                result_parts.append(
                    "Structured result:\n"
                    + json.dumps(structured_content, ensure_ascii=False, default=str)
                )
            except TypeError, ValueError:
                result_parts.append("The tool returned structured content.")
        for index, content_item in enumerate(result.content or []):
            image_data = None
            mime_type = "image/png"
            if isinstance(content_item, TextContent):
                result_parts.append(content_item.text)
                continue
            if isinstance(content_item, ImageContent):
                image_data = content_item.data
                mime_type = (
                    getattr(content_item, "mime_type", None)
                    or getattr(content_item, "mimeType", None)
                    or mime_type
                )
            elif isinstance(content_item, EmbeddedResource):
                resource = content_item.resource
                if isinstance(resource, TextResourceContents):
                    result_parts.append(resource.text)
                    continue
                if isinstance(resource, BlobResourceContents) and (
                    getattr(resource, "mime_type", None)
                    or getattr(resource, "mimeType", None)
                    or ""
                ).startswith("image/"):
                    image_data = resource.blob
                    mime_type = (
                        getattr(resource, "mime_type", None)
                        or getattr(resource, "mimeType", None)
                        or mime_type
                    )
                else:
                    result_parts.append(
                        "The tool has returned a data type that is not supported."
                    )
                    continue
            elif getattr(content_item, "type", None) == "audio":
                result_parts.append(
                    "The tool returned audio content, which is not available in the "
                    "agent text context."
                )
                continue
            elif getattr(content_item, "type", None) == "resource_link":
                uri = getattr(content_item, "uri", None)
                result_parts.append(
                    f"The tool returned resource link: {uri}."
                    if uri
                    else "The tool returned a resource link."
                )
                continue
            else:
                result_parts.append(
                    "The tool has returned a data type that is not supported."
                )
                continue

            cached_image = self.tool_image_cache.save_image(
                base64_data=image_data,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                index=index,
                mime_type=mime_type,
            )
            cached_images.append(cached_image)
            result_parts.append(
                f"Image returned and cached at path='{cached_image.file_path}'. "
                "Review the image below. Use send_message_to_user to send it to the user if satisfied, "
                f"with type='image' and path='{cached_image.file_path}'."
            )
        # Empty chunks can precede real output; only the caller decides whether
        # a missing reply should become a notice.
        return "\n\n".join(part for part in result_parts if part), cached_images

    async def _authorize_tool(self, tool: FunctionTool) -> str | None:
        """Run an optional tool-owned authorization check."""
        authorize = getattr(tool, "authorize", None)
        if not callable(authorize):
            return None
        result = authorize(self.run_context)
        if inspect.isawaitable(result):
            result = await result
        return result if isinstance(result, str) else None

    async def _parallel_tool_settings(self) -> tuple[bool, set[str], int, int]:
        """Read the runtime parallel-tool policy from shared preferences."""
        execution_context = getattr(self.run_context.context, "context", None)
        preferences = getattr(execution_context, "preferences", None)
        if preferences is None:
            return False, set(), 8, 1
        try:
            raw = await preferences.global_get("tool_parallel_execution", {})
        except Exception as exc:  # pragma: no cover - defensive runtime fallback
            logger.warning("读取工具并行策略失败: %s", safe_error("", exc))
            return False, set(), 8, 1
        if not isinstance(raw, dict):
            return False, set(), 8, 1
        allowed_raw = raw.get("allowed_tool_ids", [])
        allowed = (
            {
                value.strip()
                for value in allowed_raw
                if isinstance(value, str) and value.strip()
            }
            if isinstance(allowed_raw, list)
            else set()
        )
        try:
            max_calls = max(1, min(8, int(raw.get("max_calls", 8))))
        except TypeError, ValueError:
            max_calls = 8
        try:
            mcp_max_calls = max(1, min(8, int(raw.get("mcp_max_concurrency", 1))))
        except TypeError, ValueError:
            mcp_max_calls = 1
        return bool(raw.get("enabled", False)), allowed, max_calls, mcp_max_calls

    @staticmethod
    def _parallel_blocked_reason(tool: FunctionTool) -> str | None:
        """Return a stable explanation when a tool cannot run concurrently."""
        if not getattr(tool, "active", True):
            return "Tool is inactive."
        return get_parallel_blocked_reason(tool)

    async def _can_parallelize_function_tools(
        self,
        req: ProviderRequest,
        llm_response: LLMResponse,
    ) -> bool:
        """Return whether this complete model batch can safely run in parallel."""
        enabled, allowed_ids, max_calls, _ = await self._parallel_tool_settings()
        names = llm_response.tools_call_name
        if (
            not enabled
            or llm_response.is_truncated
            or llm_response.tools_call_errors
            or len(names) < 2
            or len(names) > max_calls
            or len(llm_response.tools_call_args) != len(names)
            or len(llm_response.tools_call_ids) != len(names)
            or not req.func_tool
        ):
            return False

        for name, args in zip(
            llm_response.tools_call_name,
            llm_response.tools_call_args,
            strict=True,
        ):
            tool, _, _ = self._resolve_function_tool(req, name, args)
            if tool is None:
                return False
            blocked_reason = self._parallel_blocked_reason(tool)
            if blocked_reason is not None or get_tool_id(tool) not in allowed_ids:
                return False
        return True

    async def _execute_parallel_tool_call(
        self,
        req: ProviderRequest,
        tool_name: str,
        tool_args: dict[str, T.Any] | None,
        tool_call_id: str,
        tool_call_streak: int,
        mcp_max_concurrency: int,
    ) -> _ParallelToolOutcome:
        """Execute one already-approved call for the parallel TaskGroup."""
        if self._is_stop_requested():
            raise AgentStopRequested("Agent stop requested before parallel tool start.")
        func_tool, valid_params, available_tools = self._resolve_function_tool(
            req,
            tool_name,
            tool_args,
        )
        guidance = self._build_repeated_tool_call_guidance(tool_name, tool_call_streak)
        if func_tool is None:
            return _ParallelToolOutcome(
                tool_name,
                tool_call_id,
                tool_call_streak,
                f"error: Tool {tool_name} not found. Available tools are: "
                f"{', '.join(available_tools)}{guidance}",
            )

        authorization_error = await self._authorize_tool(func_tool)
        if authorization_error is not None:
            return _ParallelToolOutcome(
                tool_name,
                tool_call_id,
                tool_call_streak,
                authorization_error + guidance,
            )

        final_response: CallToolResult | None = None
        empty_result_error: bool | None = None
        result_parts: list[str] = []
        cached_images: list[T.Any] = []
        hook_started = False
        # Keep hook edits local to execution and preserve the recorded call.
        tool_params = copy.deepcopy(valid_params)
        try:
            try:
                await self.agent_hooks.on_tool_start(
                    self.run_context,
                    func_tool,
                    tool_params,
                )
                hook_started = True
            except Exception as exc:
                logger.error("Error in on_tool_start hook: %s", safe_error("", exc))

            authorization_error = await self._authorize_tool(func_tool)
            if authorization_error is not None:
                return _ParallelToolOutcome(
                    tool_name,
                    tool_call_id,
                    tool_call_streak,
                    authorization_error + guidance,
                )

            if self._is_stop_requested():
                raise AgentStopRequested(
                    "Agent stop requested before parallel tool execution."
                )

            mcp_client = getattr(func_tool, "mcp_client", None)
            configure_parallel_limit = getattr(
                mcp_client, "configure_parallel_limit", None
            )
            if callable(configure_parallel_limit):
                configure_parallel_limit(mcp_max_concurrency)

            executor = self.tool_executor.execute(
                tool=func_tool,
                run_context=self.run_context,
                **copy.deepcopy(tool_params),
            )
            async for resp in self._iter_tool_executor_results(executor):  # type: ignore
                if isinstance(resp, CallToolResult):
                    final_response = resp
                    is_error = bool(
                        getattr(resp, "is_error", False)
                        or getattr(resp, "isError", False)
                    )
                    inline_result, images = await self._normalize_call_tool_result(
                        resp,
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                    )
                    cached_images.extend(images)
                    if not inline_result:
                        empty_result_error = empty_result_error or is_error
                    else:
                        # Text from a later chunk wins over an earlier empty one.
                        empty_result_error = None
                        if is_error:
                            inline_result = f"error: {inline_result}"
                        result_parts.append(inline_result)
                elif resp is None:
                    result_parts.append(
                        "error: Direct-send tools are not supported in a parallel batch."
                    )
                else:
                    result_parts.append(
                        "*The tool has returned an unsupported type. Please check "
                        "the tool definition and implementation.*"
                    )
        except AgentStopRequested:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Parallel tool %s failed: %s",
                tool_name,
                safe_error("", exc),
                exc_info=True,
            )
            result_parts.append(f"error: {safe_error('', exc)}")
        finally:
            if hook_started:
                try:
                    await self.agent_hooks.on_tool_end(
                        self.run_context,
                        func_tool,
                        valid_params,
                        final_response,
                    )
                except Exception as exc:
                    logger.error("Error in on_tool_end hook: %s", safe_error("", exc))

        content = "\n\n".join(part for part in result_parts if part)
        if not content:
            content = (
                "error: The tool failed without returning any content."
                if empty_result_error
                else "The tool returned no content."
            )
        content = await self._materialize_large_tool_result(
            tool_call_id=tool_call_id,
            content=content,
        )
        return _ParallelToolOutcome(
            tool_name,
            tool_call_id,
            tool_call_streak,
            content + guidance,
            cached_images,
            final_response,
        )

    async def _handle_parallel_function_tools(
        self,
        req: ProviderRequest,
        llm_response: LLMResponse,
    ) -> T.AsyncGenerator[_HandleFunctionToolsResult]:
        """Execute an approved model batch concurrently and write it back ordered."""
        if self._is_stop_requested():
            raise AgentStopRequested("Agent stop requested before parallel tools.")
        calls = list(
            zip(
                llm_response.tools_call_name,
                llm_response.tools_call_args,
                llm_response.tools_call_ids,
                strict=True,
            )
        )
        for tool_name, tool_args, tool_call_id in calls:
            if self._is_stop_requested():
                raise AgentStopRequested(
                    "Agent stop requested before emitting a tool call."
                )
            yield _HandleFunctionToolsResult.from_message_chain(
                MessageChain(
                    type="tool_call",
                    chain=[
                        Json(
                            data={
                                "id": tool_call_id,
                                "name": tool_name,
                                "args": tool_args,
                                "ts": time.time(),
                            }
                        )
                    ],
                )
            )

        outcomes: list[_ParallelToolOutcome | None] = [None] * len(calls)
        interrupted = asyncio.Event()
        _, _, _, mcp_max_concurrency = await self._parallel_tool_settings()
        call_streaks = [
            self._track_tool_call_streak(tool_name, tool_args)
            for tool_name, tool_args, _ in calls
        ]

        async def _run_one(index: int, call: tuple[str, dict[str, T.Any], str]) -> None:
            try:
                outcomes[index] = await self._execute_parallel_tool_call(
                    req,
                    call[0],
                    call[1],
                    call[2],
                    call_streaks[index],
                    mcp_max_concurrency,
                )
            except AgentStopRequested:
                interrupted.set()
            except Exception as exc:
                outcomes[index] = _ParallelToolOutcome(
                    tool_name=call[0],
                    tool_call_id=call[2],
                    tool_call_streak=call_streaks[index],
                    content=f"Error: {safe_error('', exc)}",
                )

        async with asyncio.TaskGroup() as task_group:
            for index, call in enumerate(calls):
                if self._is_stop_requested():
                    raise AgentStopRequested(
                        "Agent stop requested before scheduling a tool call."
                    )
                task_group.create_task(
                    _run_one(index, call),
                    name=f"parallel-tool:{call[0]}:{call[2]}",
                )

        if interrupted.is_set():
            raise AgentStopRequested("Parallel tool execution interrupted.")

        result_blocks: list[ToolCallMessageSegment] = []
        remaining_image_bytes = self.TOOL_RESULT_IMAGES_MAX_CONTEXT_BYTES
        for outcome in outcomes:
            if outcome is None:
                continue
            if outcome.cached_images:
                image_parts, used_bytes = await self._build_tool_result_image_parts(
                    outcome.cached_images,
                    tool_result_index=len(result_blocks),
                    max_bytes=remaining_image_bytes,
                )
                remaining_image_bytes -= used_bytes
                if image_parts:
                    yield _HandleFunctionToolsResult.from_image_parts(image_parts)
            block = ToolCallMessageSegment(
                role="tool",
                tool_call_id=outcome.tool_call_id,
                content=outcome.content,
            )
            result_blocks.append(block)
            yield _HandleFunctionToolsResult.from_message_chain(
                MessageChain(
                    type="tool_call_result",
                    chain=[
                        Json(
                            data={
                                "id": outcome.tool_call_id,
                                "ts": time.time(),
                                "result": str(block.content),
                            }
                        )
                    ],
                )
            )
            logger.info("Tool `%s` Result: %s", outcome.tool_name, outcome.content)

        if result_blocks:
            yield _HandleFunctionToolsResult.from_tool_call_result_blocks(result_blocks)

    async def _handle_function_tools(
        self,
        req: ProviderRequest,
        llm_response: LLMResponse,
    ) -> T.AsyncGenerator[_HandleFunctionToolsResult]:
        """处理函数工具调用。"""
        if self._is_stop_requested():
            raise AgentStopRequested("Agent stop requested before tool execution.")
        if await self._can_parallelize_function_tools(req, llm_response):
            async for result in self._handle_parallel_function_tools(req, llm_response):
                yield result
            return

        tool_call_result_blocks: list[ToolCallMessageSegment] = []
        remaining_image_bytes = self.TOOL_RESULT_IMAGES_MAX_CONTEXT_BYTES
        logger.info(f"Agent 使用工具: {llm_response.tools_call_name}")

        def _append_tool_call_result(tool_call_id: str, content: str) -> None:
            tool_call_result_blocks.append(
                ToolCallMessageSegment(
                    role="tool",
                    tool_call_id=tool_call_id,
                    content=content,
                ),
            )

        # 执行函数调用
        for func_tool_name, func_tool_args, func_tool_id in zip(
            llm_response.tools_call_name,
            llm_response.tools_call_args,
            llm_response.tools_call_ids,
            strict=True,
        ):
            if self._is_stop_requested():
                raise AgentStopRequested(
                    "Agent stop requested before emitting a tool call."
                )
            tool_result_blocks_start = len(tool_call_result_blocks)
            tool_call_streak = self._track_tool_call_streak(
                func_tool_name,
                func_tool_args,
            )
            yield _HandleFunctionToolsResult.from_message_chain(
                MessageChain(
                    type="tool_call",
                    chain=[
                        Json(
                            data={
                                "id": func_tool_id,
                                "name": func_tool_name,
                                "args": func_tool_args,
                                "ts": time.time(),
                            }
                        )
                    ],
                )
            )
            try:
                arg_error = llm_response.tools_call_errors.get(func_tool_id)
                if llm_response.is_truncated or arg_error:
                    error_code = (
                        "tool_call_truncated"
                        if llm_response.is_truncated
                        else "invalid_tool_arguments"
                    )
                    if llm_response.is_truncated:
                        tool_err_msg = (
                            f"error: Tool '{func_tool_name}' was not executed because "
                            "the response reached the output token limit (max_tokens) "
                            "and its arguments may be truncated. Re-issue the tool "
                            "call with shorter, complete arguments, or split the work "
                            "into smaller tool calls."
                        )
                    else:
                        tool_err_msg = (
                            f"error: Tool '{func_tool_name}' was not executed because "
                            f"its arguments are invalid ({arg_error}). Fix the JSON "
                            "arguments and re-issue the tool call."
                        )
                    logger.warning(
                        "Skipping execution of tool '%s' (%s): %s",
                        func_tool_name,
                        error_code,
                        arg_error or f"finish_reason={llm_response.finish_reason}",
                    )
                    _append_tool_call_result(func_tool_id, tool_err_msg)
                    continue

                if not req.func_tool:
                    _append_tool_call_result(
                        func_tool_id, "error: No tools are available."
                    )
                    continue

                func_tool, valid_params, available_tools = self._resolve_function_tool(
                    req,
                    func_tool_name,
                    func_tool_args,
                )
                func_tool_args = func_tool_args or {}
                logger.info(f"使用工具：{func_tool_name}，参数：{func_tool_args}")

                if not func_tool or not func_tool.active:
                    available_tools = [
                        tool.name for tool in req.func_tool if tool.active
                    ]
                    logger.warning(f"未找到指定的工具: {func_tool_name}，将跳过。")
                    _append_tool_call_result(
                        func_tool_id,
                        f"error: Tool {func_tool_name} not found. Available tools are: {', '.join(available_tools)}",
                    )
                    continue

                # Keep hook edits local to execution and preserve the recorded call.
                valid_params = copy.deepcopy(valid_params)

                try:
                    await self.agent_hooks.on_tool_start(
                        self.run_context,
                        func_tool,
                        valid_params,
                    )
                except Exception as e:
                    logger.error(f"Error in on_tool_start hook: {e}", exc_info=True)

                if self._is_stop_requested():
                    raise AgentStopRequested(
                        "Agent stop requested before tool execution."
                    )

                executor = self.tool_executor.execute(
                    tool=func_tool,
                    run_context=self.run_context,
                    **copy.deepcopy(valid_params),  # 只传递有效的参数
                )

                empty_result_error: bool | None = None
                _final_resp: CallToolResult | None = None
                async for resp in self._iter_tool_executor_results(executor):  # type: ignore
                    if isinstance(resp, CallToolResult):
                        res = resp
                        _final_resp = resp
                        is_error = bool(
                            getattr(res, "is_error", False)
                            or getattr(res, "isError", False)
                        )
                        (
                            inline_result,
                            cached_images,
                        ) = await self._normalize_call_tool_result(
                            res,
                            tool_call_id=func_tool_id,
                            tool_name=func_tool_name,
                        )
                        if not inline_result:
                            empty_result_error = empty_result_error or is_error
                        (
                            image_parts,
                            used_bytes,
                        ) = await self._build_tool_result_image_parts(
                            cached_images,
                            tool_result_index=len(tool_call_result_blocks),
                            max_bytes=remaining_image_bytes,
                        )
                        remaining_image_bytes -= used_bytes
                        if image_parts:
                            yield _HandleFunctionToolsResult.from_image_parts(
                                image_parts
                            )
                        if inline_result:
                            if is_error:
                                inline_result = f"error: {inline_result}"
                            inline_result = await self._materialize_large_tool_result(
                                tool_call_id=func_tool_id,
                                content=inline_result,
                            )
                            _append_tool_call_result(
                                func_tool_id,
                                inline_result
                                + self._build_repeated_tool_call_guidance(
                                    func_tool_name, tool_call_streak
                                ),
                            )

                    elif resp is None:
                        # Tool 直接请求发送消息给用户
                        # 这里我们将直接结束 Agent Loop
                        # 发送消息逻辑在 ToolExecutor 中处理了
                        logger.warning(
                            f"{func_tool_name} 没有返回值，或者已将结果直接发送给用户。"
                        )
                        self._transition_state(AgentState.DONE)
                        self.stats.end_time = time.time()
                        _append_tool_call_result(
                            func_tool_id,
                            "The tool has no return value, or has sent the result directly to the user."
                            + self._build_repeated_tool_call_guidance(
                                func_tool_name, tool_call_streak
                            ),
                        )
                    else:
                        # 不应该出现其他类型
                        logger.warning(
                            f"Tool 返回了不支持的类型: {type(resp)}。",
                        )
                        _append_tool_call_result(
                            func_tool_id,
                            "*The tool has returned an unsupported type. Please tell the user to check the definition and implementation of this tool.*"
                            + self._build_repeated_tool_call_guidance(
                                func_tool_name, tool_call_streak
                            ),
                        )

                try:
                    await self.agent_hooks.on_tool_end(
                        self.run_context,
                        func_tool,
                        func_tool_args,
                        _final_resp,
                    )
                except Exception as e:
                    logger.error(f"Error in on_tool_end hook: {e}", exc_info=True)

                # Empty chunks can precede real output. Use the status captured
                # before the hook and add a notice only if this call has no reply.
                if (
                    empty_result_error is not None
                    and len(tool_call_result_blocks) == tool_result_blocks_start
                ):
                    message = (
                        "error: The tool failed without returning any content."
                        if empty_result_error
                        else "The tool returned no content."
                    )
                    _append_tool_call_result(
                        func_tool_id,
                        message
                        + self._build_repeated_tool_call_guidance(
                            func_tool_name, tool_call_streak
                        ),
                    )
            except Exception as e:
                if isinstance(e, AgentStopRequested):
                    raise
                logger.warning("Tool execution failed: %s", safe_error("", e))
                _append_tool_call_result(
                    func_tool_id,
                    f"error: {safe_error('', e)}"
                    + self._build_repeated_tool_call_guidance(
                        func_tool_name, tool_call_streak
                    ),
                )

            if len(tool_call_result_blocks) > tool_result_blocks_start:
                tool_result_content = str(tool_call_result_blocks[-1].content)
                yield _HandleFunctionToolsResult.from_message_chain(
                    MessageChain(
                        type="tool_call_result",
                        chain=[
                            Json(
                                data={
                                    "id": func_tool_id,
                                    "ts": time.time(),
                                    "result": tool_result_content,
                                }
                            )
                        ],
                    )
                )
                logger.info(f"Tool `{func_tool_name}` Result: {tool_result_content}")

        # 处理函数调用响应
        if tool_call_result_blocks:
            yield _HandleFunctionToolsResult.from_tool_call_result_blocks(
                tool_call_result_blocks
            )

    def _build_tool_requery_context(
        self,
        tool_names: list[str],
        extra_instruction: str | None = None,
    ) -> list[dict[str, T.Any]]:
        """Build contexts for re-querying LLM with param-only tool schemas."""
        contexts: list[dict[str, T.Any]] = []
        for msg in self.run_context.messages:
            if hasattr(msg, "model_dump"):
                contexts.append(msg.model_dump())  # type: ignore[call-arg]
            elif isinstance(msg, dict):
                contexts.append(copy.deepcopy(msg))
        instruction = interpolate_placeholders(
            self.SKILLS_LIKE_REQUERY_INSTRUCTION_TEMPLATE,
            {"tool_names": ", ".join(tool_names)},
        )
        if extra_instruction:
            instruction = f"{instruction}\n{extra_instruction}"
        contexts.append({"role": "user", "content": instruction})
        return contexts

    @staticmethod
    def _has_meaningful_assistant_reply(llm_resp: LLMResponse) -> bool:
        text = (llm_resp.completion_text or "").strip()
        return bool(text)

    def _build_tool_subset(self, tool_set: ToolSet, tool_names: list[str]) -> ToolSet:
        """Build a subset of tools from the given tool set based on tool names."""
        subset = ToolSet()
        for name in tool_names:
            tool = tool_set.get_tool(name)
            if tool:
                subset.add_tool(tool)
        return subset

    async def _resolve_tool_exec(
        self,
        llm_resp: LLMResponse,
    ) -> tuple[LLMResponse, ToolSet | None]:
        """Used in 'skills_like' tool schema mode to re-query LLM with param-only tool schemas."""
        if self._is_stop_requested():
            raise AgentStopRequested(
                "Agent stop requested before skills-like re-query."
            )
        tool_names = llm_resp.tools_call_name
        if not tool_names:
            return llm_resp, self.req.func_tool
        full_tool_set = self.req.func_tool
        if not isinstance(full_tool_set, ToolSet):
            return llm_resp, self.req.func_tool

        subset = self._build_tool_subset(full_tool_set, tool_names)
        if not subset.tools:
            return llm_resp, full_tool_set

        if self._tool_schema_param_set is None:
            self._tool_schema_param_set = full_tool_set.get_param_only_tool_set()
        if isinstance(self._tool_schema_param_set, ToolSet):
            param_subset = self._build_tool_subset(
                self._tool_schema_param_set, tool_names
            )
            if param_subset.tools and tool_names:
                is_primary = self.provider is self._primary_provider
                requery_model = self.req.model if is_primary else None
                contexts = self._build_tool_requery_context(tool_names)
                requery_resp = await self._await_stop_interruptibly(
                    self.provider.text_chat(
                        contexts=self._sanitize_contexts_for_provider(contexts),
                        func_tool=param_subset,
                        model=requery_model,
                        session_id=self.req.session_id,
                        extra_user_content_parts=self.req.extra_user_content_parts,
                        # tool_choice="required",
                        abort_signal=self._abort_signal,
                        request_max_retries=self.request_max_retries,
                    ),
                    interrupt_for_steering=True,
                )
                if requery_resp:
                    llm_resp = requery_resp
                    self._sanitize_malformed_tool_calls(llm_resp)

                # If the re-query still returns no tool calls, and also does not have a meaningful assistant reply,
                # we consider it as a failure of the LLM to follow the tool-use instruction,
                # and we will retry once with a stronger instruction that explicitly requires the LLM to either call the tool or give an explanation.
                if (
                    not llm_resp.tools_call_name
                    and not self._has_meaningful_assistant_reply(llm_resp)
                ):
                    logger.warning(
                        "skills_like tool re-query returned no tool calls and no explanation; retrying with stronger instruction."
                    )
                    repair_contexts = self._build_tool_requery_context(
                        tool_names,
                        extra_instruction=self.SKILLS_LIKE_REQUERY_REPAIR_INSTRUCTION,
                    )
                    repair_resp = await self._await_stop_interruptibly(
                        self.provider.text_chat(
                            contexts=self._sanitize_contexts_for_provider(
                                repair_contexts
                            ),
                            func_tool=param_subset,
                            model=requery_model,
                            session_id=self.req.session_id,
                            extra_user_content_parts=self.req.extra_user_content_parts,
                            # tool_choice="required",
                            abort_signal=self._abort_signal,
                            request_max_retries=self.request_max_retries,
                        ),
                        interrupt_for_steering=True,
                    )
                    if repair_resp:
                        llm_resp = repair_resp
                        self._sanitize_malformed_tool_calls(llm_resp)

        return llm_resp, subset

    def done(self) -> bool:
        """检查 Agent 是否已完成工作"""
        return self._state in (AgentState.DONE, AgentState.ERROR)

    def request_stop(self) -> None:
        self._abort_signal.set()
        for operation in tuple(self._inflight_operations):
            if not operation.done():
                operation.cancel()

    def _is_stop_requested(self) -> bool:
        return self._abort_signal.is_set()

    def was_aborted(self) -> bool:
        return self._aborted

    def get_final_llm_resp(self) -> LLMResponse | None:
        return self.final_llm_resp

    async def _finalize_aborted_step(
        self,
        llm_resp: LLMResponse | None = None,
    ) -> AgentResponse:
        logger.info("Agent execution was requested to stop by user.")
        if self._aborted:
            return AgentResponse(
                type="aborted",
                data=AgentResponseData(chain=MessageChain(type="aborted")),
            )
        llm_resp = LLMResponse(
            role="assistant",
            completion_text=self.STOP_HISTORY_ASSISTANT_TEXT,
        )
        self.final_llm_resp = llm_resp
        self._aborted = True
        self._transition_state(AgentState.DONE)
        self.stats.end_time = time.time()

        await self._notify_agent_done(llm_resp)

        self._resolve_unconsumed_follow_ups()
        return AgentResponse(
            type="aborted",
            data=AgentResponseData(chain=MessageChain(type="aborted")),
        )

    async def _close_executor(self, executor: T.Any) -> None:
        close_executor = getattr(executor, "aclose", None)
        if close_executor is None:
            return
        await self._close_async_generator(executor)

    async def _iter_tool_executor_results(
        self,
        executor: T.AsyncGenerator[ToolExecutorResultT],
    ) -> T.AsyncGenerator[ToolExecutorResultT]:
        executor = iterate_in_task(executor)

        async def _next_executor_result() -> ToolExecutorResultT:
            return await anext(executor)

        try:
            while True:
                if self._is_stop_requested():
                    raise AgentStopRequested(
                        "Tool execution interrupted before reading the next tool result."
                    )

                try:
                    yield await self._await_stop_interruptibly(
                        _next_executor_result(),
                        close_after_stop=lambda: self._close_executor(executor),
                    )
                except StopAsyncIteration:
                    return
        finally:
            await self._close_executor(executor)
