"""Local computer-use permission defaults shared by all platforms."""

from __future__ import annotations

from astrbot.core.astr_agent_runtime.computer.local_policy import default_policy_dict


def get_local_permission_defaults() -> dict:
    """Return fresh Local permission defaults shared by all operating systems.

    Returns:
        Workspace files without execution for members and unrestricted local
        execution for administrators. Neither policy requires process isolation.
    """
    return {
        "member": default_policy_dict("member"),
        "admin": default_policy_dict("admin"),
    }


LOCAL_ROLE_METADATA = {
    "type": "object",
    "items": {
        "allow_execution": {"type": "bool"},
        "filesystem_scope": {
            "type": "string",
            "options": ["none", "workspace", "host"],
        },
        "shell_command_mode": {
            "type": "string",
            "options": ["blocklist", "allowlist", "none"],
        },
        "shell_command_blocklist": {"type": "list"},
        "shell_command_allowlist": {"type": "list"},
        "network": {
            "type": "object",
            "items": {
                "mode": {
                    "type": "string",
                    "options": ["off", "allowlist", "unrestricted"],
                },
                "allowed_domains": {"type": "list"},
                "denied_domains": {"type": "list"},
                "allow_private_network": {"type": "bool"},
                "allow_loopback": {"type": "bool"},
            },
        },
        "filesystem": {
            "type": "object",
            "items": {
                "deny_read": {"type": "list"},
                "deny_write": {"type": "list"},
            },
        },
        "unix_sockets": {
            "type": "object",
            "items": {
                "mode": {"type": "string", "options": ["deny", "allow_all"]},
                "allowed_paths": {"type": "list"},
            },
        },
    },
}
