from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol

from astrbot import logger
from astrbot.core.agent.loop_policy import route_is_available_in_loop
from astrbot.core.agent.mcp_client import MCPTool
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.auth.models import WEBCHAT_INSTANCE_TOOL_ACTIONS
from astrbot.core.auth.rules import PermissionPolicy
from astrbot.core.skills._skill_snapshot import SkillSnapshot

READ_SKILL_TOOL_NAME = "read_skill"
READ_SKILL_MODEL_NAME = "read_skill"

CatalogSurface = Literal[
    "im",
    "webchat",
    "webchat_authenticated",
    "plugin",
    "agent",
    "api_key",
]

SOCIAL_SURFACES: frozenset[str] = frozenset(
    {"im", "webchat", "plugin", "agent", "api_key"}
)

MEMORY_BASELINE_TOOLS: tuple[str, ...] = (
    "search_memory",
    "get_person_profile",
    "query_episode",
    "maintain_memory",
)

LOCAL_COMPUTER_TOOLS: tuple[str, ...] = (
    "astrbot_execute_shell",
    "astrbot_shell_session",
    "astrbot_execute_python",
    "astrbot_file_read_tool",
    "astrbot_file_write_tool",
    "astrbot_file_edit_tool",
    "astrbot_grep_tool",
)

COMPUTER_TOOL_NAMES: frozenset[str] = frozenset(LOCAL_COMPUTER_TOOLS)
COMPUTER_TOOL_ACTIONS: frozenset[str] = frozenset(
    {
        "tool.local_exec",
        "tool.python_exec",
        "tool.file_read",
        "tool.file_write",
        "tool.browser_control",
        # Reserved for third-party computer-use tools; no built-in tool declares it.
        "tool.computer_use",
    }
)

WORKSPACE_FILE_READ_TOOLS: frozenset[str] = frozenset(
    {"astrbot_file_read_tool", "astrbot_grep_tool"}
)

# Actions that change state outside the Agent's own reasoning.  The read-only
# work loop keeps every tool whose actions stay outside this set, so the list
# is the single place that decides what "write-capable" means for a tool that
# is not one of the known computer tools.  It covers host state (files,
# processes, the browser, the isolated computer) and AstrBot's own state
# (scheduled tasks, long-term memory): a work loop that plans and reads must
# not be able to change either.
WRITE_CAPABILITY_ACTIONS: frozenset[str] = frozenset(
    {
        "tool.file_write",
        "tool.local_exec",
        "tool.python_exec",
        "tool.browser_control",
        # Reserved for third-party computer-use tools; no built-in tool declares it.
        "tool.computer_use",
        "tool.mcp_write",
        "tool.memory_write",
        "tool.schedule_write",
    }
)

# Tools that admit a read action so members can use their read paths but can
# still change AstrBot state through other actions.  ``future_task`` declares
# ``tool.schedule_read`` to let group members list their group's tasks, then
# re-authorizes create and edit against ``tool.schedule_write``; the declared
# action therefore does not answer the write-capability question on its own.
ACTION_GATED_WRITE_TOOL_NAMES: frozenset[str] = frozenset({"future_task"})

DELEGATE_CODING_TASK_TOOL_NAME = "delegate_coding_task"
SUBMIT_WORK_TASK_TOOL_NAME = "submit_work_task"
TOOL_TASK_TOOL_NAME = "astrbot_tool_task"

# Tools that belong to exactly one loop.  A work run must not be able to submit
# more work, and a conversation run must not carry out the work itself, so the
# loop is part of the tool's identity rather than of its configuration.
LOOP_SCOPED_TOOL_NAMES: Mapping[str, str] = {
    SUBMIT_WORK_TASK_TOOL_NAME: "conversation",
    DELEGATE_CODING_TASK_TOOL_NAME: "work",
}

WEB_SEARCH_TOOL_NAME = "web_search"
WEB_FETCH_TOOL_NAME = "web_fetch"

WEB_SEARCH_CONFIGURED_TOOLS: Mapping[str, tuple[str, ...]] = {
    "serpapi": (
        "web_search_serpapi",
        "news_search_serpapi",
        "image_search_serpapi",
        "finance_search_serpapi",
        "scholar_search_serpapi",
    ),
}


class PluginLookup(Protocol):
    """The narrow plugin capability required for tool activation."""

    def get_by_module(self, module_path: str | None) -> Any:
        """Return the plugin registered for ``module_path``."""


