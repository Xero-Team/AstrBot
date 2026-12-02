"""Filesystem tool audit.

Tool exposure from the main agent:
- Local runtime exposes `astrbot_read_file_tool`, `astrbot_file_write_tool`,
  `astrbot_file_edit_tool`, and `astrbot_grep_tool`.

Authorization uses `tool.file_read` and `tool.file_write`. High-risk writes
require Dashboard step-up. This module only applies path constraints after
the authorization service has already allowed the action.

- Local read/grep: restricted to `data/skills`, plugin-provided
  `data/plugins/*/skills`, builtin Star Skills,
  `data/workspaces/{normalized_umo}`, and temporary directories.
- Local write/edit: restricted to the workspace and temporary directories.
  Skill catalogs are read-only.

Local path resolution rule:
- Relative paths are resolved under `data/workspaces/{normalized_umo}`.
"""

import os
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from astrbot import logger
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_runtime.computer.file_read_utils import (
    read_file_tool_result,
)
from astrbot.core.astr_agent_runtime.computer.local_file_security import (
    open_file_in_allowed_roots,
)
from astrbot.core.astr_agent_runtime.computer.local_policy import (
    LocalNetworkPolicy,
    LocalUnixSocketPolicy,
)
from astrbot.core.astr_agent_runtime.computer.process_sandbox import SandboxSpec
from astrbot.core.astr_agent_runtime.computer.process_sandbox.fs_policy import (
    DenyRuleSet,
)
from astrbot.core.astr_agent_runtime.context import AstrAgentContext
from astrbot.core.utils.astrbot_path import (
    get_astrbot_plugin_path,
    get_astrbot_skills_path,
)

from ..registry import builtin_tool
from . import util as computer_util
from .util import (
    check_local_file_permission,
    get_local_permission_policy,
    is_local_runtime,
    normalize_umo_for_workspace,
    session_temp_roots,
)

_COMPUTER_RUNTIME_TOOL_CONFIG = {
    "provider_settings.computer_use_runtime": "local",
}


def _remote_basename(path: str) -> str:
    # Display names may come from POSIX or Windows path spellings; normalize
    # separators without interpreting the path against the host filesystem.
    return path.replace("\\", "/").rstrip("/").split("/")[-1]


def _restricted_env_path_labels(umo: str, *, include_plugin_skills: bool) -> list[str]:
    """Labels for the allowed directories in a restricted, non-admin local environment."""
    normalized_umo = normalize_umo_for_workspace(umo)
    labels = [
        "data/skills",
    ]
    if include_plugin_skills:
        labels.extend(("data/plugins/*/skills", "builtin_stars/*/skills"))
    labels.extend(
        [
            f"data/workspaces/{normalized_umo}",
            *(str(root) for root in session_temp_roots(umo)),
        ]
    )
    return labels


def _workspace_root(umo: str) -> Path:
    normalized_umo = normalize_umo_for_workspace(umo)
    return (Path(computer_util.get_astrbot_workspaces_path()) / normalized_umo).resolve(
        strict=False
    )


def _plugin_skill_roots() -> tuple[Path, ...]:
    plugins_root = Path(get_astrbot_plugin_path())
    if not plugins_root.exists():
        return ()
    return tuple(
        (plugin_dir / "skills").resolve(strict=False)
        for plugin_dir in plugins_root.iterdir()
        if plugin_dir.is_dir() and (plugin_dir / "skills").is_dir()
    )


def _builtin_skill_roots() -> tuple[Path, ...]:
    """Return source-owned builtin Star Skill directories without runtime I/O."""
    builtin_root = Path(__file__).resolve().parents[3] / "builtin_stars"
    if not builtin_root.is_dir():
        return ()
    return tuple(
        (star_dir / "skills").resolve(strict=False)
        for star_dir in builtin_root.iterdir()
        if star_dir.is_dir() and (star_dir / "skills").is_dir()
    )


