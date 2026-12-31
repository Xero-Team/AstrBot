"""Web search routing and the request tool catalog."""

from typing import TYPE_CHECKING

from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.loop_policy import (
    btw_config as btw_config_for,
)
from astrbot.core.agent.loop_policy import (
    is_work_loop_enabled,
    loop_mode_of,
    work_loop_is_read_only,
)
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.auth.rules import (
    PermissionPolicy,
    resolve_config_policy,
    rule_facts_from_event,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_type import MessageType
from astrbot.core.skills._skill_snapshot import (
    PROMPT_TOOLS_EXTRA_KEY,
    SKILL_SNAPSHOT_EXTRA_KEY,
    SkillSnapshot,
)
from astrbot.core.tool_catalog import (
    ToolCatalogInputs,
    assemble_tool_catalog,
    elevated_instance_tool_actions_from_metadata,
    merge_existing_tools,
    resolve_catalog_surface,
)
from astrbot.core.tools.function_tool_manager import FunctionToolManager
from astrbot.core.tools.web_search_route import fetch_available, normalize_route

from . import computer_use, config, persona, subagent

if TYPE_CHECKING:
    from astrbot.core.execution_context import CoreExecutionContext

WEB_SEARCH_CITATION_TOOL_NAMES = frozenset({"web_search"})


WEB_SEARCH_CITATION_PROMPT = (
    "Always cite web search results you rely on. "
    "Index is a unique identifier for each search result. "
    "Use the exact citation format <ref>index</ref> (e.g. <ref>abcd.3</ref>) "
    "after the sentence that uses the information. Do not invent citations."
)


def _safe_iter_builtin_tools(tool_manager: FunctionToolManager) -> list[FunctionTool]:
    try:
        tools = tool_manager.iter_builtin_tools()
    except Exception:
        return []
    if not isinstance(tools, list):
        return []
    return tools


def _registered_tools_table(
    tool_manager: FunctionToolManager,
) -> dict[str, FunctionTool]:
    registered: dict[str, FunctionTool] = {}
    full_set = tool_manager.get_full_tool_set()
    tools = getattr(full_set, "tools", None)
    if isinstance(tools, list):
        for tool in tools:
            name = getattr(tool, "name", None)
            if isinstance(name, str) and name:
                registered[name] = tool
    for tool in _safe_iter_builtin_tools(tool_manager):
        name = getattr(tool, "name", None)
        if isinstance(name, str) and name:
            registered.setdefault(name, tool)
    return registered


def _configured_web_search_providers(provider_settings: dict) -> tuple[str, ...]:
    serpapi_keys = provider_settings.get("websearch_serpapi_key")
    if isinstance(serpapi_keys, list | tuple) and any(
        str(key).strip() for key in serpapi_keys
    ):
        return ("serpapi",)
    return ()


def _assemble_request_tool_catalog(
    event: AstrMessageEvent,
    req: ProviderRequest,
    plugin_context: CoreExecutionContext,
    config: config.MainAgentBuildConfig,
) -> None:
    snapshot = event.get_extra(SKILL_SNAPSHOT_EXTRA_KEY)
    if not isinstance(snapshot, SkillSnapshot):
        snapshot = SkillSnapshot(skills=(), runtime=config.computer_use_runtime)
    prompt_tools = event.get_extra(PROMPT_TOOLS_EXTRA_KEY)
    if prompt_tools is not None and not isinstance(prompt_tools, list | tuple):
        prompt_tools = None
    auth_context = getattr(event, "auth_context", None)
    source = getattr(auth_context, "source", None) or "im"
    authenticated = bool(getattr(auth_context, "authenticated", False))
    subject = getattr(event, "subject", None)
    subject_kind = getattr(subject, "kind", None)
    metadata = getattr(auth_context, "metadata", {}) or {}
    elevated_instance_tool_actions = elevated_instance_tool_actions_from_metadata(
        metadata if isinstance(metadata, dict) else None
    )
    cfg = plugin_context.get_config(umo=event.unified_msg_origin)
    permission_policy = getattr(auth_context, "permission_policy", None)
    if not isinstance(permission_policy, PermissionPolicy):
        permission_policy = resolve_config_policy(cfg, rule_facts_from_event(event))
    provider_settings = cfg.get("provider_settings", {})
    ltm_settings = cfg.get("provider_ltm_settings", {})
    btw_config = btw_config_for(cfg)
    memory_manager = persona._get_context_runtime_attr(plugin_context, "memory_manager")
    tool_manager = plugin_context.get_llm_tool_manager()
    registered_tools = _registered_tools_table(tool_manager)
    builtin_tool_name_set: set[str] = set()
    for tool in _safe_iter_builtin_tools(tool_manager):
        name = getattr(tool, "name", None)
        if isinstance(name, str) and name and registered_tools.get(name) is tool:
            builtin_tool_name_set.add(name)
    builtin_tool_names = frozenset(builtin_tool_name_set)
    session_tool_names = frozenset(registered_tools) - builtin_tool_name_set
    full_set = tool_manager.get_full_tool_set()
    full_tools = getattr(full_set, "tools", None)
    if isinstance(full_tools, list):
        full_tool_name_set: set[str] = set()
        for tool in full_tools:
            name = getattr(tool, "name", None)
            if isinstance(name, str) and name:
                full_tool_name_set.add(name)
        session_tool_names = frozenset(full_tool_name_set)
    surface = resolve_catalog_surface(
        source=source,
        authenticated=authenticated,
        subject_kind=subject_kind,
    )
    loop_mode = loop_mode_of(event.get_extra("btw_loop"))
    web_search_route = normalize_route(provider_settings.get("websearch_route"))
    catalog_inputs = ToolCatalogInputs(
        snapshot=snapshot,
        prompt_tools=prompt_tools,
        surface=surface,
        computer_use_runtime=config.computer_use_runtime,
        allow_computer_tools=config.allow_computer_tools,
        plugin_names=event.plugins_name,
        registered_tools=registered_tools,
        builtin_tool_names=builtin_tool_names,
        session_tool_names=session_tool_names,
        memory_enabled=memory_manager is not None,
        web_search_enabled=bool(provider_settings.get("web_search", False)),
        web_search_route=web_search_route,
        web_search_configured_providers=_configured_web_search_providers(
            provider_settings
        ),
        web_fetch_available=fetch_available(web_search_route, provider_settings),
        group_history_enabled=bool(
            event.get_message_type() == MessageType.GROUP_MESSAGE
            and ltm_settings.get("group_message_history_enable", False)
        ),
        proactive_messaging=bool(event.platform_meta.support_proactive_message),
        kb_agentic_mode=config.kb_agentic_mode,
        add_cron_tools=config.add_cron_tools,
        elevated_instance_tool_actions=elevated_instance_tool_actions,
        plugins=plugin_context.catalogs.plugins,
        btw_config=dict(btw_config) if btw_config else None,
        loop_mode=loop_mode,
        # Only the conversation loop submits work; the work loop runs it.
        work_loop_submission=(
            loop_mode == "conversation"
            and is_work_loop_enabled(cfg)
            and not event.get_extra("btw_classifier_no_handoff")
        ),
        # The work loop plans and reads; writes belong to a coding agent.
        work_loop_read_only=work_loop_is_read_only(cfg, loop_mode),
        work_loop_delegation=loop_mode == "work"
        and computer_use._has_enabled_coding_agent(cfg),
        permission_policy=permission_policy,
    )
    existing = req.func_tool
    if existing is not None:
        catalog_inputs = merge_existing_tools(catalog_inputs, existing.tools)
    req.func_tool = assemble_tool_catalog(catalog_inputs)
    subagent._add_subagent_tools(req, plugin_context, tool_manager)


def _apply_web_search_citation_prompt(
    event: AstrMessageEvent,
    req: ProviderRequest,
) -> None:
    if event.get_platform_name() != "webchat" or not req.func_tool:
        return

    if not any(req.func_tool.get_tool(name) for name in WEB_SEARCH_CITATION_TOOL_NAMES):
        return

    system_prompt = req.system_prompt or ""
    if WEB_SEARCH_CITATION_PROMPT in system_prompt:
        return

    req.system_prompt = f"{system_prompt}\n{WEB_SEARCH_CITATION_PROMPT}\n"
