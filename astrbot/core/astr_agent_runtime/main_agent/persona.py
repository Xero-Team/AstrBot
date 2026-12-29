"""Persona and safety instructions applied to the request."""

import copy
from typing import TYPE_CHECKING

from astrbot import logger
from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.loop_policy import (
    btw_config as btw_config_for,
)
from astrbot.core.agent.loop_policy import (
    is_btw_enabled,
    loop_mode_of,
    normalize_computer_use_runtime,
    route_is_available_in_loop,
)
from astrbot.core.astr_main_agent_resources import (
    CHATUI_SPECIAL_DEFAULT_PROMPT,
    LLM_SAFETY_MODE_SYSTEM_PROMPT,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.prompt_error_reply import (
    extract_prompt_custom_error_message_from_prompt,
    set_prompt_custom_error_message_on_event,
)
from astrbot.core.prompt_models import PromptSpec
from astrbot.core.skills._skill_snapshot import (
    PROMPT_TOOLS_EXTRA_KEY,
    SKILL_SNAPSHOT_EXTRA_KEY,
    SkillSnapshot,
    freeze_skill_snapshot,
)
from astrbot.core.skills.skill_manager import (
    SkillInfo,
    SkillManager,
    build_skills_prompt,
)

from . import config, plugins, workspace

if TYPE_CHECKING:
    from astrbot.core.execution_context import CoreExecutionContext


def _get_context_runtime_attr(plugin_context: CoreExecutionContext, name: str):
    return getattr(plugin_context, "__dict__", {}).get(name)


async def _inject_memory_context(
    req: ProviderRequest,
    event: AstrMessageEvent,
    memory_manager,
) -> None:
    if memory_manager is not None:
        try:
            await memory_manager.inject_context(
                req=req,
                event=event,
                query=req.prompt,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to inject memory context: %s", exc)


def _append_skills_prompt(
    req: ProviderRequest,
    cfg: dict,
    prompt: PromptSpec | None,
    event: AstrMessageEvent,
    plugin_context: CoreExecutionContext,
) -> SkillSnapshot:
    runtime = normalize_computer_use_runtime(cfg.get("computer_use_runtime", "none"))
    profile = plugin_context.get_config(umo=event.unified_msg_origin)
    btw_config = btw_config_for(profile)
    btw_enabled = is_btw_enabled(profile)
    loop_mode = loop_mode_of(event.get_extra("btw_loop"))
    skills: list[SkillInfo] = []
    skill_manager: SkillManager | None = None
    try:
        skill_manager = plugin_context.skill_manager or SkillManager(
            builtin_skill_catalog=plugin_context.catalogs.builtin_skills,
        )
        skills = plugins._filter_skills_for_current_config(
            skill_manager.list_skills(active_only=True),
            profile,
            plugin_context.catalogs.plugins,
        )
    except Exception:
        logger.exception("Failed to list skills while preparing LLM request.")
    if btw_enabled:
        skills = [
            skill
            for skill in skills
            if route_is_available_in_loop(
                btw_config.get("skill_routes"),
                route_key="skill_name",
                route_id=skill.name,
                loop_mode=loop_mode,
            )
        ]
    workspace_skills = (
        skill_manager.list_workspace_skills(
            workspace._get_workspace_path_for_umo(event.unified_msg_origin)
        )
        if skill_manager
        and runtime == "local"
        and (not btw_enabled or loop_mode == "work")
        else []
    )
    if prompt and prompt.get("skills") is not None:
        if not prompt["skills"]:
            skills = []
        else:
            allowed = set(prompt["skills"])
            skills = [skill for skill in skills if skill.name in allowed]
    if workspace_skills and (not prompt or prompt.get("skills") != []):
        skills_by_name = {skill.name: skill for skill in skills}
        for skill in workspace_skills:
            skills_by_name[skill.name] = skill
        skills = [skills_by_name[name] for name in sorted(skills_by_name)]
    snapshot = freeze_skill_snapshot(skills, runtime=runtime)
    event.set_extra(SKILL_SNAPSHOT_EXTRA_KEY, snapshot)
    event.set_extra(
        PROMPT_TOOLS_EXTRA_KEY,
        None if not prompt else prompt.get("tools"),
    )
    if not snapshot.skills:
        return snapshot
    req.system_prompt += (
        f"\n{build_skills_prompt(_skill_infos_from_snapshot(snapshot))}\n"
    )
    if runtime == "none":
        req.system_prompt += (
            "User has not enabled the Computer Use feature. "
            "You cannot execute Shell or Python. "
            "You can still read Skill manuals with `read_skill`. "
            "If you need Shell or Python, ask the user to enable Computer Use "
            "in the AstrBot WebUI -> Config."
        )
    return snapshot


def _skill_infos_from_snapshot(snapshot: SkillSnapshot) -> list[SkillInfo]:
    return [
        SkillInfo(
            name=skill.name,
            description=skill.description,
            path=skill.runtime_copy,
            active=True,
            source_type=skill.source_type,
            source_label=skill.source_label,
            plugin_name=skill.plugin_name,
            declared_tools=skill.declared_tools,
        )
        for skill in snapshot.skills
    ]


async def _ensure_prompt_and_skills(
    req: ProviderRequest,
    cfg: dict,
    plugin_context: CoreExecutionContext,
    event: AstrMessageEvent,
) -> None:
    """Ensure prompt and skills are applied to the request's system prompt or user prompt."""
    event.set_extra("_trace_prompt_id", None)
    if not req.conversation:
        return

    (
        prompt_id,
        prompt_spec,
        _,
        use_webchat_special_default,
    ) = await plugin_context.prompt_manager.resolve_selected_prompt(
        umo=event.unified_msg_origin,
        conversation_prompt_id=req.conversation.prompt_id,
        platform_name=event.get_platform_name(),
    )

    set_prompt_custom_error_message_on_event(
        event, extract_prompt_custom_error_message_from_prompt(prompt_spec)
    )
    event.set_extra("_trace_prompt_id", prompt_id)

    if req.system_prompt is None:
        req.system_prompt = ""

    if prompt_spec:
        # Inject prompt system prompt
        if prompt_text := prompt_spec["prompt"]:
            req.system_prompt += f"\n# Prompt Instructions\n\n{prompt_text}\n"
        if begin_dialogs := copy.deepcopy(prompt_spec.get("_begin_dialogs_processed")):
            req.contexts[:0] = begin_dialogs
    elif (
        use_webchat_special_default
        and event.get_extra("enable_default_system_prompt") is not False
    ):
        req.system_prompt += CHATUI_SPECIAL_DEFAULT_PROMPT

    memory_manager = _get_context_runtime_attr(plugin_context, "memory_manager")
    await _inject_memory_context(req, event, memory_manager)

    _append_skills_prompt(req, cfg, prompt_spec, event, plugin_context)
    try:
        event.trace.record(
            "sel_prompt",
            prompt_id=prompt_id,
            prompt_toolset=[],
        )
    except Exception:
        # Tracing must not break prompt assembly.
        logger.debug("Failed to record sel_prompt trace event", exc_info=True)


def _apply_llm_safety_mode(
    config: config.MainAgentBuildConfig, req: ProviderRequest
) -> None:
    if config.safety_mode_strategy == "system_prompt":
        req.system_prompt = f"{LLM_SAFETY_MODE_SYSTEM_PROMPT}\n\n{req.system_prompt}"
    else:
        logger.warning(
            "Unsupported llm_safety_mode strategy: %s.",
            config.safety_mode_strategy,
        )