@dataclass(frozen=True, slots=True)
class ToolCatalogInputs:
    snapshot: SkillSnapshot
    prompt_tools: Sequence[str] | None
    surface: CatalogSurface
    computer_use_runtime: str
    plugin_names: Sequence[str] | None
    registered_tools: Mapping[str, FunctionTool]
    builtin_tool_names: frozenset[str] = frozenset()
    session_tool_names: frozenset[str] = frozenset()
    memory_enabled: bool = False
    web_search_enabled: bool = False
    web_search_route: tuple[str, ...] = ()
    web_search_configured_providers: tuple[str, ...] = ()
    web_fetch_available: bool = False
    group_history_enabled: bool = False
    proactive_messaging: bool = False
    kb_agentic_mode: bool = False
    add_cron_tools: bool = False
    elevated_instance_tool_actions: frozenset[str] = frozenset()
    allow_computer_tools: bool = True
    plugins: PluginLookup | None = None
    btw_config: Mapping[str, object] | None = None
    loop_mode: str = "conversation"
    work_loop_submission: bool = False
    work_loop_read_only: bool = False
    work_loop_delegation: bool = False
    permission_policy: PermissionPolicy | None = None


def assemble_tool_catalog(inputs: ToolCatalogInputs) -> ToolSet:
    """Assemble one request-scoped ToolSet from the four candidate layers."""
    names = assemble_tool_catalog_names(inputs)
    toolset = ToolSet()
    for name in names:
        tool = inputs.registered_tools.get(name)
        if tool is None or not getattr(tool, "active", True):
            continue
        toolset.add_tool(tool)
    return toolset


def assemble_tool_catalog_names(inputs: ToolCatalogInputs) -> tuple[str, ...]:
    candidates = _candidate_union(inputs)
    after_prompt = _apply_prompt_tools(
        candidates,
        prompt_tools=inputs.prompt_tools,
        snapshot=inputs.snapshot,
        builtin_tool_names=inputs.builtin_tool_names,
    )
    after_plugin = _apply_plugin_filter(
        after_prompt,
        plugin_names=inputs.plugin_names,
        registered_tools=inputs.registered_tools,
        plugins=inputs.plugins,
    )
    after_visibility = _apply_visibility(
        after_plugin,
        inputs=inputs,
    )
    after_strip = _apply_surface_strip(
        after_visibility,
        inputs=inputs,
    )
    after_rules = _apply_permission_rules(
        after_strip,
        inputs=inputs,
    )
    return tuple(sorted(after_rules))


def local_computer_tool_names() -> tuple[str, ...]:
    return LOCAL_COMPUTER_TOOLS


def resolve_catalog_surface(
    *,
    source: str | None,
    authenticated: bool = False,
    subject_kind: str | None = None,
) -> CatalogSurface:
    if source == "api_key":
        return "api_key"
    if source == "plugin":
        return "plugin"
    if source == "agent":
        return "agent"
    if source == "webchat":
        if authenticated and subject_kind == "dashboard-account":
            return "webchat_authenticated"
        return "webchat"
    return "im"


def tool_required_actions(tool: FunctionTool) -> tuple[str, ...]:
    """Classify a tool from its type, name, and declared actions."""
    from astrbot.core.agent.handoff import HandoffTool

    if isinstance(tool, HandoffTool):
        return ("agent.manage",)
    if isinstance(tool, MCPTool):
        annotations = getattr(tool, "annotations", {}) or {}
        if isinstance(annotations, dict):
            read_only_hint = annotations.get("readOnlyHint")
            if read_only_hint is None:
                read_only_hint = annotations.get("read_only_hint")
        else:
            read_only_hint = getattr(annotations, "readOnlyHint", None)
            if read_only_hint is None:
                read_only_hint = getattr(annotations, "read_only_hint", None)
        is_read_only = bool(read_only_hint)
        return ("tool.mcp_read" if is_read_only else "tool.mcp_write",)
    name = str(getattr(tool, "name", ""))
    if name == "read_skill":
        return ("skill.read",)
    if name in {"astrbot_execute_shell", "astrbot_shell_session"}:
        return ("tool.local_exec",)
    if name in {"astrbot_execute_ipython", "astrbot_execute_python"}:
        return ("tool.python_exec",)
    if name in {
        "astrbot_file_write_tool",
        "astrbot_file_edit_tool",
    }:
        return ("tool.file_write",)
    if name in {"astrbot_file_read_tool", "astrbot_grep_tool"}:
        return ("tool.file_read",)
    if "browser" in name:
        return ("tool.browser_control",)
    if "skill" in name and name.startswith("astrbot_"):
        return ("extension.manage",)
    if name == "send_message_to_user":
        return ("agent.manage",)
    declared = getattr(tool, "required_actions", ())
    if (
        isinstance(declared, tuple)
        and declared
        and all(isinstance(action, str) and action for action in declared)
    ):
        return declared
    return ()


