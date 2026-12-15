"""Computer-use and coding-agent tool wiring."""

import platform
from pathlib import Path
from typing import TYPE_CHECKING

from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.loop_policy import (
    loop_mode_of,
    work_loop_is_read_only,
)
from astrbot.core.astr_agent_runtime import context as agent_context
from astrbot.core.astr_agent_runtime.context import (
    AgentContextWrapper,
)
from astrbot.core.astr_agent_runtime.tools.computer_tools import (
    get_local_permission_policy,
    resolve_local_permission_role,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.utils.runtime_env import resolve_windows_shell

from . import config

if TYPE_CHECKING:
    from astrbot.core.execution_context import CoreExecutionContext

WORK_LOOP_READ_ONLY_PROMPT = (
    "You are the work loop of a two-loop agent. Your write capabilities are "
    "removed on purpose: research, read, and plan for as long as the task "
    "needs, then answer from what you found. Shell, Python, and file-writing "
    "tools are not available to you, so do not call them."
)


WORK_LOOP_DELEGATION_PROMPT = (
    "When the task must create or change files, delegate it with "
    "`delegate_coding_task`. That coding agent runs with full write access "
    "inside its own task folder, so the `task` you pass must stand alone: "
    "state the goal, every input it needs, and the outputs you expect. Its "
    "reply names the folder and the artifacts it produced; report those to "
    "the user."
)


async def _apply_local_env_tools(
    req: ProviderRequest,
    plugin_context: CoreExecutionContext,
    event: AstrMessageEvent,
) -> None:
    req.system_prompt = f"{req.system_prompt or ''}\n{_build_local_mode_prompt()}\n"
    run_context = AgentContextWrapper(
        context=agent_context.AstrAgentContext(context=plugin_context, event=event)
    )
    await resolve_local_permission_role(run_context)
    local_policy = get_local_permission_policy(run_context)
    notice = local_policy.network_notice
    if local_policy.allow_execution and notice not in (req.system_prompt or ""):
        req.system_prompt = f"{req.system_prompt or ''}\n{notice}\n"


def _has_enabled_coding_agent(profile: object) -> bool:
    """Read the BTW-only delegation setting lazily.

    The default agent path must not load the BTW package; this helper only
    imports it when the active loop is the work loop and its catalog asks for
    delegation.
    """
    from astrbot.core.agent.btw.coding_agents import has_enabled_coding_agent

    return has_enabled_coding_agent(profile)


def _apply_btw_work_loop_prompt(
    req: ProviderRequest,
    event: AstrMessageEvent,
    plugin_context: CoreExecutionContext,
    config: config.MainAgentBuildConfig,
) -> None:
    """State the work loop's read-only role and its delegation path.

    The work loop's model decides what to do itself and what to hand over, so
    it has to be told both halves: which capabilities were removed and what
    replaces them.  Delegation starts a local process, so it is described only
    when the request's own computer boundary would actually expose it.
    """
    if loop_mode_of(event.get_extra("btw_loop")) != "work":
        return
    profile = plugin_context.get_config(umo=event.unified_msg_origin)
    fragments: list[str] = []
    if work_loop_is_read_only(profile, "work"):
        fragments.append(WORK_LOOP_READ_ONLY_PROMPT)
    if (
        config.computer_use_runtime == "local"
        and config.allow_computer_tools
        and _has_enabled_coding_agent(profile)
    ):
        fragments.append(WORK_LOOP_DELEGATION_PROMPT)
    if fragments:
        req.system_prompt = f"{req.system_prompt or ''}\n" + "\n".join(fragments) + "\n"


def _build_local_mode_prompt() -> str:
    system_name = platform.system() or "Unknown"
    if system_name.lower() != "windows":
        shell_hint = (
            "The runtime shell is Unix-like. Use POSIX-compatible shell commands."
        )
    elif Path(resolve_windows_shell()).name.lower().startswith("pwsh"):
        shell_hint = (
            "The runtime shell is PowerShell 7 (pwsh.exe). "
            "Use PowerShell 7-compatible syntax and cmdlets, and do not "
            "assume a full Unix userland or GNU utilities are available."
        )
    else:
        shell_hint = (
            "The runtime shell is Windows PowerShell 5.1 (powershell.exe). "
            "Use Windows PowerShell 5.1-compatible syntax and cmdlets; do not use "
            "PowerShell 7-only syntax or assume Unix commands like cat/ls/grep are available."
        )
    windows_hint = (
        " Restricted Windows execution uses AppContainer. "
        "PowerShell starts at Workspace:\\, a PSDrive mapped to the real workspace. "
        "Use relative paths or Workspace:\\ paths with cmdlets; native programs "
        "need relative or actual filesystem paths, not PSDrive paths. "
        "An InitializeDefaultDrives warning can occur because ancestor directories "
        "are inaccessible; it does not imply the workspace command failed. "
        "Access-denied errors on absolute paths can be retried with a workspace-relative "
        "path or astrbot_execute_python. Python/runtime files "
        "are read-only; use the workspace for temporary files and caches. "
        "Network capabilities do not guarantee localhost access, including local "
        "proxy ports. Host proxy environment variables are not inherited. Console "
        "interrupts are unavailable; use session terminate when needed. "
        "Job limits cover CPU time, process count and committed memory; "
        "per-file size and open-handle limits are unavailable. "
        "Missing startup authorization requires restarting AstrBot; tool calls "
        "never request administrator access or retry without isolation."
        if system_name.lower() == "windows"
        else ""
    )
    return (
        "Local computer tools are available subject to your role's file and execution permissions. "
        f"Current operating system: {system_name}. "
        f"{shell_hint}{windows_hint} "
        "Long-running commands return managed sessions; use astrbot_shell_session "
        "with write_line for line-oriented programs."
    )
