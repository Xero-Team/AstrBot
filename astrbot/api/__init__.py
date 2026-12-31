import logging
import sys
from importlib import import_module
from typing import TYPE_CHECKING

from astrbot import __version__ as _ASTRBOT_VERSION

if TYPE_CHECKING:
    from astrbot.core.agent.btw.runtime_registry import (
        latest_status as btw_work_latest_status,
    )
    from astrbot.core.agent.btw.runtime_registry import (
        latest_status_snapshot as btw_work_latest_snapshot,
    )
    from astrbot.core.agent.btw.submission import (
        submit_work_task as btw_submit_work_task,
    )
    from astrbot.core.agent.loop_policy import (
        is_btw_enabled as btw_enabled,
    )
    from astrbot.core.agent.loop_policy import (
        is_work_loop_enabled as btw_work_loop_enabled,
    )
    from astrbot.core.agent.tool import FunctionTool, ToolSet
    from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
    from astrbot.core.auth import AuthContext, Decision, Resource, Role, Subject
    from astrbot.core.auth.admission import (
        overlay_flag_enabled,
        sender_admission_key_from_event,
        sender_admission_key_from_id,
        session_admission_key_from_event,
    )
    from astrbot.core.config.astrbot_config import AstrBotConfig
    from astrbot.core.conversation_compact import ConversationCompactionError
    from astrbot.core.star.register import register_agent as agent
    from astrbot.core.star.register import register_llm_tool as llm_tool
    from astrbot.core.star.session_llm_manager import sender_service_config
    from astrbot.core.utils.error_redaction import safe_error

_EXPORTS = {
    "btw_enabled": (
        "astrbot.core.agent.loop_policy",
        "is_btw_enabled",
    ),
    "btw_work_latest_status": (
        "astrbot.core.agent.btw.runtime_registry",
        "latest_status",
    ),
    "btw_work_latest_snapshot": (
        "astrbot.core.agent.btw.runtime_registry",
        "latest_status_snapshot",
    ),
    "btw_work_loop_enabled": (
        "astrbot.core.agent.loop_policy",
        "is_work_loop_enabled",
    ),
    "btw_submit_work_task": (
        "astrbot.core.agent.btw.submission",
        "submit_work_task",
    ),
    "AuthContext": ("astrbot.core.auth", "AuthContext"),
    "Decision": ("astrbot.core.auth", "Decision"),
    "Resource": ("astrbot.core.auth", "Resource"),
    "Role": ("astrbot.core.auth", "Role"),
    "Subject": ("astrbot.core.auth", "Subject"),
    "overlay_flag_enabled": (
        "astrbot.core.auth.admission",
        "overlay_flag_enabled",
    ),
    "sender_admission_key_from_event": (
        "astrbot.core.auth.admission",
        "sender_admission_key_from_event",
    ),
    "sender_admission_key_from_id": (
        "astrbot.core.auth.admission",
        "sender_admission_key_from_id",
    ),
    "sender_service_config": (
        "astrbot.core.star.session_llm_manager",
        "sender_service_config",
    ),
    "session_admission_key_from_event": (
        "astrbot.core.auth.admission",
        "session_admission_key_from_event",
    ),
    "FunctionTool": ("astrbot.core.agent.tool", "FunctionTool"),
    "ToolSet": ("astrbot.core.agent.tool", "ToolSet"),
    "BaseFunctionToolExecutor": (
        "astrbot.core.agent.tool_executor",
        "BaseFunctionToolExecutor",
    ),
    "AstrBotConfig": ("astrbot.core.config.astrbot_config", "AstrBotConfig"),
    "ConversationCompactionError": (
        "astrbot.core.conversation_compact",
        "ConversationCompactionError",
    ),
    "agent": ("astrbot.core.star.register", "register_agent"),
    "llm_tool": ("astrbot.core.star.register", "register_llm_tool"),
    "safe_error": ("astrbot.core.utils.error_redaction", "safe_error"),
}


def __getattr__(name: str):
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(name)
    module = import_module(target[0])
    value = getattr(module, target[1])
    globals()[name] = value
    return value


def get_astrbot_version() -> str:
    """Return the running AstrBot core version for plugins.

    Returns:
        A PEP 440 version string such as ``4.30.4`` or ``4.30.0-beta.1``,
        without a leading ``v``.
    """
    return _ASTRBOT_VERSION


_fallback_logger = logging.getLogger("astrbot")
_PLUGIN_LOGGER_NAME_ATTR = "__astrbot_plugin_logger_name__"


def _resolve_caller_logger(module_name: str) -> logging.Logger:
    """Resolve a plugin logger from a module marked by its live catalog."""
    module = sys.modules.get(module_name)
    plugin_name = getattr(module, _PLUGIN_LOGGER_NAME_ATTR, None)
    if isinstance(plugin_name, str) and plugin_name:
        from astrbot.core.log import LogManager

        return LogManager.get_plugin_logger(plugin_name)
    return _fallback_logger


class _PluginContextLogger:
    """Route plugin SDK logging through the caller module's catalog marker."""

    def __getattr__(self, item: str):
        module_name = sys._getframe(1).f_globals.get("__name__", "")
        return getattr(_resolve_caller_logger(module_name), item)


logger = _PluginContextLogger()
"""Plugin-facing logger resolved from the live PluginCatalog module marker."""

__all__ = [
    "AstrBotConfig",
    "AuthContext",
    "ConversationCompactionError",
    "BaseFunctionToolExecutor",
    "FunctionTool",
    "Decision",
    "Resource",
    "Role",
    "Subject",
    "ToolSet",
    "agent",
    "btw_enabled",
    "btw_submit_work_task",
    "btw_work_loop_enabled",
    "btw_work_latest_status",
    "btw_work_latest_snapshot",
    "get_astrbot_version",
    "llm_tool",
    "logger",
    "overlay_flag_enabled",
    "safe_error",
    "sender_admission_key_from_event",
    "sender_admission_key_from_id",
    "sender_service_config",
    "session_admission_key_from_event",
]