def merge_existing_tools(
    inputs: ToolCatalogInputs,
    existing: Iterable[FunctionTool],
) -> ToolCatalogInputs:
    """Re-ingest request tools through the same catalog surface."""
    registered = dict(inputs.registered_tools)
    session_names = set(inputs.session_tool_names)
    for tool in existing:
        name = getattr(tool, "name", None)
        if not isinstance(name, str) or not name:
            continue
        registered[name] = tool
        session_names.add(name)
    return replace(
        inputs,
        registered_tools=registered,
        session_tool_names=frozenset(session_names),
    )


def _candidate_union(inputs: ToolCatalogInputs) -> set[str]:
    names: set[str] = set()
    names.update(_platform_baseline(inputs))
    names.update(_session_plugin_mcp_tools(inputs))
    names.update(_skill_declared_tools(inputs))
    names.update(_on_demand_computer_tools(inputs))
    return names


def _platform_baseline(inputs: ToolCatalogInputs) -> set[str]:
    names: set[str] = set()
    if inputs.snapshot.skills:
        names.add(READ_SKILL_TOOL_NAME)
    if inputs.memory_enabled:
        names.update(MEMORY_BASELINE_TOOLS)
    if inputs.web_search_enabled and inputs.web_search_route:
        names.add(WEB_SEARCH_TOOL_NAME)
    if inputs.web_search_enabled and inputs.web_fetch_available:
        names.add(WEB_FETCH_TOOL_NAME)
    if inputs.web_search_enabled:
        for provider in inputs.web_search_configured_providers:
            names.update(WEB_SEARCH_CONFIGURED_TOOLS.get(provider, ()))
    if inputs.group_history_enabled:
        names.add("get_group_message_history")
    if inputs.proactive_messaging:
        names.add("send_message_to_user")
    if inputs.kb_agentic_mode:
        names.add("astr_kb_search")
    if inputs.add_cron_tools:
        names.add("future_task")
    if inputs.work_loop_submission:
        names.add(SUBMIT_WORK_TASK_TOOL_NAME)
    if inputs.work_loop_delegation:
        names.add(DELEGATE_CODING_TASK_TOOL_NAME)
    # A timed-out tool is handed over as a task in every main-agent run, so
    # the tool that manages it never leaves the catalog.
    names.add(TOOL_TASK_TOOL_NAME)
    return names


def _session_plugin_mcp_tools(inputs: ToolCatalogInputs) -> set[str]:
    names: set[str] = set()
    session_names = inputs.session_tool_names
    for name, tool in inputs.registered_tools.items():
        if session_names and name not in session_names:
            continue
        if not getattr(tool, "active", True):
            continue
        if isinstance(tool, MCPTool):
            names.add(name)
            continue
        if session_names:
            names.add(name)
            continue
        module_path = getattr(tool, "handler_module_path", None)
        if isinstance(module_path, str) and module_path:
            names.add(name)
    return names


def _skill_declared_tools(inputs: ToolCatalogInputs) -> set[str]:
    names: set[str] = set()
    for skill in inputs.snapshot.skills:
        for tool_name in skill.declared_tools:
            if tool_name in {READ_SKILL_TOOL_NAME, READ_SKILL_MODEL_NAME}:
                continue
            if tool_name not in inputs.registered_tools:
                logger.warning(
                    "Ignoring unknown Skill tool %s declared by %s",
                    tool_name,
                    skill.name,
                )
                continue
            names.add(tool_name)
    return names


def _on_demand_computer_tools(inputs: ToolCatalogInputs) -> set[str]:
    runtime = inputs.computer_use_runtime
    if runtime == "local":
        return set(local_computer_tool_names())
    return set()


def _apply_prompt_tools(
    candidates: set[str],
    *,
    prompt_tools: Sequence[str] | None,
    snapshot: SkillSnapshot,
    builtin_tool_names: frozenset[str] = frozenset(),
) -> set[str]:
    """Apply the Prompt allowlist to plugin, MCP, and session tools only.

    Builtin tools are not selectable in a Prompt. Their availability is owned
    by the profile, authorization, surface, and loop gates that built them into
    the candidate set. An empty Prompt list therefore means "no extension
    tools", not "no tools at all".
    """
    keep_read_skill = bool(snapshot.skills) and READ_SKILL_TOOL_NAME in candidates
    if prompt_tools is None:
        names = set(candidates)
    else:
        allowed = set(prompt_tools)
        names = {
            name for name in candidates if name in allowed or name in builtin_tool_names
        }
    if keep_read_skill:
        names.add(READ_SKILL_TOOL_NAME)
    elif not snapshot.skills:
        names.discard(READ_SKILL_TOOL_NAME)
    return names


