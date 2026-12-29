"""Explicit submission of free-text tasks to the BTW work loop."""

from astrbot.api.event import AstrMessageEvent

from .reply import reply_i18n


class WorkCommands:
    """The built-in work-loop command surface."""

    def __init__(self, context) -> None:
        self.context = context

    async def handle(self, event: AstrMessageEvent, task: str = "") -> None:
        """Query status for empty input or ``status``, otherwise submit a task."""
        stripped = (task or "").strip()
        if not stripped or stripped.lower() == "status":
            await self.status(event)
            return
        await self.submit(event, stripped)

    async def status(self, event: AstrMessageEvent) -> None:
        """Show the latest task for the command's profile and message origin."""
        from astrbot.api import btw_enabled

        profile = self.context.config.get(umo=event.unified_msg_origin)
        latest = None
        if btw_enabled(profile):
            from astrbot.api import btw_work_latest_snapshot

            config_id = getattr(getattr(event, "resource", None), "config_id", "") or ""
            latest = await btw_work_latest_snapshot(config_id, event.unified_msg_origin)
        if latest is None:
            await reply_i18n(self.context, event, "work.status.none")
            return
        delegation = latest.delegation
        if delegation is not None and latest.status.value == "running":
            await reply_i18n(
                self.context,
                event,
                "work.status.progress",
                task=latest.request,
                agent=delegation.agent_name or delegation.agent_id,
                action=delegation.latest_action,
                tools=delegation.tool_call_count,
                events=delegation.event_count,
            )
            return
        await reply_i18n(
            self.context,
            event,
            f"work.status.{latest.status}",
            task=latest.request,
        )

    async def submit(self, event: AstrMessageEvent, task: str) -> None:
        """Continue the admitted command event through the work loop."""
        from astrbot.api import btw_work_loop_enabled

        config = self.context.config.get(umo=event.unified_msg_origin)
        if not btw_work_loop_enabled(config):
            await reply_i18n(self.context, event, "work.disabled")
            return
        event.message_str = task
        event.set_extra("should_run_command", False)
        event.set_extra("should_run_llm", True)
        event.set_extra("btw_force_work", True)
        event.set_extra("btw_loop", "work")
