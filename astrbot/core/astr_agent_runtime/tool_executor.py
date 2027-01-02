import asyncio
import base64
import inspect
import json
import mimetypes
import time
import typing as T
import uuid
from collections.abc import AsyncGenerator as AsyncGeneratorABC
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from contextlib import aclosing, suppress
from copy import copy
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from astrbot import logger
from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.loop_policy import (
    btw_config as btw_config_for,
)
from astrbot.core.agent.loop_policy import (
    is_btw_enabled,
    loop_mode_of,
    resolve_computer_runtime,
    work_loop_is_read_only,
)
from astrbot.core.agent.mcp_client import MCPTool
from astrbot.core.agent.mcp_wire_types import (
    CallToolResult,
    ImageContent,
    TextContent,
)
from astrbot.core.agent.message import Message
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
from astrbot.core.astr_agent_runtime.context import AstrAgentContext
from astrbot.core.astr_agent_runtime.tools.computer_tools import (
    ExecuteShellTool,
    FileEditTool,
    FileReadTool,
    FileWriteTool,
    GrepTool,
    LocalPythonTool,
    ShellSessionTool,
)
from astrbot.core.astr_agent_runtime.tools.message_tools import SendMessageToUserTool
from astrbot.core.astr_main_agent_resources import (
    BACKGROUND_TASK_RESULT_WOKE_SYSTEM_PROMPT,
)
from astrbot.core.auth.models import Resource
from astrbot.core.auth.rules import MCP_SERVER_METADATA_KEY
from astrbot.core.content_moderation import (
    TOOL_RESULT_REMOVED_NOTICE,
    get_content_moderator,
)
from astrbot.core.conversation_mgr import load_sanitized_history
from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.message.components import Image
from astrbot.core.message.interactive_ui import ViewResult, emit_view
from astrbot.core.message.message_event_result import (
    MessageChain,
    MessageEventResult,
)
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.tool_catalog import (
    tool_blocked_in_loop,
    tool_is_available_in_loop,
    tool_required_actions,
)
from astrbot.core.tools.coding_tools import DelegateCodingTaskTool
from astrbot.core.tools.tool_tasks import (
    ToolTask,
    register_tool_task,
    timeout_reminder,
    trim_pending_outputs,
)
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.async_generator import iterate_in_task
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.history_saver import persist_agent_history
from astrbot.core.utils.image_ref_utils import (
    is_supported_image_ref,
    normalize_external_image_url,
)
from astrbot.core.utils.media_utils import (
    EventMediaStore,
    describe_media_ref,
    detect_image_mime_type,
    file_uri_to_path,
    is_file_uri,
)
from astrbot.core.utils.plugin_scope import plugin_id_for_callback, plugin_scope
from astrbot.core.utils.string_utils import (
    interpolate_placeholders,
    normalize_and_dedupe_strings,
)
from astrbot.core.utils.task_utils import create_tracked_task
from astrbot.core.utils.trace import trace_execution


