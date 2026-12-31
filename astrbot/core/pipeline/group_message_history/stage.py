"""Core persistence stage for inbound group message history."""

from astrbot.core.platform.astr_message_event import AstrMessageEvent

from ..context import PipelineContext
from ..stage import Stage
from ..turn_router import is_passthrough_notice_event


class GroupMessageHistoryStage(Stage):
    """Persist enabled group history before any plugin handles the event."""

    async def initialize(self, ctx: PipelineContext) -> None:
        self.execution_context = ctx.execution_context

    async def process(self, event: AstrMessageEvent) -> None:
        if is_passthrough_notice_event(event):
            return
        await self.execution_context.persist_inbound_group_message(event)