def _apply_plugin_filter(
    names: set[str],
    *,
    plugin_names: Sequence[str] | None,
    registered_tools: Mapping[str, FunctionTool],
    plugins: PluginLookup | None,
) -> set[str]:
    if plugin_names is None:
        return set(names)
    allowed = set(plugin_names)
    kept: set[str] = set()
    for name in names:
        tool = registered_tools.get(name)
        if tool is None:
            continue
        if isinstance(tool, MCPTool) or not getattr(tool, "handler_module_path", None):
            kept.add(name)
            continue
        plugin = None
        if plugins is not None:
            plugin = plugins.get_by_module(tool.handler_module_path)
        if plugin is None:
            kept.add(name)
            continue
        plugin_name = getattr(plugin, "name", None)
        reserved = bool(getattr(plugin, "reserved", False))
        if plugin_name in allowed or reserved:
            kept.add(name)
    return kept


def tool_is_available_in_loop(
    tool: FunctionTool,
    *,
    btw_config: Mapping[str, object] | None,
    loop_mode: str,
    plugins: PluginLookup | None,
) -> bool:
    """Apply the same BTW capability assignment in the catalog and handoffs."""
    if not btw_config or not btw_config.get("enabled", False):
        return True
    raw_tool = getattr(tool, "_wrapped", tool)
    if isinstance(raw_tool, MCPTool):
        return route_is_available_in_loop(
            btw_config.get("mcp_routes"),
            route_key="server_name",
            route_id=raw_tool.mcp_server_name,
            loop_mode=loop_mode,
            default_loop="work",
        )
    module_path = getattr(raw_tool, "handler_module_path", None)
    plugin = plugins.get_by_module(module_path) if plugins and module_path else None
    if plugin is None or getattr(plugin, "reserved", False):
        return True
    plugin_id = getattr(plugin, "root_dir_name", None) or getattr(plugin, "name", "")
    return route_is_available_in_loop(
        btw_config.get("plugin_routes"),
        route_key="plugin_id",
        route_id=plugin_id,
        loop_mode=loop_mode,
        default_loop="work",
    )


def _apply_visibility(names: set[str], *, inputs: ToolCatalogInputs) -> set[str]:
    visible: set[str] = set()
    computer_names = _on_demand_computer_tools(inputs)
    for name in names:
        tool = inputs.registered_tools.get(name)
        if tool is None or not getattr(tool, "active", True):
            continue
        if not tool_is_available_in_loop(
            tool,
            btw_config=inputs.btw_config,
            loop_mode=inputs.loop_mode,
            plugins=inputs.plugins,
        ):
            continue
        actions = tool_required_actions(tool)
        if not inputs.allow_computer_tools and (
            name in COMPUTER_TOOL_NAMES or COMPUTER_TOOL_ACTIONS.intersection(actions)
        ):
            continue
        if name in WORKSPACE_FILE_READ_TOOLS and name not in computer_names:
            continue
        if tool_blocked_in_loop(
            name,
            actions,
            loop_mode=inputs.loop_mode,
            work_loop_read_only=inputs.work_loop_read_only,
        ):
            continue
        if inputs.computer_use_runtime == "none" and _is_computer_capability_action(
            actions
        ):
            continue
        visible.add(name)
    return visible


def tool_blocked_in_loop(
    name: str,
    actions: Sequence[str],
    *,
    loop_mode: str,
    work_loop_read_only: bool,
) -> bool:
    """Return whether a loop's own policy keeps a tool out of its catalog.

    The catalog and the tool executor both consult this, so a tool that was
    assembled into a request, carried into a handoff, or left behind by a
    configuration change cannot be called in a loop that must not have it.

    Args:
        name: The tool's registered name.
        actions: The actions the tool declares.
        loop_mode: The loop the tool would run in.
        work_loop_read_only: Whether the work loop must drop write-capable
            tools; ignored in the conversation loop.

    Returns:
        Whether the tool must not run in this loop.
    """
    loop = "work" if loop_mode == "work" else "conversation"
    home_loop = LOOP_SCOPED_TOOL_NAMES.get(name)
    if home_loop is not None and home_loop != loop:
        return True
    if loop != "work" or not work_loop_read_only:
        return False
    return _is_write_capable_tool(name, actions)


