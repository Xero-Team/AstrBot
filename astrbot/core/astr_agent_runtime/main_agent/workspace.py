"""Workspace path resolution and instructions."""

from pathlib import Path

from astrbot import logger
from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.astr_agent_runtime.tools.computer_tools import (
    normalize_umo_for_workspace,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.utils.astrbot_path import (
    get_astrbot_workspaces_path,
)


def _get_workspace_path_for_umo(umo: str) -> Path:
    normalized_umo = normalize_umo_for_workspace(umo)
    return Path(get_astrbot_workspaces_path()) / normalized_umo


def _apply_workspace_extra_prompt(
    event: AstrMessageEvent,
    req: ProviderRequest,
) -> None:
    extra_prompt_path = _get_workspace_path_for_umo(event.unified_msg_origin) / (
        "EXTRA_PROMPT.md"
    )
    if not extra_prompt_path.is_file():
        return

    try:
        extra_prompt = extra_prompt_path.read_text(encoding="utf-8").strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to read workspace extra prompt for umo=%s from %s: %s",
            event.unified_msg_origin,
            extra_prompt_path,
            exc,
        )
        return

    if not extra_prompt:
        return

    req.system_prompt = (
        f"{req.system_prompt or ''}\n"
        "[Workspace Extra Prompt]\n"
        "The following instructions are loaded from the current workspace "
        "`EXTRA_PROMPT.md` file.\n"
        f"{extra_prompt}\n"
    )
