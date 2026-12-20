from collections.abc import AsyncGenerator

from astrbot import logger
from astrbot.core.agent.run_state import mark_work_run_failed
from astrbot.core.config.agent_runner import normalize_agent_runner_for_load
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.star.session_llm_manager import SessionServiceManager
from astrbot.core.utils.error_redaction import safe_error

from ...context import PipelineContext
from ...stage import Stage
from .agent_sub_stages.internal import InternalAgentSubStage


class AgentRequestSubStage(Stage):
    async def initialize(self, ctx: PipelineContext) -> None:
        self.ctx = ctx
        self.config = ctx.astrbot_config
        if ctx.preferences is None:
            raise RuntimeError("AgentRequestSubStage requires shared preferences")
        self.session_services = SessionServiceManager(ctx.preferences)

        agent_runner = normalize_agent_runner_for_load(self.config.get("agent_runner"))
        self.config["agent_runner"] = agent_runner
        agent_runner_type = agent_runner["runner_type"]
        if agent_runner_type == "local":
            self.agent_sub_stage = InternalAgentSubStage()
        else:
            from .agent_sub_stages.third_party import ThirdPartyAgentSubStage

            self.agent_sub_stage = ThirdPartyAgentSubStage()
        await self.agent_sub_stage.initialize(ctx)

    async def process(self, event: AstrMessageEvent) -> AsyncGenerator[None]:
        if not self.ctx.astrbot_config["provider_settings"]["enable"]:
            logger.debug(
                "This pipeline does not enable AI capability, skip processing."
            )
            # A work run that is turned away here never reaches an Agent, so the
            # generator ends without running anything.  Record that as a failure
            # rather than letting it read as a completed task.
            mark_work_run_failed(event)
            return

        if not await self.session_services.should_process_llm_request(event):
            logger.debug(
                "Built-in LLM is disabled for this event by a session or sender overlay; skipping processing."
            )
            mark_work_run_failed(event)
            return

        agent_config = self.config.get("agent_runner", {})
        runner_type = agent_config.get("runner_type", "local")
        trace = getattr(event, "trace", None)
        if trace is not None:
            trace.record(
                "agent_start",
                kind="agent",
                status="running",
                runner_type=runner_type,
            )
        try:
            async for resp in self.agent_sub_stage.process(event):
                yield resp
        except BaseException as exc:
            if trace is not None:
                trace.record(
                    "agent_end",
                    kind="agent",
                    status="error",
                    error=safe_error("", exc),
                    runner_type=runner_type,
                )
            raise
        else:
            if trace is not None:
                trace.record(
                    "agent_end",
                    kind="agent",
                    status="success",
                    runner_type=runner_type,
                )