def _is_write_capable_tool(name: str, actions: Sequence[str]) -> bool:
    """Return whether a tool changes state outside the Agent's own reasoning.

    Known computer tools answer by name: the workspace read tools stay, and
    every other computer tool the runtime exposes can write.  Everything else
    answers from its declared actions, which is how MCP and plugin tools state
    what they do.  A tool that declares nothing is treated as a writer here:
    the boundary is a promise that the work loop cannot change anything, and an
    undeclared tool is one nothing in the repository vouches for.  A plugin
    tool says it only reads by declaring a read action such as ``skill.read``.

    Args:
        name: The tool's registered name.
        actions: The actions the tool declares.

    Returns:
        Whether a read-only work loop must leave the tool out.
    """
    if name == DELEGATE_CODING_TASK_TOOL_NAME:
        # The work loop's one sanctioned way to change files.  It declares the
        # actions a local executor declares, so the computer-use boundary, the
        # surface elevation, and the authorization decision all still gate it;
        # only this loop-level rule steps aside.
        return False
    if name in ACTION_GATED_WRITE_TOOL_NAMES:
        return True
    if name in COMPUTER_TOOL_NAMES:
        return name not in WORKSPACE_FILE_READ_TOOLS
    if not actions:
        return True
    return bool(WRITE_CAPABILITY_ACTIONS.intersection(actions))


def elevated_instance_tool_actions_from_metadata(
    metadata: Mapping[str, object] | None,
) -> frozenset[str]:
    """Return the instance-tool actions this request may mount.

    WebChat contributes current step-up token keys. IM contributes the
    full ``WEBCHAT_INSTANCE_TOOL_ACTIONS`` set when waking check already
    confirmed instance_operator or above. Unknown actions are dropped so
    metadata cannot widen the group.
    """

    actions: set[str] = set()
    payload = metadata or {}
    tokens = payload.get("webchat_step_up_tokens")
    if isinstance(tokens, Mapping):
        actions.update(str(key) for key in tokens)
    raw = payload.get("elevated_instance_tool_actions")
    if isinstance(raw, list | tuple | set | frozenset):
        actions.update(str(item) for item in raw)
    return frozenset(actions) & WEBCHAT_INSTANCE_TOOL_ACTIONS


def tool_is_surface_stripped(
    actions: Iterable[str],
    *,
    surface: CatalogSurface,
    elevated_instance_tool_actions: frozenset[str] = frozenset(),
) -> bool:
    """Return True when a tool must stay out of the catalog for this surface."""
    blocked = set(actions) & WEBCHAT_INSTANCE_TOOL_ACTIONS
    if not blocked:
        return False
    elevated = elevated_instance_tool_actions & WEBCHAT_INSTANCE_TOOL_ACTIONS
    if surface in {"im", "webchat_authenticated"}:
        return not blocked <= elevated
    return surface in SOCIAL_SURFACES


def _apply_surface_strip(names: set[str], *, inputs: ToolCatalogInputs) -> set[str]:
    kept: set[str] = set()
    elevated = inputs.elevated_instance_tool_actions & WEBCHAT_INSTANCE_TOOL_ACTIONS
    for name in names:
        tool = inputs.registered_tools.get(name)
        if tool is None:
            continue
        if tool_is_surface_stripped(
            tool_required_actions(tool),
            surface=inputs.surface,
            elevated_instance_tool_actions=elevated,
        ):
            continue
        kept.add(name)
    return kept


def mcp_server_name_of(tool: FunctionTool) -> str | None:
    """Return the MCP server name of an MCP tool, if it is one."""
    raw_tool = getattr(tool, "_wrapped", tool)
    for candidate in (raw_tool, tool):
        value = getattr(candidate, "mcp_server_name", None)
        if isinstance(value, str) and value:
            return value
    return None


def _apply_permission_rules(names: set[str], *, inputs: ToolCatalogInputs) -> set[str]:
    """Drop tools the sender's permission rule denies from the model's view.

    The call-time authorization check stays the authority; pruning here keeps
    denied tools out of the request tool set so the model does not spend turns
    calling tools that can only be denied.
    """
    policy = inputs.permission_policy
    if policy is None or policy.is_default:
        return set(names)
    kept: set[str] = set()
    for name in names:
        tool = inputs.registered_tools.get(name)
        if tool is None:
            continue
        if not policy.allows_tool(name, mcp_server_name_of(tool)):
            continue
        kept.add(name)
    return kept


def _is_computer_capability_action(actions: Iterable[str]) -> bool:
    # tool.computer_use is reserved for third-party computer-use tools; no
    # built-in tool currently declares it.
    return bool(
        set(actions)
        & {
            "tool.local_exec",
            "tool.python_exec",
            "tool.file_write",
            "tool.browser_control",
            "tool.computer_use",
        }
    )