def _read_allowed_roots(umo: str) -> tuple[Path, ...]:
    """Non-admin users can only read files within these directories (and their subdirectories)"""
    return (
        Path(get_astrbot_skills_path()).resolve(strict=False),
        *_plugin_skill_roots(),
        *_builtin_skill_roots(),
        _workspace_root(umo),
        *session_temp_roots(umo),
    )


def _write_allowed_roots(umo: str) -> tuple[Path, ...]:
    """Member writes never target global, plugin, or builtin Skill catalogs."""
    return (
        _workspace_root(umo),
        *session_temp_roots(umo),
    )


def _is_restricted_env(context: ContextWrapper[AstrAgentContext]) -> bool:
    if not is_local_runtime(context):
        return False
    return get_local_permission_policy(context).filesystem_scope != "host"


def _local_deny_rules(
    context: ContextWrapper[AstrAgentContext],
) -> DenyRuleSet:
    """Return deny rules for the caller's resolved Local policy."""
    return DenyRuleSet(get_local_permission_policy(context).filesystem)


def _reject_denied_access(
    rules: DenyRuleSet,
    path: str,
    access: str,
) -> None:
    """Reject a denied path before opening or creating its parent directories."""
    if access not in {"read", "write", "edit"}:
        raise ValueError(f"Unsupported file access mode: {access}.")
    if rules.matches(Path(path), access):  # type: ignore[arg-type]
        raise PermissionError(
            "Access denied by the configured Local filesystem policy."
        )


def _resolve_tool_path(path: str, *, local_env: bool, umo: str) -> str:
    normalized_path = path.strip()
    if not normalized_path:
        return normalized_path
    candidate = Path(normalized_path).expanduser()
    if candidate.is_absolute():
        return str(candidate.resolve(strict=False))
    if local_env:
        return str((_workspace_root(umo) / candidate).resolve(strict=False))
    return normalized_path


def _resolve_user_path(path: str, *, local_env: bool, umo: str) -> Path:
    candidate = Path(path).expanduser()
    if candidate.is_absolute():
        return candidate.resolve(strict=False)
    if local_env:
        return (_workspace_root(umo) / candidate).resolve(strict=False)
    return (Path.cwd() / candidate).resolve(strict=False)


def _is_path_within_allowed_roots(
    path: str,
    *,
    umo: str,
    allowed_roots: tuple[Path, ...],
) -> bool:
    resolved = _resolve_user_path(path, local_env=True, umo=umo)
    return any(
        resolved == allowed_root or resolved.is_relative_to(allowed_root)
        for allowed_root in allowed_roots
    )


def _reject_multi_link_file(path: str) -> None:
    try:
        path_stat = os.stat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PermissionError(
            "Access denied: unable to inspect restricted path link count. "
            f"Blocked path: {path}."
        ) from exc

    if stat.S_ISREG(path_stat.st_mode) and path_stat.st_nlink > 1:
        raise PermissionError(
            "Access denied: file has multiple hard links and may alias content "
            "outside allowed directories. "
            f"Link count: {path_stat.st_nlink}. Blocked path: {path}."
        )


def _normalize_rw_path(
    path: str,
    *,
    restricted: bool,
    local_env: bool,
    umo: str,
    write: bool = False,
) -> str:
    normalized_path = _resolve_tool_path(path, local_env=local_env, umo=umo)
    if not normalized_path:
        raise ValueError("`path` must be a non-empty string.")
    allowed_roots: tuple[Path, ...] = (
        (_write_allowed_roots(umo) if write else _read_allowed_roots(umo))
        if restricted
        else ()
    )
    if restricted and not _is_path_within_allowed_roots(
        normalized_path,
        umo=umo,
        allowed_roots=allowed_roots,
    ):
        allowed = ", ".join(
            _restricted_env_path_labels(umo, include_plugin_skills=not write)
        )
        access = "Write" if write else "Read"
        raise PermissionError(
            f"{access} access is restricted for this user. "
            f"Allowed directories: {allowed}. Blocked path: {normalized_path}."
        )
    if restricted:
        _reject_multi_link_file(normalized_path)
    return normalized_path