class FunctionToolExecutor(BaseFunctionToolExecutor[AstrAgentContext]):
    @classmethod
    def _required_actions(cls, tool: FunctionTool) -> tuple[str, ...]:
        """Classify every tool at the shared execution boundary."""
        from astrbot.core.tool_catalog import tool_required_actions

        return tool_required_actions(tool)

    @classmethod
    def _loop_policy_error(
        cls,
        tool: FunctionTool,
        run_context: ContextWrapper[AstrAgentContext],
    ) -> str | None:
        """Return an error when the originating loop must not run this tool.

        The catalog is assembled from a snapshot of the profile, so a tool can
        still be called after the loop's own policy changed: a handoff may
        carry tools across, and a profile can be edited while a run is in
        flight.  The same rule the catalog applies is therefore applied again
        here, at the single point every tool call passes through.
        """
        event = getattr(run_context.context, "event", None)
        runtime = getattr(run_context.context, "context", None)
        if event is None or runtime is None:
            return None
        get_config = getattr(runtime, "get_config", None)
        if not callable(get_config):
            return None
        try:
            profile = get_config(umo=event.unified_msg_origin)
        except TypeError:
            return None
        if not isinstance(profile, dict):
            return None
        if not is_btw_enabled(profile):
            return None
        loop_mode = loop_mode_of(event.get_extra("btw_loop"))
        if not tool_blocked_in_loop(
            str(getattr(tool, "name", "")),
            cls._required_actions(tool),
            loop_mode=loop_mode,
            work_loop_read_only=work_loop_is_read_only(profile, loop_mode),
        ):
            return None
        return (
            f"error: Permission denied. Tool {getattr(tool, 'name', 'unknown')!r} "
            f"is not available in the {loop_mode} loop."
        )

    @classmethod
    async def _authorize_execution(
        cls,
        tool: FunctionTool,
        run_context: ContextWrapper[AstrAgentContext],
    ) -> str | None:
        event = getattr(run_context.context, "event", None)
        runtime = getattr(run_context.context, "context", None)
        authorization = getattr(runtime, "authorization", None)
        if event is None:
            return "error: Permission denied. Authorization context is unavailable."
        if authorization is None or getattr(event, "subject", None) is None:
            return "error: Permission denied. Authorization context is unavailable."
        if (
            getattr(event, "resource", None) is None
            or getattr(event, "auth_context", None) is None
        ):
            return "error: Permission denied. Authorization context is unavailable."
        resource = Resource.named(
            "tool",
            str(getattr(tool, "name", "unknown")),
            config_id=event.resource.config_id,
        )
        required_actions = cls._required_actions(tool)
        if not required_actions:
            return "error: Permission denied. Tool action is not declared."
        context = event.auth_context
        server_name = getattr(tool, "mcp_server_name", None)
        if isinstance(server_name, str) and server_name:
            # Trusted server identity from the tool object, so permission
            # rules can decide MCP tools by server name instead of guessing
            # it from the allocated LLM-facing tool name.
            metadata = dict(getattr(context, "metadata", {}) or {})
            metadata[MCP_SERVER_METADATA_KEY] = server_name
            context = replace(context, metadata=metadata)
        for action in required_actions:
            decision = await authorization.authorize(
                event.subject, action, resource, context
            )
            if not decision.allowed:
                return "error: Permission denied. Tool action is not authorized."
        return None

    @classmethod
    def _collect_image_urls_from_args(cls, image_urls_raw: T.Any) -> list[str]:
        if image_urls_raw is None:
            return []

        if isinstance(image_urls_raw, str):
            return [image_urls_raw]

        if isinstance(image_urls_raw, (Sequence, AbstractSet)) and not isinstance(
            image_urls_raw, (str, bytes, bytearray)
        ):
            return [item for item in image_urls_raw if isinstance(item, str)]

        logger.debug(
            "Unsupported image_urls type in handoff tool args: %s",
            type(image_urls_raw).__name__,
        )
        return []

    @classmethod
    async def _collect_image_urls_from_message(
        cls, run_context: ContextWrapper[AstrAgentContext]
    ) -> list[str]:
        urls: list[str] = []
        event = getattr(run_context.context, "event", None)
        message_obj = getattr(event, "message_obj", None)
        message = getattr(message_obj, "message", None)
        if message:
            for idx, component in enumerate(message):
                if not isinstance(component, Image):
                    continue
                try:
                    path = await component.convert_to_file_path()
                    if path:
                        urls.append(path)
                except Exception as e:
                    logger.error(
                        "Failed to convert handoff image component at index %d: %s",
                        idx,
                        e,
                        exc_info=True,
                    )
        return urls

    @classmethod
    def _event_media_store(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
    ) -> EventMediaStore | None:
        event = getattr(run_context.context, "event", None)
        return getattr(event, "_media", None)

    @classmethod
    def _event_owned_media_file(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
        candidate_path: str,
    ) -> Path | None:
        """Return the resolved path when the current event owns this media file.

        Shared directories such as the AstrBot temp root or ``data/attachments``
        hold files for every session, so event images are authorized per file
        through media ownership recorded by adapters and preprocessing.
        """
        media_store = cls._event_media_store(run_context)
        if media_store is None:
            return None
        return media_store.resolve_owned_path(candidate_path)

    @staticmethod
    def _local_image_data_url(path: str | Path, data: bytes) -> str:
        """Encode authorized local image bytes as a stable inline data URL."""
        mime_type = detect_image_mime_type(data, default_mime_type=None)
        if mime_type is None:
            mime_type = mimetypes.guess_type(str(path))[0]
        if not mime_type or not mime_type.startswith("image/"):
            mime_type = "application/octet-stream"
        encoded = base64.b64encode(data).decode("ascii")
        return f"data:{mime_type};base64,{encoded}"

    @staticmethod
    def _wake_tool_args(tool_args: dict[str, T.Any]) -> dict[str, T.Any]:
        """Return background wake tool args without inline media payloads."""
        image_urls = tool_args.get("image_urls")
        if not isinstance(image_urls, list):
            return tool_args
        sanitized_urls = [
            describe_media_ref(url)
            if isinstance(url, str) and url.startswith(("data:", "base64://"))
            else url
            for url in image_urls
        ]
        if sanitized_urls == image_urls:
            return tool_args
        return {**tool_args, "image_urls": sanitized_urls}

    @classmethod
    async def _resolve_handoff_local_image_path(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
        item: str,
        *,
        resolver: SendMessageToUserTool,
        extensionless_local_roots: tuple[str, ...],
        extensionless_local_files: tuple[str, ...] = (),
        extra_allowed_files: tuple[Path, ...] = (),
    ) -> str | None:
        candidate_path = item
        try:
            if is_file_uri(item):
                parsed = urlsplit(item)
                netloc = parsed.netloc
                is_windows_drive = (
                    len(netloc) == 2 and netloc[1] == ":" and netloc[0].isalpha()
                )
                if netloc and netloc.lower() != "localhost" and not is_windows_drive:
                    logger.warning("Blocked remote file URI in handoff image_urls.")
                    return None
                candidate_path = file_uri_to_path(item)

            if candidate_path.startswith(("\\\\", "//")):
                logger.warning("Blocked UNC network path in handoff image_urls.")
                return None

            if not is_supported_image_ref(
                candidate_path,
                allow_extensionless_existing_local_file=True,
                extensionless_local_roots=extensionless_local_roots,
                extensionless_local_files=extensionless_local_files,
            ):
                return None

            resolved_path, _ = await resolver._resolve_component_path(
                run_context,
                candidate_path,
                component_type="image",
                extra_allowed_files=extra_allowed_files,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning(
                "Blocked or unresolved local path in handoff image_urls (%s).",
                type(exc).__name__,
            )
            return None
        return resolved_path

    @classmethod
    async def _collect_handoff_image_urls(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
        image_urls_raw: T.Any,
    ) -> list[str]:
        extensionless_local_roots = (get_astrbot_temp_path(),)
        event = getattr(run_context.context, "event", None)
        resolver = SendMessageToUserTool()
        allowed_roots = resolver.allowed_roots_for_umo(
            getattr(event, "unified_msg_origin", None)
        )
        raw_args = normalize_and_dedupe_strings(
            cls._collect_image_urls_from_args(image_urls_raw)
        )
        sanitized: list[str] = []
        dropped_count = 0

        for item in raw_args:
            external_url = normalize_external_image_url(item, allow_data=False)
            if external_url is not None:
                sanitized.append(external_url)
                continue
            if (
                item[:9]
                .lower()
                .startswith(("http://", "https://", "data:", "base64://"))
            ):
                dropped_count += 1
                continue

            resolved_path = await cls._resolve_handoff_local_image_path(
                run_context,
                item,
                resolver=resolver,
                extensionless_local_roots=extensionless_local_roots,
            )
            if resolved_path is None:
                dropped_count += 1
                continue
            media_bytes = await asyncio.to_thread(
                EventMediaStore.read_safe_local_file,
                resolved_path,
                allowed_roots=allowed_roots,
            )
            if media_bytes is None:
                dropped_count += 1
                continue
            sanitized.append(cls._local_image_data_url(resolved_path, media_bytes))

        media_store = cls._event_media_store(run_context)
        event_candidates = normalize_and_dedupe_strings(
            await cls._collect_image_urls_from_message(run_context)
        )
        for item in event_candidates:
            if media_store is None:
                dropped_count += 1
                continue
            owned_file = cls._event_owned_media_file(run_context, item)
            if owned_file is None:
                dropped_count += 1
                continue
            resolved_path = await cls._resolve_handoff_local_image_path(
                run_context,
                str(owned_file),
                resolver=resolver,
                extensionless_local_roots=extensionless_local_roots,
                extensionless_local_files=(str(owned_file),),
                extra_allowed_files=(owned_file,),
            )
            if (
                resolved_path is None
                or cls._event_owned_media_file(run_context, resolved_path) != owned_file
            ):
                dropped_count += 1
                continue
            media_bytes = await asyncio.to_thread(
                media_store.read_owned_file,
                resolved_path,
            )
            if media_bytes is None:
                dropped_count += 1
                continue
            sanitized.append(cls._local_image_data_url(resolved_path, media_bytes))

        if dropped_count > 0:
            logger.debug(
                "Dropped %d invalid image_urls entries in handoff image inputs.",
                dropped_count,
            )
        return normalize_and_dedupe_strings(sanitized)

    @classmethod
    def _moderation_config(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
    ) -> dict | None:
        event = getattr(run_context.context, "event", None)
        runtime = getattr(run_context.context, "context", None)
        get_config = getattr(runtime, "get_config", None)
        if event is None or not callable(get_config):
            return None
        try:
            profile = get_config(umo=getattr(event, "unified_msg_origin", None))
        except TypeError:
            return None
        return profile if isinstance(profile, dict) else None

    @classmethod
    async def _moderate_result(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
        result: T.Any,
    ) -> T.Any:
        """Drop unsafe text parts from a tool result before the model sees it."""
        if not isinstance(result, CallToolResult):
            return result
        moderator = get_content_moderator(cls._moderation_config(run_context))
        if moderator is None or not moderator.enabled:
            return result
        content = getattr(result, "content", None)
        if not isinstance(content, list):
            return result
        kept: list[T.Any] = []
        removed = 0
        for part in content:
            if isinstance(part, TextContent):
                verdict = await moderator.check_text(
                    str(getattr(part, "text", "")),
                )
                if verdict.blocked:
                    removed += 1
                    logger.info(
                        "Content safety removed a tool result part: %s",
                        verdict.reason,
                    )
                    continue
            kept.append(part)
        if removed == 0:
            return result
        kept.append(
            TextContent(
                type="text",
                text=TOOL_RESULT_REMOVED_NOTICE.format(count=removed),
            )
        )
        model_copy = getattr(result, "model_copy", None)
        if callable(model_copy):
            return model_copy(update={"content": kept})
        return replace(result, content=kept)

    @classmethod
    async def _moderated_results(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
        results,
    ):
        async for r in results:
            yield await cls._moderate_result(run_context, r)

    @classmethod
    async def execute(cls, tool, run_context, **tool_args):
        """执行函数调用。

        Args:
            event (AstrMessageEvent): 事件对象, 当 origin 为 local 时必须提供。
            **kwargs: 函数调用的参数。

        Returns:
            AsyncGenerator[None | CallToolResult, None]

        """
        if permission_error := await cls._authorize_execution(tool, run_context):
            yield CallToolResult(
                content=[TextContent(type="text", text=permission_error)]
            )
            return

        if blocked := cls._loop_policy_error(tool, run_context):
            yield CallToolResult(content=[TextContent(type="text", text=blocked)])
            return

        if isinstance(tool, HandoffTool):
            is_bg = tool_args.pop("background_task", False)
            tool_args.pop("image_urls_prepared", None)
            if is_bg:
                async with aclosing(
                    cls._execute_handoff_background(tool, run_context, **tool_args)
                ) as results:
                    async for r in cls._moderated_results(run_context, results):
                        yield r
                return
            async with aclosing(
                cls._execute_handoff(tool, run_context, **tool_args)
            ) as results:
                async for r in cls._moderated_results(run_context, results):
                    yield r
            return

        elif isinstance(tool, MCPTool):
            async with aclosing(
                cls._execute_mcp(tool, run_context, **tool_args)
            ) as results:
                async for r in cls._moderated_results(run_context, results):
                    yield r
            return

        elif tool.is_background_task:
            event = run_context.context.event
            registry = run_context.context.context.active_event_registry
            if registry.get_background_stop_signal(event).is_set():
                return
            task_id = uuid.uuid4().hex
            # The SDK may reuse the run context before the background task starts.
            run_context = copy(run_context)

            async def _run_in_background() -> None:
                try:
                    await cls._execute_background(
                        tool=tool,
                        run_context=run_context,
                        task_id=task_id,
                        **tool_args,
                    )
                except Exception as e:  # noqa: BLE001
                    logger.error(
                        f"Background task {task_id} failed: {e!s}",
                        exc_info=True,
                    )

            task = create_tracked_task(
                run_context.context.context.background_tasks,
                _run_in_background(),
                name=f"background_tool:{tool.name}",
            )
            registry.register_background_task(event, task)
            text_content = TextContent(
                type="text",
                text=f"Background task submitted. task_id={task_id}",
            )
            yield CallToolResult(content=[text_content])

            return
        else:
            async with aclosing(
                cls._execute_local(tool, run_context, **tool_args)
            ) as results:
                async for r in cls._moderated_results(run_context, results):
                    yield r
            return

    @classmethod
    def _get_runtime_computer_tools(
        cls,
        runtime: str,
        tool_mgr,
    ) -> dict[str, FunctionTool]:
        if runtime == "local":
            shell_tool = tool_mgr.get_builtin_tool(ExecuteShellTool)
            session_tool = tool_mgr.get_builtin_tool(ShellSessionTool)
            python_tool = tool_mgr.get_builtin_tool(LocalPythonTool)
            read_tool = tool_mgr.get_builtin_tool(FileReadTool)
            write_tool = tool_mgr.get_builtin_tool(FileWriteTool)
            edit_tool = tool_mgr.get_builtin_tool(FileEditTool)
            grep_tool = tool_mgr.get_builtin_tool(GrepTool)
            return {
                shell_tool.name: shell_tool,
                session_tool.name: session_tool,
                python_tool.name: python_tool,
                read_tool.name: read_tool,
                write_tool.name: write_tool,
                edit_tool.name: edit_tool,
                grep_tool.name: grep_tool,
            }
        return {}

    @classmethod
    def _filter_handoff_tools_for_loop(
        cls, toolset: ToolSet, *, cfg, ctx, event
    ) -> ToolSet:
        """Keep handoff tools within the originating loop's assignments.

        A handoff runs inside the loop that started it, so it inherits that
        loop's own policy: the capability routes the profile assigned, the
        tools that belong to one loop only, and the read-only work loop.
        """
        btw_config = btw_config_for(cfg)
        if not is_btw_enabled(cfg):
            return toolset
        plugins = getattr(getattr(ctx, "catalogs", None), "plugins", None)
        loop_mode = loop_mode_of(event.get_extra("btw_loop"))
        read_only = work_loop_is_read_only(cfg, loop_mode)
        return ToolSet(
            [
                tool
                for tool in toolset.tools
                if tool_is_available_in_loop(
                    tool, btw_config=btw_config, loop_mode=loop_mode, plugins=plugins
                )
                and not tool_blocked_in_loop(
                    tool.name,
                    cls._required_actions(tool),
                    loop_mode=loop_mode,
                    work_loop_read_only=read_only,
                )
            ]
        )

    @classmethod
    def _filter_handoff_computer_tools(
        cls, toolset: ToolSet, *, cfg: dict, runtime: str
    ) -> ToolSet:
        """Keep handoffs inside the originating loop's computer boundary."""
        from astrbot.core.tool_catalog import COMPUTER_TOOL_ACTIONS, COMPUTER_TOOL_NAMES

        if not is_btw_enabled(cfg) or runtime != "none":
            return toolset
        return ToolSet(
            [
                tool
                for tool in toolset.tools
                if tool.name not in COMPUTER_TOOL_NAMES
                and not COMPUTER_TOOL_ACTIONS.intersection(cls._required_actions(tool))
            ]
        )

    @classmethod
    def _build_handoff_toolset(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
        tools: list[str | FunctionTool] | None,
    ) -> ToolSet | None:
        ctx = run_context.context.context
        event = run_context.context.event
        cfg = ctx.get_config(umo=event.unified_msg_origin)
        provider_settings = cfg.get("provider_settings", {})
        runtime = resolve_computer_runtime(
            cfg,
            event.get_extra("btw_loop"),
            str(provider_settings.get("computer_use_runtime", "none")),
        )

        # An explicitly empty handoff tool list needs no registry lookup.  In
        # particular, this keeps the handoff execution path independent from
        # an unrelated tool catalog when no tools are exposed to the subagent.
        if tools == []:
            return None

        tool_mgr = ctx.get_llm_tool_manager()
        runtime_computer_tools = cls._get_runtime_computer_tools(
            runtime,
            tool_mgr,
        )

        # Keep prompt semantics aligned with the main agent: tools=None means
        # "all tools", including runtime computer-use tools.
        if tools is None:
            toolset = ToolSet()
            handoff_names = {
                tool.name
                for tool in tool_mgr.func_list
                if isinstance(tool, HandoffTool)
            }
            for registered_tool in tool_mgr.get_full_tool_set():
                if registered_tool.name in handoff_names:
                    continue
                if registered_tool.active:
                    toolset.add_tool(registered_tool)
            for runtime_tool in runtime_computer_tools.values():
                toolset.add_tool(runtime_tool)
            toolset = cls._filter_handoff_computer_tools(
                toolset, cfg=cfg, runtime=runtime
            )
            toolset = cls._filter_handoff_tools_for_loop(
                toolset, cfg=cfg, ctx=ctx, event=event
            )
            return None if toolset.empty() else toolset

        toolset = ToolSet()
        available_tools = run_context.tools
        for tool_name_or_obj in tools:
            if isinstance(tool_name_or_obj, str):
                resolved_tool = (
                    available_tools.get_tool(tool_name_or_obj)
                    if available_tools
                    else None
                )
                if resolved_tool is not None and resolved_tool.active:
                    toolset.add_tool(resolved_tool)
                    continue
                registered_tool = tool_mgr.get_tool(tool_name_or_obj)
                if registered_tool and registered_tool.active:
                    toolset.add_tool(registered_tool)
                    continue
                runtime_tool = runtime_computer_tools.get(tool_name_or_obj)
                if runtime_tool:
                    toolset.add_tool(runtime_tool)
            elif isinstance(tool_name_or_obj, FunctionTool):
                toolset.add_tool(tool_name_or_obj)
        toolset = cls._filter_handoff_computer_tools(toolset, cfg=cfg, runtime=runtime)
        toolset = cls._filter_handoff_tools_for_loop(
            toolset, cfg=cfg, ctx=ctx, event=event
        )
        return None if toolset.empty() else toolset

    @classmethod
    async def _execute_handoff(
        cls,
        tool: HandoffTool,
        run_context: ContextWrapper[AstrAgentContext],
        *,
        image_urls_prepared: bool = False,
        **tool_args: T.Any,
    ):
        tool_args = dict(tool_args)
        input_ = tool_args.get("input")
        if image_urls_prepared:
            prepared_image_urls = tool_args.get("image_urls")
            if isinstance(prepared_image_urls, list):
                image_urls = prepared_image_urls
            else:
                logger.debug(
                    "Expected prepared handoff image_urls as list[str], got %s.",
                    type(prepared_image_urls).__name__,
                )
                image_urls = []
        else:
            image_urls = await cls._collect_handoff_image_urls(
                run_context,
                tool_args.get("image_urls"),
            )
        tool_args["image_urls"] = image_urls

        # Build handoff toolset from registered tools plus runtime computer tools.
        toolset = cls._build_handoff_toolset(run_context, tool.agent.tools)

        ctx = run_context.context.context
        event = run_context.context.event
        umo = event.unified_msg_origin

        # Use per-subagent provider override if configured; otherwise fall back
        # to the current/default provider resolution.
        prov_id = getattr(
            tool, "provider_id", None
        ) or await ctx.get_current_chat_provider_id(umo)

        # prepare begin dialogs
        contexts = None
        dialogs = tool.agent.begin_dialogs
        if dialogs:
            contexts = []
            for dialog in dialogs:
                try:
                    contexts.append(
                        dialog
                        if isinstance(dialog, Message)
                        else Message.model_validate(dialog)
                    )
                except Exception:
                    continue

        config = ctx.get_config(umo=umo)
        prov_settings: dict = config.get("provider_settings", {})
        agent_max_step = int(
            config.get("agent_runner", {})
            .get("config", {})
            .get("misc", {})
            .get("max_steps", 128)
        )
        from astrbot.core.streaming_override import resolve_streaming_response

        stream = await resolve_streaming_response(
            event,
            ctx.get_config(umo=umo),
            getattr(ctx, "preferences", None),
            default=bool(prov_settings.get("streaming_response", False)),
        )
        llm_resp = await ctx.tool_loop_agent(
            event=event,
            chat_provider_id=prov_id,
            prompt=input_,
            image_urls=image_urls,
            system_prompt=tool.agent.instructions,
            tools=toolset,
            contexts=contexts,
            max_steps=agent_max_step,
            tool_call_timeout=run_context.tool_call_timeout,
            stream=stream,
        )
        yield CallToolResult(
            content=[
                TextContent(
                    type="text",
                    text=llm_resp.completion_text or "",
                )
            ]
        )

    @classmethod
    async def _execute_handoff_background(
        cls,
        tool: HandoffTool,
        run_context: ContextWrapper[AstrAgentContext],
        **tool_args,
    ):
        """Execute a handoff as a background task.

        Immediately yields a success response with a task_id, then runs
        the subagent asynchronously.  When the subagent finishes, a
        ``CronMessageEvent`` is created so the main LLM can inform the
        user of the result – the same pattern used by
        ``_execute_background`` for regular background tasks.
        """
        event = run_context.context.event
        registry = run_context.context.context.active_event_registry
        if registry.get_background_stop_signal(event).is_set():
            return
        task_id = uuid.uuid4().hex
        # The SDK may reuse the run context before the background handoff starts.
        run_context = copy(run_context)

        async def _run_handoff_in_background() -> None:
            try:
                await cls._do_handoff_background(
                    tool=tool,
                    run_context=run_context,
                    task_id=task_id,
                    **tool_args,
                )
            except Exception as e:  # noqa: BLE001
                logger.error(
                    f"Background handoff {task_id} ({tool.name}) failed: {e!s}",
                    exc_info=True,
                )

        task = create_tracked_task(
            run_context.context.context.background_tasks,
            _run_handoff_in_background(),
            name=f"background_handoff:{tool.name}",
        )
        registry.register_background_task(event, task)

        text_content = TextContent(
            type="text",
            text=(
                f"Background task dedicated to subagent '{tool.agent.name}' submitted. task_id={task_id}. "
                f"The subagent '{tool.agent.name}' is working on the task on hehalf you. "
                f"You will be notified when it finishes."
            ),
        )
        yield CallToolResult(content=[text_content])

    @classmethod
    async def _do_handoff_background(
        cls,
        tool: HandoffTool,
        run_context: ContextWrapper[AstrAgentContext],
        task_id: str,
        **tool_args,
    ) -> None:
        """Run the subagent handoff and, on completion, wake the main agent."""
        result_text = ""
        is_error = False
        tool_args = dict(tool_args)
        tool_args.pop("image_urls_prepared", None)
        raw_image_urls = tool_args.get("image_urls")
        tool_args["image_urls"] = []
        try:
            tool_args["image_urls"] = await cls._collect_handoff_image_urls(
                run_context,
                raw_image_urls,
            )
            async for r in cls._execute_handoff(
                tool,
                run_context,
                image_urls_prepared=True,
                **tool_args,
            ):
                if isinstance(r, CallToolResult):
                    is_error = is_error or bool(getattr(r, "is_error", False))
                    for content in r.content:
                        if isinstance(content, TextContent):
                            result_text += content.text + "\n"
        except Exception as e:
            result_text = (
                "error: Background task execution failed, internal error: "
                f"{safe_error('', e)}"
            )

        event = run_context.context.event

        await cls._wake_main_agent_for_background_result(
            run_context=run_context,
            task_id=task_id,
            tool_name=tool.name,
            result_text=result_text,
            tool_args=cls._wake_tool_args(tool_args),
            is_error=is_error,
            note=(
                event.get_extra("background_note")
                or f"Background task for subagent '{tool.agent.name}' finished."
            ),
            summary_name=f"Dedicated to subagent `{tool.agent.name}`",
            extra_result_fields={"subagent_name": tool.agent.name},
        )

    @classmethod
    async def _execute_background(
        cls,
        tool: FunctionTool,
        run_context: ContextWrapper[AstrAgentContext],
        task_id: str,
        **tool_args,
    ) -> None:
        # run the tool
        result_text = ""
        is_error = False
        try:
            async for r in cls._execute_local(
                tool,
                run_context,
                tool_call_timeout=3600,
                allow_tool_task=False,
                **tool_args,
            ):
                # collect results, currently we just collect the text results
                if isinstance(r, CallToolResult):
                    is_error = is_error or bool(getattr(r, "is_error", False))
                    for content in r.content:
                        if isinstance(content, TextContent):
                            result_text += content.text + "\n"
        except Exception as e:
            result_text = (
                "error: Background task execution failed, internal error: "
                f"{safe_error('', e)}"
            )

        event = run_context.context.event

        await cls._wake_main_agent_for_background_result(
            run_context=run_context,
            task_id=task_id,
            tool_name=tool.name,
            result_text=result_text,
            tool_args=tool_args,
            is_error=is_error,
            note=(
                event.get_extra("background_note")
                or f"Background task {tool.name} finished."
            ),
            summary_name=tool.name,
        )

    @classmethod
    async def _wake_main_agent_for_background_result(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
        *,
        task_id: str,
        tool_name: str,
        result_text: str,
        tool_args: dict[str, T.Any],
        note: str,
        summary_name: str,
        is_error: bool = False,
        extra_result_fields: dict[str, T.Any] | None = None,
        image_urls: Sequence[str] | None = None,
    ) -> None:
        # Lazy import: astr_main_agent imports this executor at module scope.
        from astrbot.core.astr_agent_runtime.main_agent.builder import (
            build_main_agent,
            local_agent_runtime_from_profile,
        )
        from astrbot.core.astr_agent_runtime.main_agent.request import (
            _get_session_conv,
        )

        event = run_context.context.event
        ctx = run_context.context.context
        stop_signal = ctx.active_event_registry.get_background_stop_signal(event)
        if stop_signal.is_set():
            return

        if not result_text.strip():
            result_text = (
                "error: The tool failed without returning any content."
                if is_error
                else "The tool returned no content."
            )
        task_result = {
            "task_id": task_id,
            "tool_name": tool_name,
            "result": result_text,
            "tool_args": tool_args,
        }
        if extra_result_fields:
            task_result.update(extra_result_fields)
        extras = {
            "background_task_result": task_result,
            "_background_stop_signal": stop_signal,
        }

        session = MessageSession.from_str(event.unified_msg_origin)
        get_group_id = getattr(event, "get_group_id", None)
        cron_origin = isinstance(event, CronMessageEvent) and (
            event.source == "cron" or bool(getattr(event, "cron_origin", False))
        )
        cron_event = CronMessageEvent(
            context=ctx,
            session=session,
            message=note,
            extras=extras,
            message_type=session.message_type,
            targetless=getattr(event, "targetless", False) is True,
            source="background_task",
            group_id=str(get_group_id() or "") if callable(get_group_id) else "",
            cron_origin=cron_origin,
        )
        with trace_execution(cron_event.trace):
            cron_event.platform_member_role = getattr(
                event, "platform_member_role", "unknown"
            )
            cron_event.platform_role_source = getattr(
                event, "platform_role_source", "none"
            )
            cron_event.platform_role_expires_at = getattr(
                event, "platform_role_expires_at", None
            )
            cron_event.subject = getattr(event, "subject", None)
            cron_event.resource = getattr(event, "resource", None)
            auth_context = getattr(event, "auth_context", None)
            if auth_context is not None:
                # A background notification is a new event/run.  Do not carry a
                # consumed WebChat proof (or its raw token) into the later agent
                # invocation; otherwise the per-run cache becomes unbounded by
                # the lifetime of the original AuthContext object.
                metadata = {
                    key: value
                    for key, value in auth_context.metadata.items()
                    if key
                    not in {"webchat_step_up_tokens", "_webchat_step_up_consumed"}
                }
                cron_event.auth_context = replace(
                    auth_context,
                    request_id=str(uuid.uuid4()),
                    step_up_token=None,
                    metadata=metadata,
                )
            cfg = ctx.get_config(umo=event.unified_msg_origin) or {}
            enabled_plugins_name = cfg.get("plugin_set", ["*"])
            cron_event.plugins_name = (
                None if enabled_plugins_name == ["*"] else enabled_plugins_name
            )
            from astrbot.core.streaming_override import resolve_streaming_response

            config, max_agent_step = local_agent_runtime_from_profile(
                cfg,
                tool_call_timeout=run_context.tool_call_timeout,
                streaming_response=await resolve_streaming_response(
                    cron_event,
                    cfg,
                    getattr(ctx, "preferences", None),
                ),
            )

            req = ProviderRequest()
            req.image_urls = list(image_urls) if image_urls else []
            conv = await _get_session_conv(event=cron_event, plugin_context=ctx)
            if stop_signal.is_set():
                return
            req.conversation = conv
            req.contexts = load_sanitized_history(conv.history)

            bg = json.dumps(extras["background_task_result"], ensure_ascii=False)
            req.system_prompt += interpolate_placeholders(
                BACKGROUND_TASK_RESULT_WOKE_SYSTEM_PROMPT,
                {"background_task_result": bg},
            )
            req.prompt = (
                "Proceed according to your system instructions. "
                "Output using same language as previous conversation. "
                "You can use `send_message_to_user` to send images, files, and other generated artifacts. "
                "Only messages sent through `send_message_to_user` are delivered to the user. "
                "Use it for all user-facing messages, including any necessary summary. "
                'When finished, respond only with "Task complete".'
            )
            if not req.func_tool:
                req.func_tool = ToolSet()
            req.func_tool.add_tool(
                ctx.get_llm_tool_manager().get_builtin_tool(SendMessageToUserTool)
            )

            result = await build_main_agent(
                event=cron_event, plugin_context=ctx, config=config, req=req
            )
            if stop_signal.is_set():
                return
            if not result:
                logger.error(
                    f"Failed to build main agent for background task {tool_name}."
                )
                return

            runner = result.agent_runner
            async for _ in runner.step_until_done(max_agent_step):
                # agent will send message to user via using tools
                pass
            llm_resp = runner.get_final_llm_resp()
            task_meta = extras.get("background_task_result", {})
            summary_note = (
                f"[BackgroundTask] {summary_name} "
                f"(task_id={task_meta.get('task_id', task_id)}) finished. "
                f"Result: {task_meta.get('result') or result_text or 'no content'}"
            )
            if llm_resp and llm_resp.completion_text:
                summary_note += f"I finished the task, here is the result: {llm_resp.completion_text}"
            await persist_agent_history(
                ctx.conversation_manager,
                event=cron_event,
                req=req,
                summary_note=summary_note,
                assistant_history_committer=getattr(
                    ctx, "assistant_history_committer", None
                ),
            )
            if not llm_resp:
                logger.warning("background task agent got no response")
                return
            # Set once anything reaches this session, e.g. via send_message_to_user.
            if not cron_event._has_send_oper:
                logger.warning(
                    f"Background task {tool_name} (task_id={task_id}) finished, but "
                    "nothing was sent to the user. The result was only saved to the "
                    "conversation history."
                )

    @classmethod
    async def _normalize_local_output(
        cls,
        resp: T.Any,
        run_context: ContextWrapper[AstrAgentContext],
    ) -> CallToolResult | None:
        """Normalize one local tool output; ``None`` means it was sent already."""
        if isinstance(resp, CallToolResult):
            return resp
        if resp is not None:
            return CallToolResult(content=[TextContent(type="text", text=str(resp))])
        # Tools may send a direct message and return ``None``.  If they did not
        # produce a direct result either, still emit a deterministic tool result
        # so the model loop cannot stall on an empty assistant turn.
        event = run_context.context.event
        if res := event.get_result():
            if res.chain:
                try:
                    await event.send(
                        MessageChain(chain=res.chain, type="tool_direct_result")
                    )
                    return None
                except Exception as e:
                    logger.error("Tool direct send failed: %s", safe_error("", e))
        return CallToolResult(
            content=[TextContent(type="text", text="工具没有返回内容")]
        )

    @classmethod
    def _tool_task_report(
        cls,
        task_run_context: ContextWrapper[AstrAgentContext],
        tool_args: dict[str, T.Any],
    ) -> T.Callable[[ToolTask, CallToolResult], T.Awaitable[None]]:
        """Build the callback that reports an unclaimed tool task result."""

        async def _report(entry: ToolTask, result: CallToolResult) -> None:
            text_parts: list[str] = []
            image_urls: list[str] = []
            for content in result.content:
                if isinstance(content, TextContent):
                    text_parts.append(content.text)
                    continue
                if isinstance(content, ImageContent):
                    data = getattr(content, "data", None)
                    if isinstance(data, str) and data:
                        image_urls.append(f"base64://{data}")
                        text_parts.append("The tool returned an image.")
                    else:
                        text_parts.append(
                            "The tool returned image content without image data."
                        )
                    continue
                text_parts.append(
                    "The tool returned content that is not supported in this report."
                )
            await cls._wake_main_agent_for_background_result(
                task_run_context,
                task_id=entry.id,
                tool_name=entry.tool_name,
                result_text="\n".join(part for part in text_parts if part),
                tool_args=tool_args,
                note=f"Tool `{entry.tool_name}` task {entry.id} finished.",
                summary_name=f"Tool `{entry.tool_name}` task",
                is_error=bool(getattr(result, "is_error", False)),
                extra_result_fields={"tool_task_id": entry.id},
                image_urls=image_urls,
            )

        return _report

    @classmethod
    def _hand_over_local_tool_task(
        cls,
        tool: FunctionTool,
        run_context: ContextWrapper[AstrAgentContext],
        *,
        timeout: float,
        started_at: float,
        driver: asyncio.Task[None],
        outputs: list[CallToolResult | None],
        delivered: int,
        tool_args: dict[str, T.Any],
        entry_holder: list[ToolTask | None] | None = None,
    ) -> str | None:
        """Register a timed-out local tool call as a chat-scoped tool task.

        Args:
            tool: The tool that outlived its call timeout.
            run_context: Agent context of the turn that started it.
            timeout: The tool call timeout it outlived, in seconds.
            started_at: When the call started (epoch seconds).
            driver: Task still consuming the tool's outputs into ``outputs``.
            outputs: The results produced so far.
            delivered: How many of ``outputs`` the model already received.
            tool_args: Arguments the tool was called with.

        Returns:
            The reminder text for the model, or None when the task could not be
            registered and the call must still report its timeout error.
        """
        event = run_context.context.event
        registry = getattr(
            getattr(run_context.context, "context", None),
            "active_event_registry",
            None,
        )
        if registry is not None and registry.get_background_stop_signal(event).is_set():
            return None
        get_sender_id = getattr(event, "get_sender_id", None)
        sender_id = str(get_sender_id() or "") if callable(get_sender_id) else ""
        background_tasks = getattr(
            getattr(run_context.context, "context", None),
            "background_tasks",
            None,
        )
        entry = register_tool_task(
            tool_name=tool.name,
            umo=event.unified_msg_origin,
            started_at=started_at,
            task=driver,
            outputs=outputs,
            delivered=delivered,
            sender_id=sender_id,
            required_actions=tool_required_actions(tool),
            on_unclaimed=cls._tool_task_report(copy(run_context), dict(tool_args)),
            background_tasks=background_tasks
            if isinstance(background_tasks, set)
            else None,
            event=event,
            active_event_registry=registry,
        )
        if entry is None:
            return None
        if entry_holder is not None:
            entry_holder[0] = entry
        return timeout_reminder(entry, timeout)

    @staticmethod
    def _resolve_local_callable(tool: FunctionTool) -> tuple[T.Any, str]:
        """Return the callable and method name used to execute a local tool."""
        is_override_call = any(
            "call" in ty.__dict__ and ty.__dict__["call"] is not FunctionTool.call
            for ty in type(tool).mro()
        )
        if not tool.handler and not hasattr(tool, "run") and not is_override_call:
            raise ValueError("Tool must have a valid handler or override 'run' method.")
        stream_override = getattr(tool, "iter_call", None)
        if callable(stream_override):
            return stream_override, "call"
        if tool.handler:
            return tool.handler, "decorator_handler"
        if is_override_call:
            return tool.call, "call"
        if hasattr(tool, "run"):
            return getattr(tool, "run"), "run"
        raise ValueError("Tool must have a valid handler or override 'run' method.")

    @staticmethod
    async def _forward_local_tool_view(
        event: T.Any,
        tool: FunctionTool,
        awaitable: T.Any,
        output: T.Any,
    ) -> T.Any:
        """Send a view returned by a local tool and keep its text result.

        Args:
            event: Event that owns the tool call.
            tool: Tool declaration carrying the owning plugin module.
            awaitable: Resolved callable, used when the tool has no module path.
            output: Raw tool output.

        Returns:
            The original output, or the fallback text of an emitted view.

        Raises:
            ValueError: If a tool tries to update an existing UI action.
        """
        if not isinstance(output, ViewResult):
            return output
        if output.name is None:
            raise ValueError("Tools must create named views, not update a UI action.")
        await emit_view(
            event,
            tool.handler_module_path
            or getattr(awaitable, "func", awaitable).__module__,
            output,
        )
        return output.text

    @classmethod
    async def _execute_local(
        cls,
        tool: FunctionTool,
        run_context: ContextWrapper[AstrAgentContext],
        *,
        tool_call_timeout: int | None = None,
        allow_tool_task: bool = True,
        **tool_args,
    ):
        event = run_context.context.event
        if not event:
            raise ValueError("Event must be provided for local function tools.")

        awaitable, method_name = cls._resolve_local_callable(tool)

        effective_timeout = tool_call_timeout or run_context.tool_call_timeout
        if (
            type(tool) is DelegateCodingTaskTool
            and getattr(awaitable, "__func__", None) is DelegateCodingTaskTool.call
        ):
            # This built-in enforces both limits on one deadline. A competing
            # wait_for would turn a timeout into cancellation during cleanup.
            if tool_call_timeout is not None:
                run_context = copy(run_context)
                run_context.tool_call_timeout = min(
                    tool_call_timeout, run_context.tool_call_timeout
                )
            effective_timeout = None
        elif isinstance(tool, ShellSessionTool) and tool_args.get("action") in {
            "poll",
            "write",
            "write_line",
            "interrupt",
        }:
            yield_time_ms = tool_args.get("yield_time_ms", 5_000)
            if isinstance(yield_time_ms, int) and 0 <= yield_time_ms <= 300_000:
                effective_timeout = max(effective_timeout, yield_time_ms / 1000 + 5)

        wrapper = call_local_llm_tool(
            context=run_context,
            handler=awaitable,
            method_name=method_name,
            **tool_args,
        )
        plugin_id = plugin_id_for_callback(
            awaitable,
            tool.handler_module_path,
            getattr(
                getattr(
                    getattr(run_context.context, "context", None),
                    "catalogs",
                    None,
                ),
                "plugins",
                None,
            ),
        )
        started_at = time.time()
        # The tool runs in its own task so that a timeout can hand it over
        # instead of cancelling it: an agent that offers `astrbot_tool_task`
        # keeps the work running and decides through that tool what to do.
        outputs: list[CallToolResult | None] = []
        wake = asyncio.Event()
        request_next = asyncio.Event()
        failure: list[BaseException] = []
        handed_over = False
        entry_holder: list[ToolTask | None] = [None]

        async def _drive() -> None:
            try:
                with plugin_scope(plugin_id):
                    async with aclosing(wrapper):
                        while True:
                            if not handed_over:
                                await request_next.wait()
                                request_next.clear()
                            try:
                                resp = await anext(wrapper)
                            except StopAsyncIteration:
                                break
                            resp = await cls._forward_local_tool_view(
                                event, tool, awaitable, resp
                            )
                            outputs.append(
                                await cls._normalize_local_output(resp, run_context)
                            )
                            if handed_over and (entry := entry_holder[0]) is not None:
                                trim_pending_outputs(entry)
                            wake.set()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failure.append(exc)
                if handed_over:
                    raise
            finally:
                wake.set()

        runtime_context = getattr(run_context.context, "context", None)
        background_tasks = getattr(runtime_context, "background_tasks", None)
        if not isinstance(background_tasks, set):
            background_tasks = set()
        active_event_registry = getattr(runtime_context, "active_event_registry", None)
        with plugin_scope(plugin_id):
            driver = create_tracked_task(
                background_tasks,
                _drive(),
                name=f"local_tool:{tool.name}",
            )
        # Register the driver from the start, so /stop can cancel a tool call
        # even before it is handed over or while the caller is being cancelled.
        if active_event_registry is not None and callable(
            getattr(active_event_registry, "register_background_task", None)
        ):
            active_event_registry.register_background_task(event, driver)
        delivered = 0
        try:
            while True:
                if delivered < len(outputs):
                    output = outputs[delivered]
                    delivered += 1
                    if output is not None:
                        yield output
                    continue
                if delivered:
                    # Release outputs the model already consumed.
                    outputs.clear()
                    delivered = 0
                if driver.done():
                    if failure:
                        raise failure.pop(0)
                    if driver.cancelled():
                        raise asyncio.CancelledError
                    driver_error = driver.exception()
                    if driver_error is not None:
                        raise driver_error
                    break
                wake.clear()
                request_next.set()
                try:
                    await asyncio.wait_for(wake.wait(), timeout=effective_timeout)
                except TimeoutError:
                    if (
                        effective_timeout is None
                        or delivered < len(outputs)
                        or driver.done()
                    ):
                        continue
                    reminder = None
                    if allow_tool_task and getattr(run_context, "tool_tasks", False):
                        reminder = cls._hand_over_local_tool_task(
                            tool,
                            run_context,
                            timeout=float(effective_timeout),
                            started_at=started_at,
                            driver=driver,
                            outputs=outputs,
                            delivered=delivered,
                            tool_args=dict(tool_args),
                            entry_holder=entry_holder,
                        )
                    if reminder is None:
                        raise Exception(
                            f"tool {tool.name} execution timeout after "
                            f"{effective_timeout} seconds."
                        ) from None
                    # Mark the handover and release the driver before yielding
                    # the reminder, so the task continues after this call returns.
                    handed_over = True
                    request_next.set()
                    wake.set()
                    yield CallToolResult(
                        content=[TextContent(type="text", text=reminder)]
                    )
                    return
        finally:
            # A driver that was not handed over as a task must not outlive the
            # call, including when the caller is cancelled while it waits.
            if not handed_over and not driver.done():
                driver.cancel()
                with suppress(asyncio.CancelledError):
                    await driver
            if not handed_over and failure:
                raise failure.pop(0)

    @classmethod
    async def _execute_mcp(
        cls,
        tool: FunctionTool,
        run_context: ContextWrapper[AstrAgentContext],
        **tool_args,
    ):
        res = await tool.call(run_context, **tool_args)
        if not res:
            return
        yield res


async def call_local_llm_tool(
    context: ContextWrapper[AstrAgentContext],
    handler: T.Callable[..., T.Any],
    method_name: str,
    *args,
    **kwargs,
) -> T.AsyncGenerator[T.Any]:
    """执行本地 LLM 工具的处理函数并处理其返回结果"""
    ready_to_call = None  # 一个协程或者异步生成器

    event = context.context.event

    try:
        if method_name == "run" or method_name == "decorator_handler":
            ready_to_call = handler(event, *args, **kwargs)
        elif method_name == "call":
            ready_to_call = handler(context, *args, **kwargs)
        else:
            raise ValueError(f"未知的方法名: {method_name}")
    except ValueError as e:
        raise Exception(f"Tool execution ValueError: {safe_error('', e)}") from e
    except TypeError as e:
        # 获取函数的签名（包括类型），除了第一个 event/context 参数。
        try:
            sig = inspect.signature(handler)
            params = list(sig.parameters.values())
            # 跳过第一个参数（event 或 context）
            if params:
                params = params[1:]

            param_strs = []
            for param in params:
                param_str = param.name
                if param.annotation != inspect.Parameter.empty:
                    # 获取类型注解的字符串表示
                    if isinstance(param.annotation, type):
                        type_str = param.annotation.__name__
                    else:
                        type_str = str(param.annotation)
                    param_str += f": {type_str}"
                if param.default != inspect.Parameter.empty:
                    param_str += f" = {param.default!r}"
                param_strs.append(param_str)

            handler_param_str = (
                ", ".join(param_strs) if param_strs else "(no additional parameters)"
            )
        except Exception:
            handler_param_str = "(unable to inspect signature)"

        raise Exception(
            f"Tool handler parameter mismatch, please check the handler definition. Handler parameters: {handler_param_str}"
        ) from e
    except Exception as e:
        raise Exception(f"Tool execution error: {safe_error('', e)}") from e

    if ready_to_call is None:
        return

    if isinstance(ready_to_call, AsyncGeneratorABC):
        _has_yielded = False
        try:
            async with aclosing(iterate_in_task(ready_to_call)) as results:
                async for ret in results:
                    # 这里逐步执行异步生成器, 对于每个 yield 返回的 ret, 执行下面的代码
                    # 返回值只能是 MessageEventResult 或者 None（无返回值）
                    _has_yielded = True
                    if isinstance(ret, MessageEventResult):
                        # 如果返回值是 MessageEventResult, 设置结果并继续
                        event.set_result(ret)
                        yield
                    else:
                        # 如果返回值是 None, 则不设置结果并继续
                        # 继续执行后续阶段
                        yield ret
            if not _has_yielded:
                # 如果这个异步生成器没有执行到 yield 分支
                yield
        except Exception as e:
            logger.error("Previous Error: %s", safe_error("", e), exc_info=True)
            raise Exception(f"Tool execution error: {safe_error('', e)}") from e
    elif inspect.iscoroutine(ready_to_call):
        # 如果只是一个协程, 直接执行
        try:
            ret = await ready_to_call
        except Exception as e:
            raise Exception(f"Tool execution error: {safe_error('', e)}") from e
        if isinstance(ret, MessageEventResult):
            event.set_result(ret)
            yield
        else:
            yield ret
