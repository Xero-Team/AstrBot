"""Knowledge-base retrieval wiring for the main agent."""

import importlib
from typing import TYPE_CHECKING, Any

from astrbot import logger
from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.message import TextPart
from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from . import config

if TYPE_CHECKING:
    from astrbot.core.execution_context import CoreExecutionContext


async def retrieve_knowledge_base(*args: Any, **kwargs: Any) -> str | None:
    """Load the knowledge-base helper lazily to keep agent imports acyclic."""
    module = importlib.import_module(
        "astrbot.core.astr_agent_runtime.tools.knowledge_base_tools"
    )
    retrieve = getattr(module, "retrieve_knowledge_base")
    return await retrieve(*args, **kwargs)


async def _apply_kb(
    event: AstrMessageEvent,
    req: ProviderRequest,
    plugin_context: CoreExecutionContext,
    config: config.MainAgentBuildConfig,
) -> None:
    if not config.kb_agentic_mode:
        if isinstance(event, CronMessageEvent) and event.source == "cron":
            return
        if req.prompt is None or not req.prompt.strip():
            return
        try:
            kb_result = await retrieve_knowledge_base(
                query=req.prompt,
                umo=event.unified_msg_origin,
                context=plugin_context,
            )
            if not kb_result:
                return
            req.extra_user_content_parts.append(
                TextPart(
                    text=f"[Related Knowledge Base Results]:\n{kb_result}",
                ).mark_as_temp()
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Error occurred while retrieving knowledge base: %s", exc)