def _decode_escaped_text(value: str) -> str:
    """Decode common escaped control sequences used in tool arguments."""
    return (
        value.replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\\r", "\r")
        .replace("\\t", "\t")
    )


@builtin_tool(
    config=_COMPUTER_RUNTIME_TOOL_CONFIG, required_actions=("tool.file_read",)
)
@dataclass
class FileReadTool(FunctionTool):
    name: str = "astrbot_file_read_tool"
    description: str = "read file content. Supports text, image, and PDF (text extraction), docx and epub files."
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path of the file to read. If relative, will be in workspace root.",
                },
                "offset": {
                    "type": "integer",
                    "description": "Optional line offset to start reading from. 0-based index.",
                    "minimum": 0,
                },
                "limit": {
                    "type": "integer",
                    "description": "Optional maximum number of lines to read.",
                    "minimum": 1,
                },
            },
            "required": ["path"],
        }
    )

    def _validate_read_window(
        self,
        offset: int | None,
        limit: int | None,
    ) -> tuple[int | None, int | None]:
        if offset is not None and offset < 0:
            raise ValueError("`offset` must be greater than or equal to 0.")
        if limit is not None and limit < 1:
            raise ValueError("`limit` must be greater than or equal to 1.")
        return offset, limit

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        **kwargs: Any,
    ) -> ToolExecResult:
        path: str = kwargs["path"]
        offset: int | None = kwargs.get("offset", None)
        limit: int | None = kwargs.get("limit", None)
        if permission_error := await check_local_file_permission(context):
            return permission_error
        local_env = is_local_runtime(context)
        restricted = _is_restricted_env(context)
        try:
            normalized_path = (
                _normalize_rw_path(
                    path,
                    restricted=restricted,
                    local_env=local_env,
                    umo=context.context.event.unified_msg_origin,
                )
                if local_env
                else path.strip()
            )
            if not normalized_path:
                raise ValueError("`path` must be a non-empty string.")
            deny_rules = _local_deny_rules(context) if local_env else None
            if deny_rules is not None:
                _reject_denied_access(
                    deny_rules,
                    normalized_path,
                    "read",
                )
            if local_env and os.path.isdir(normalized_path):
                return (
                    f"Error: '{normalized_path}' is a directory, not a file. "
                    "Use a file path instead, or use 'astrbot_execute_shell' to list directory contents."
                )
            offset, limit = self._validate_read_window(offset, limit)
            sb = context.context.context.computer_runtime.get_local_booter()
            file_descriptor = None
            if restricted or (deny_rules is not None and not deny_rules.empty):
                allowed_roots = (
                    _read_allowed_roots(context.context.event.unified_msg_origin)
                    if restricted
                    else (Path(Path(normalized_path).anchor),)
                )
                file_descriptor = open_file_in_allowed_roots(
                    normalized_path,
                    allowed_roots,
                    access="read",
                    deny_policy=(deny_rules.policy if deny_rules is not None else None),
                )
            try:
                return await read_file_tool_result(
                    sb,
                    local_mode=local_env,
                    path=normalized_path,
                    offset=offset,
                    limit=limit,
                    workspace_dir=(
                        str(_workspace_root(context.context.event.unified_msg_origin))
                        if local_env
                        else None
                    ),
                    local_file_descriptor=file_descriptor,
                )
            finally:
                if file_descriptor is not None:
                    os.close(file_descriptor)
        except PermissionError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            logger.error(f"Error reading file: {exc}")
            return f"Error reading file: {exc}"


@builtin_tool(
    config=_COMPUTER_RUNTIME_TOOL_CONFIG, required_actions=("tool.file_write",)
)
@dataclass
class FileWriteTool(FunctionTool):
    name: str = "astrbot_file_write_tool"
    description: str = "Write UTF-8 text content to a file."
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path of the file to write. If relative, will be in workspace root.",
                },
                "content": {
                    "type": "string",
                    "description": "The content to write to the file",
                },
            },
            "required": ["path", "content"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        **kwargs: Any,
    ) -> ToolExecResult:
        path: str = kwargs["path"]
        content: str = kwargs["content"]
        if permission_error := await check_local_file_permission(context):
            return permission_error
        local_env = is_local_runtime(context)
        restricted = _is_restricted_env(context)
        try:
            normalized_path = (
                _normalize_rw_path(
                    path,
                    restricted=restricted,
                    local_env=local_env,
                    umo=context.context.event.unified_msg_origin,
                    write=True,
                )
                if local_env
                else path.strip()
            )
            if not normalized_path:
                raise ValueError("`path` must be a non-empty string.")
            deny_rules = _local_deny_rules(context) if local_env else None
            if deny_rules is not None:
                _reject_denied_access(deny_rules, normalized_path, "write")
            sb = context.context.context.computer_runtime.get_local_booter()
            filesystem = cast(Any, sb.fs)
            file_descriptor = None
            if restricted or (deny_rules is not None and not deny_rules.empty):
                allowed_roots = (
                    _write_allowed_roots(context.context.event.unified_msg_origin)
                    if restricted
                    else (Path(Path(normalized_path).anchor),)
                )
                file_descriptor = open_file_in_allowed_roots(
                    normalized_path,
                    allowed_roots,
                    access="write",
                    create_parents=True,
                    deny_policy=(deny_rules.policy if deny_rules is not None else None),
                )
            try:
                result = await filesystem.write_file(
                    path=normalized_path,
                    content=content,
                    mode="w",
                    encoding="utf-8",
                    **(
                        {"file_descriptor": file_descriptor}
                        if file_descriptor is not None
                        else {}
                    ),
                )
            finally:
                if file_descriptor is not None:
                    os.close(file_descriptor)
            if not result.get("success", False):
                error_detail = str(result.get("error", "") or "").strip()
                return (
                    "Error writing file: "
                    f"{error_detail or 'unknown filesystem write error'}"
                )
            return f"File written successfully: {normalized_path}"
        except PermissionError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            logger.error(f"Error writing file: {exc}")
            return f"Error writing file: {exc}"


@builtin_tool(
    config=_COMPUTER_RUNTIME_TOOL_CONFIG, required_actions=("tool.file_write",)
)
@dataclass
class FileEditTool(FunctionTool):
    name: str = "astrbot_file_edit_tool"
    description: str = "Editing files."
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path of the file to edit. If relative, will be in workspace root.",
                },
                "old": {
                    "type": "string",
                    "description": "The exact old text to replace.",
                },
                "new": {
                    "type": "string",
                    "description": "The replacement text.",
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "Whether to replace all matches. Defaults to false.",
                },
            },
            "required": ["path", "old", "new"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        **kwargs: Any,
    ) -> ToolExecResult:
        path: str = kwargs["path"]
        old: str = kwargs["old"]
        new: str = kwargs["new"]
        replace_all: bool = kwargs.get("replace_all", False)
        if not old:
            return "Error: `old` must be a non-empty string."
        if permission_error := await check_local_file_permission(context):
            return permission_error
        umo = str(context.context.event.unified_msg_origin)
        local_env = is_local_runtime(context)
        restricted = _is_restricted_env(context)
        try:
            normalized_path = (
                _normalize_rw_path(
                    path,
                    restricted=restricted,
                    local_env=local_env,
                    umo=umo,
                    write=True,
                )
                if local_env
                else path.strip()
            )
            if not normalized_path:
                raise ValueError("`path` must be a non-empty string.")
            deny_rules = _local_deny_rules(context) if local_env else None
            if deny_rules is not None:
                _reject_denied_access(deny_rules, normalized_path, "edit")
            attempts = [(old, new)]
            decoded = (_decode_escaped_text(old), _decode_escaped_text(new))
            if decoded != (old, new):
                attempts.append(decoded)
            sb = context.context.context.computer_runtime.get_local_booter()
            filesystem = cast(Any, sb.fs)
            file_descriptor = None
            if restricted or (deny_rules is not None and not deny_rules.empty):
                allowed_roots = (
                    _write_allowed_roots(umo)
                    if restricted
                    else (Path(Path(normalized_path).anchor),)
                )
                file_descriptor = open_file_in_allowed_roots(
                    normalized_path,
                    allowed_roots,
                    access="edit",
                    deny_policy=(deny_rules.policy if deny_rules is not None else None),
                )
            try:
                result = {"success": False}
                extra = (
                    {"file_descriptor": file_descriptor}
                    if file_descriptor is not None
                    else {}
                )
                for old_string, new_string in attempts:
                    result = await filesystem.edit_file(
                        path=normalized_path,
                        old_string=old_string,
                        new_string=new_string,
                        replace_all=replace_all,
                        encoding="utf-8",
                        **extra,
                    )
                    if result.get("success", False):
                        break
            finally:
                if file_descriptor is not None:
                    os.close(file_descriptor)
            if not result.get("success", False):
                error_detail = str(result.get("error", "") or "").strip()
                return (
                    "Error editing file: "
                    f"{error_detail or 'unknown filesystem edit error'}"
                )
            replacements = int(result.get("replacements", 0) or 0)
            mode_text = "all matches" if replace_all else "first match"
            return (
                f"Edited {normalized_path}. "
                f"Replaced {replacements} occurrence(s) using {mode_text} mode."
            )
        except PermissionError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            logger.error(f"Error editing file: {exc}")
            return f"Error editing file: {exc}"


@builtin_tool(
    config=_COMPUTER_RUNTIME_TOOL_CONFIG, required_actions=("tool.file_read",)
)
@dataclass
class GrepTool(FunctionTool):
    name: str = "astrbot_grep_tool"
    description: str = "Search and read file contents using ripgrep."
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "The expression pattern to search for in file contents.",
                },
                "path": {
                    "type": "string",
                    "description": "File or directory to search in (rg PATH). If relative, will be in workspace root.",
                },
                "glob": {
                    "type": "string",
                    "description": "Optional glob filter such as `*.py`, `*.{ts,tsx}`.",
                },
                "-A": {
                    "type": "integer",
                    "description": "Number of trailing context lines to include after each match.",
                    "minimum": 0,
                },
                "-B": {
                    "type": "integer",
                    "description": "Number of leading context lines to include before each match.",
                    "minimum": 0,
                },
                "-C": {
                    "type": "integer",
                    "description": "Number of leading and trailing context lines to include around each match.",
                    "minimum": 0,
                },
                "result_limit": {
                    "type": "integer",
                    "description": "Maximum number of result groups returned by the tool. Defaults to 100.",
                    "minimum": 1,
                },
            },
            "required": ["pattern"],
        }
    )

    def _resolve_context_options(
        self,
        after_context: int | None,
        before_context: int | None,
        context: int | None,
    ) -> tuple[int | None, int | None]:
        if context is not None and context < 0:
            raise ValueError("`-C` must be greater than or equal to 0.")
        if after_context is not None and after_context < 0:
            raise ValueError("`-A` must be greater than or equal to 0.")
        if before_context is not None and before_context < 0:
            raise ValueError("`-B` must be greater than or equal to 0.")

        resolved_after = context if after_context is None else after_context
        resolved_before = context if before_context is None else before_context
        return resolved_after, resolved_before

    def _split_output_groups(self, output: str, *, has_context: bool) -> list[str]:
        if not output.strip():
            return []

        if not has_context:
            return [f"{line}\n" for line in output.splitlines() if line.strip()]

        groups: list[str] = []
        current: list[str] = []

        for line in output.splitlines(keepends=True):
            if line.strip() == "--":
                if current:
                    groups.append("".join(current))
                    current = []
                continue
            if not line.strip():
                continue
            current.append(line)

        if current:
            groups.append("".join(current))
        return groups

    def _apply_result_limit(
        self,
        output: str,
        *,
        result_limit: int,
        has_context: bool,
    ) -> str:
        if result_limit < 1:
            raise ValueError("`result_limit` must be greater than or equal to 1.")

        groups = self._split_output_groups(output, has_context=has_context)
        if len(groups) <= result_limit:
            return output if output.strip() else "No matches found."

        limited_output = "".join(groups[:result_limit]).rstrip()
        return f"{limited_output}\n\n[Truncated to first {result_limit} result groups.]"

    def _normalize_search_paths(
        self,
        path: str | None,
        *,
        restricted: bool,
        local_env: bool,
        umo: str,
    ) -> list[str]:
        requested_path = path.strip() if isinstance(path, str) else ""
        normalized = (
            [_resolve_tool_path(requested_path, local_env=local_env, umo=umo)]
            if requested_path
            else []
        )
        if not normalized:
            if restricted:
                return [str(root) for root in _read_allowed_roots(umo)]
            if local_env:
                return [str(_workspace_root(umo))]
            return ["."]

        if restricted:
            disallowed = [
                path
                for path in normalized
                if not _is_path_within_allowed_roots(
                    path,
                    umo=umo,
                    allowed_roots=_read_allowed_roots(umo),
                )
            ]
            if disallowed:
                allowed = ", ".join(
                    _restricted_env_path_labels(umo, include_plugin_skills=True)
                )
                blocked = ", ".join(disallowed)
                raise PermissionError(
                    "Read access is restricted for this user. "
                    f"Allowed directories: {allowed}. Blocked paths: {blocked}."
                )
            for path in normalized:
                _reject_multi_link_file(path)

        return normalized

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        **kwargs: Any,
    ) -> ToolExecResult:
        pattern: str = kwargs["pattern"]
        path: str | None = kwargs.get("path", None)
        glob: str | None = kwargs.get("glob", None)
        result_limit: int = kwargs.get("result_limit", 100)
        normalized_pattern = pattern.strip()
        if not normalized_pattern:
            return "Error: `pattern` must be a non-empty string."
        if permission_error := await check_local_file_permission(context):
            return permission_error

        local_env = is_local_runtime(context)
        restricted = _is_restricted_env(context)
        try:
            search_paths = (
                self._normalize_search_paths(
                    path,
                    restricted=restricted,
                    local_env=local_env,
                    umo=context.context.event.unified_msg_origin,
                )
                if local_env
                else ([path.strip()] if path and path.strip() else ["."])
            )
            after_context, before_context = self._resolve_context_options(
                kwargs.get("-A"),
                kwargs.get("-B"),
                kwargs.get("-C"),
            )
            has_context = (after_context or 0) > 0 or (before_context or 0) > 0
            sb = context.context.context.computer_runtime.get_local_booter()
            contents: list[str] = []
            filesystem = cast(Any, sb.fs)
            deny_rules = _local_deny_rules(context) if local_env else None
            for search_path in search_paths:
                spec = None
                if local_env and deny_rules is not None and not deny_rules.empty:
                    search_root = Path(search_path)
                    if not search_root.is_dir():
                        search_root = search_root.parent
                    grep_policy = replace(
                        get_local_permission_policy(context).sandbox,
                        network=LocalNetworkPolicy(mode="off"),
                        unix_sockets=LocalUnixSocketPolicy(mode="deny"),
                    )
                    spec = SandboxSpec(
                        workspace=search_root,
                        policy=grep_policy,
                        workspace_writable=False,
                    )
                result = await filesystem.search_files(
                    pattern=normalized_pattern,
                    path=search_path,
                    glob=glob,
                    after_context=after_context,
                    before_context=before_context,
                    spec=spec,
                    **({"reject_multi_link_files": True} if restricted else {}),
                )
                if not result.get("success", False):
                    error_detail = str(result.get("error", "") or "").strip()
                    logger.error("GrepTool search failed: %s", error_detail)
                    return (
                        "Error searching files: "
                        f"{error_detail or 'unknown filesystem search error'}"
                    )
                content = str(result.get("content", "") or "")
                if content:
                    contents.append(content)

            return self._apply_result_limit(
                "".join(contents),
                result_limit=result_limit,
                has_context=has_context,
            )
        except PermissionError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            logger.error(f"Error searching files: {exc}")
            return f"Error searching files: {exc}"
