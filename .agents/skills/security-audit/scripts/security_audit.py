#!/usr/bin/env python3
"""Manage and validate a security-audit run under .tmp/security-audit/.

Commands:
    init      create a run directory with metadata, ledger, and findings files
    status    summarize the latest or selected run
    validate  check metadata, coverage-ledger.json, and findings.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
EXECUTION_POLICY = "sandboxed-source-and-local-only"
PROFILES = ("quick", "standard", "deep")
RUN_STATUSES = ("in_progress", "complete", "incomplete")
UNIT_STATUSES = (
    "planned",
    "in_progress",
    "blocked",
    "covered",
    "candidate",
    "deferred",
    "not_applicable",
    "out_of_scope",
)
UNOWNED_STATUSES = ("planned", "deferred", "not_applicable", "out_of_scope")
ATTEMPT_STATUSES = ("blocked", "covered", "candidate")
PRIOR_STATUSES = (
    "new",
    "none",
    "prior_confirmed_same_source",
    "prior_confirmed_changed_source",
    "prior_needs_validation",
    "prior_deferred",
    "prior_blocked",
    "prior_out_of_scope",
    "prior_covered_same_source",
    "prior_covered_changed_source",
    "prior_rejected_claim_changed",
)
CHECK_METHODS = ("source", "local")
SEVERITIES = ("informational", "low", "medium", "high", "critical")
SEVERITY_RANK = {name: rank for rank, name in enumerate(SEVERITIES)}
CONFIDENCES = ("low", "medium", "high")
TRACE_KINDS = ("entrypoint", "propagation", "sink")
CONDITION_KINDS = (
    "authentication_level",
    "authorization_role",
    "user_interaction",
    "system_configuration",
    "network_routing",
    "environmental_dependency",
    "data_state",
    "timing_dependency",
    "third_party_dependency",
)

CONFIRMED_FIELDS = frozenset(
    {
        "verdict",
        "fingerprint",
        "title",
        "description",
        "root_cause",
        "intended_behavior",
        "trace",
        "evidence",
        "conditions",
        "execution",
        "remediation",
        "severity",
        "confidence",
    }
)
NEEDS_FIELDS = frozenset(
    {
        "verdict",
        "fingerprint",
        "title",
        "description",
        "claimed_root_cause",
        "trace",
        "evidence",
        "blockers",
        "validation_plan",
    }
)
REJECTED_FIELDS = frozenset(
    {
        "verdict",
        "fingerprint",
        "title",
        "description",
        "claimed_root_cause",
        "trace",
        "evidence",
        "reason",
    }
)

REF_FIELDS = ("surface", "boundary", "subsystem", "attack_class")
CANONICAL_REF_FIELDS = frozenset({*REF_FIELDS, "lifecycle"})
UNIT_REQUIRED = (
    "coverage_id",
    "canonical_refs",
    "surface",
    "boundary",
    "subsystem",
    "attack_class",
    "starting_paths",
    "status",
    "agent_id",
    "reviewed_paths",
    "checks",
    "result_fingerprints",
    "unresolved",
)
ATTEMPT_REQUIRED = (*UNIT_REQUIRED, "wave", "reassignment_reason")
LEGACY_UNIT_FIELDS = ("selected_companion_blocks", "ordinary_attack_class_block")
CHECK_FIELDS = frozenset(
    {"agent_id", "reviewed_paths", "invariant", "method", "result", "artifact"}
)
SOURCE_REF_FIELDS = frozenset(
    {"sha", "dirty", "modified_paths", "modified_paths_omitted"}
)
TRACE_FIELDS = frozenset({"kind", "file", "line", "scope", "description"})
EVIDENCE_FIELDS = frozenset({"file", "line", "description"})
CONDITION_FIELDS = frozenset({"kind", "description"})
EXECUTION_FIELDS = frozenset(
    {"attacker_perspective", "payloads", "instructions", "observed_result"}
)
REMEDIATION_FIELDS = frozenset({"strategy", "code_changes"})
CODE_CHANGE_FIELDS = frozenset({"file_name", "fixed_code"})
SEVERITY_FIELDS = frozenset({"likelihood", "impact", "overall_severity"})
SEVERITY_SCORE_FIELDS = frozenset({"score", "reason"})
CONFIDENCE_FIELDS = frozenset({"score", "reason"})
PLAN_FIELDS = frozenset({"local", "deployment"})
EXCLUDED_BLOCK_FIELDS = frozenset({"block", "reason"})

FINGERPRINT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]*$")
AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
BLOCK_REF_RE = re.compile(r"^[A-Za-z0-9._/-]+\.md#[A-Za-z0-9._-]+$")
WINDOWS_RESERVED_NAME_RE = re.compile(
    r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])$",
    re.IGNORECASE,
)
WINDOWS_RESERVED_COMPONENT_RE = re.compile(
    r"^(?:con|prn|aux|nul|clock\$|conin\$|conout\$|com[1-9\u00b9\u00b2\u00b3]"
    r"|lpt[1-9\u00b9\u00b2\u00b3])(?:\.|$)",
    re.IGNORECASE,
)

# Unicode DerivedCoreProperties.txt Default_Ignorable_Code_Point ranges.
DEFAULT_IGNORABLE_RANGES = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_SOURCE_FILE_BYTES = 64 * 1024 * 1024
MAX_UNITS = 10_000
MAX_FINDINGS = 1_000
MAX_LIST_ITEMS = 1_000
MAX_OBJECT_FIELDS = 1_000
MAX_TOTAL_VALUES = 500_000
MAX_ATTEMPTS = 1_000
MAX_MODIFIED_PATHS = 256
MAX_DEPTH = 64
MAX_ERRORS = 100
MAX_TEXT_LENGTH = 4096
MAX_CANONICAL_REF_LENGTH = 1024
MAX_COVERAGE_ID_LENGTH = 65_536
MAX_SOURCE_LINE = 2_147_483_647
MAX_DIAGNOSTIC_STRING_LENGTH = 256


class SecurityAuditError(ValueError):
    """Raised for invalid run state or input."""


class DuplicateKeyError(ValueError):
    """Raised by the JSON object hook when an object repeats a key."""


def now_utc() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "AGENTS.md").is_file():
            return parent
    raise SecurityAuditError("could not locate the AstrBot checkout root")


def run_git(root: Path, *arguments: str, strip: bool = True) -> str:
    try:
        output = subprocess.run(
            ["git", "-C", str(root), *arguments],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", "") or "git command failed"
        raise SecurityAuditError(str(detail).strip()) from exc
    return output.strip() if strip else output


def runs_root(root: Path) -> Path:
    return root / ".tmp" / "security-audit"


def is_default_ignorable(character: str) -> bool:
    code = ord(character)
    return any(low <= code <= high for low, high in DEFAULT_IGNORABLE_RANGES)


def is_unsafe_text_character(character: str) -> bool:
    return is_default_ignorable(character) or unicodedata.category(character) in {
        "Cc",
        "Cf",
        "Cs",
        "Zl",
        "Zp",
    }


def has_valid_unicode_scalars(value: str) -> bool:
    return all(not 0xD800 <= ord(character) <= 0xDFFF for character in value)


def sanitize_diagnostic(value: str) -> str:
    return "".join(
        f"\\u{ord(character):04x}"
        if ord(character) <= 0xFFFF and is_unsafe_text_character(character)
        else f"\\u{{{ord(character):x}}}"
        if is_unsafe_text_character(character)
        else character
        for character in value
    )


def quote_value(value: Any) -> str:
    if isinstance(value, str):
        clipped = (
            value[:MAX_DIAGNOSTIC_STRING_LENGTH] + "..."
            if len(value) > MAX_DIAGNOSTIC_STRING_LENGTH
            else value
        )
        serialized = json.dumps(clipped, ensure_ascii=False)
    elif value is None or isinstance(value, bool):
        serialized = str(value)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        serialized = str(value)
    else:
        kind = "array" if isinstance(value, list) else type(value).__name__
        serialized = f'"<{kind}>"'
    return sanitize_diagnostic(serialized)


def has_visible_prose(value: str) -> bool:
    if not has_valid_unicode_scalars(value):
        return False
    return any(
        not character.isspace()
        and not is_default_ignorable(character)
        and unicodedata.category(character) not in {"Cc", "Cf"}
        for character in value
    )


def is_visible_text(value: Any, max_length: int = MAX_TEXT_LENGTH) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= max_length
        and value.strip() == value
        and has_visible_prose(value)
    )


def is_canonical_ref(value: Any) -> bool:
    return (
        is_visible_text(value, MAX_CANONICAL_REF_LENGTH)
        and not any(is_unsafe_text_character(char) for char in value)
        and unicodedata.normalize("NFC", value) == value
    )


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError(key)
        result[key] = value
    return result


def _open_input_bytes(path: Path) -> bytes:
    if path.is_symlink():
        raise SecurityAuditError(f"{path.name} must not be a symlink")
    if not path.exists():
        raise SecurityAuditError(f"missing {path.name}")
    flags = os.O_RDONLY
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    non_block = getattr(os, "O_NONBLOCK", 0)
    try:
        before = path.lstat()
        descriptor = os.open(path, flags | no_follow | non_block)
    except OSError as exc:
        raise SecurityAuditError(
            f"{path.name} must be a readable regular file"
        ) from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise SecurityAuditError(f"{path.name} must be a regular file")
        if no_follow == 0 and (
            info.st_ino == 0
            or (before.st_dev not in (0, info.st_dev))
            or info.st_ino != before.st_ino
        ):
            raise SecurityAuditError(f"{path.name} changed while it was opened")
        if info.st_size > MAX_FILE_BYTES:
            raise SecurityAuditError(f"{path.name} exceeds {MAX_FILE_BYTES} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, 64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise SecurityAuditError(f"{path.name} exceeds {MAX_FILE_BYTES} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def document_structure_errors(
    value: Any, *, top_level_limit: int = MAX_UNITS
) -> list[str]:
    """Check depth, collection bounds, and total values without recursing."""
    errors: list[str] = []
    stack: list[tuple[Any, int, str, bool]] = [(value, 1, "$", True)]
    visited = 0
    while stack:
        item, depth, location, is_root = stack.pop()
        visited += 1
        if visited > MAX_TOTAL_VALUES:
            errors.append(f"$: exceeds {MAX_TOTAL_VALUES} total value limit")
            return errors
        if depth > MAX_DEPTH:
            errors.append(f"$: exceeds {MAX_DEPTH} nesting levels")
            return errors
        if isinstance(item, dict):
            if len(item) > MAX_OBJECT_FIELDS:
                errors.append(
                    f"{location}: exceeds {MAX_OBJECT_FIELDS} object field limit"
                )
                return errors
            stack.extend((child, depth + 1, location, False) for child in item.values())
        elif isinstance(item, list):
            limit = top_level_limit if is_root else MAX_LIST_ITEMS
            if len(item) > limit:
                errors.append(f"{location}: exceeds {limit} item array limit")
                return errors
            stack.extend(
                (child, depth + 1, location, False) for child in reversed(item)
            )
    return errors


def load_json(path: Path) -> Any:
    contents = _open_input_bytes(path)
    try:
        text = contents.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecurityAuditError(f"{path.name} is not valid UTF-8") from exc
    try:
        value = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except DuplicateKeyError as exc:
        raise SecurityAuditError(
            f"{path.name}: invalid JSON (duplicate object key {quote_value(str(exc))})"
        ) from exc
    except (json.JSONDecodeError, RecursionError) as exc:
        raise SecurityAuditError(f"{path.name}: invalid JSON") from exc
    top_level_limit = MAX_FINDINGS if path.name == "findings.json" else MAX_UNITS
    structure_errors = document_structure_errors(value, top_level_limit=top_level_limit)
    if structure_errors:
        raise SecurityAuditError(f"{path.name}: {structure_errors[0]}")
    return value


def json_depth(value: Any) -> int:
    """Return the nesting depth without recursing, so deep input cannot crash."""
    deepest = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children: Any = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > deepest:
            deepest = depth
        if deepest > MAX_DEPTH:
            return deepest
        stack.extend((child, depth + 1) for child in children)
    return deepest


def safe_run_name(value: Any) -> bool:
    return (
        isinstance(value, str)
        and RUN_ID_RE.fullmatch(value) is not None
        and WINDOWS_RESERVED_NAME_RE.fullmatch(value) is None
        and value.rstrip(". ") == value
    )


def resolve_run_dir(root: Path, explicit: str | None) -> Path:
    base = runs_root(root).resolve()
    if explicit:
        candidate = Path(explicit).expanduser()
        resolved = (
            candidate if candidate.is_absolute() else base / candidate
        ).resolve()
        if not resolved.is_relative_to(base):
            raise SecurityAuditError(
                "--run-dir must resolve inside .tmp/security-audit"
            )
        if not resolved.is_dir():
            raise SecurityAuditError(f"run directory does not exist: {resolved}")
        return resolved
    pointer = base / "LATEST"
    if pointer.is_file():
        name = pointer.read_text(encoding="utf-8").strip()
        if safe_run_name(name) and (base / name).is_dir():
            return (base / name).resolve()
    candidates = sorted(
        (path for path in base.glob("run-*") if path.is_dir()),
        key=lambda path: path.stat().st_mtime,
    )
    if not candidates:
        raise SecurityAuditError(
            "no security-audit run found under .tmp/security-audit"
        )
    return candidates[-1].resolve()


def next_run_id(base: Path) -> str:
    numbers = []
    for path in base.glob("run-*"):
        suffix = path.name.removeprefix("run-")
        if suffix.isdigit():
            numbers.append(int(suffix))
    return f"run-{max(numbers, default=0) + 1}"


def add_error(errors: list[str], message: str) -> None:
    if len(errors) < MAX_ERRORS:
        errors.append(sanitize_diagnostic(message))


def is_visible(value: Any) -> bool:
    return isinstance(value, str) and is_visible_text(value)


def path_problem(value: Any) -> str | None:
    """Explain why a value is not a safe repository-relative path, else None."""
    if not isinstance(value, str):
        return "must be a string"
    if not value.strip():
        return "must be a nonempty repository-relative path"
    if not has_valid_unicode_scalars(value):
        return "must contain only valid Unicode scalar values"
    if value != value.strip():
        return f"must not start or end with whitespace: {quote_value(value)}"
    if "\\" in value or ":" in value:
        return f"must be repository-relative, not a Windows path: {quote_value(value)}"
    if value.startswith(("/", "~")):
        return f"must be repository-relative: {quote_value(value)}"
    if any(is_unsafe_text_character(character) for character in value):
        return f"must not contain control or invisible characters: {quote_value(value)}"
    for segment in value.split("/"):
        if segment in {"", ".", ".."}:
            return f"has an unsafe path segment: {quote_value(value)}"
        if segment.rstrip(". ") != segment:
            return f"has a segment with a trailing dot or space: {quote_value(value)}"
        if WINDOWS_RESERVED_COMPONENT_RE.match(segment):
            return f"has a Windows reserved device name: {quote_value(value)}"
    return None


def check_string(
    value: Any,
    where: str,
    errors: list[str],
    *,
    allow_empty: bool = False,
    max_length: int = MAX_TEXT_LENGTH,
) -> bool:
    if not isinstance(value, str):
        add_error(errors, f"{where} must be a string")
        return False
    if not has_valid_unicode_scalars(value):
        add_error(errors, f"{where} must contain only valid Unicode scalar values")
        return False
    if len(value) > max_length:
        add_error(errors, f"{where} must be at most {max_length} characters")
        return False
    if value.strip() != value:
        add_error(errors, f"{where} must not start or end with whitespace")
        return False
    if not allow_empty and not has_visible_prose(value):
        add_error(errors, f"{where} must contain visible text")
        return False
    return True


def check_int(
    value: Any,
    where: str,
    errors: list[str],
    *,
    minimum: int = 1,
    maximum: int | None = None,
) -> bool:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        add_error(errors, f"{where} must be an integer >= {minimum}")
        return False
    if maximum is not None and value > maximum:
        add_error(errors, f"{where} must be an integer <= {maximum}")
        return False
    return True


def check_list_bound(value: list[Any], where: str, errors: list[str]) -> None:
    if len(value) > MAX_LIST_ITEMS:
        add_error(errors, f"{where} exceeds {MAX_LIST_ITEMS} entries")


def check_rel_path(value: Any, where: str, errors: list[str]) -> bool:
    problem = path_problem(value)
    if problem is not None:
        add_error(errors, f"{where} {problem}")
        return False
    return True


def check_paths(
    value: Any,
    where: str,
    errors: list[str],
    *,
    nonempty: bool,
) -> list[str] | None:
    if not isinstance(value, list):
        add_error(errors, f"{where} must be a list")
        return None
    if nonempty and not value:
        add_error(errors, f"{where} must not be empty")
    check_list_bound(value, where, errors)
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not check_rel_path(item, f"{where}[{index}]", errors):
            continue
        if item in seen:
            add_error(errors, f"{where} contains duplicate {item!r}")
        seen.add(item)
    return value


def check_exact_fields(
    payload: Any,
    expected: frozenset[str],
    where: str,
    errors: list[str],
) -> bool:
    if not isinstance(payload, dict):
        add_error(errors, f"{where} must be an object")
        return False
    missing = sorted(expected - payload.keys())
    extra = sorted(payload.keys() - expected)
    if missing:
        add_error(errors, f"{where} is missing {', '.join(missing)}")
    if extra:
        add_error(errors, f"{where} has unexpected {', '.join(extra)}")
    return not missing and not extra


def check_agent_id(value: Any, where: str, errors: list[str]) -> bool:
    if not isinstance(value, str) or not AGENT_ID_RE.fullmatch(value):
        add_error(errors, f"{where} must be a lowercase canonical agent id")
        return False
    if WINDOWS_RESERVED_NAME_RE.fullmatch(value):
        add_error(errors, f"{where} must not be a Windows reserved device name")
        return False
    return True


def check_fingerprint(value: Any, where: str, errors: list[str]) -> bool:
    if not isinstance(value, str) or not FINGERPRINT_RE.fullmatch(value):
        add_error(errors, f"{where} must match {FINGERPRINT_RE.pattern}")
        return False
    return True


def check_block_ref(value: Any, where: str, errors: list[str]) -> bool:
    if not isinstance(value, str) or not BLOCK_REF_RE.fullmatch(value):
        add_error(errors, f"{where} must name a reference block as FILE.md#section")
        return False
    return True


def validate_source_ref(source_ref: Any, errors: list[str]) -> None:
    if not check_exact_fields(source_ref, SOURCE_REF_FIELDS, "source_ref", errors):
        return
    if not isinstance(source_ref["sha"], str) or not SHA_RE.fullmatch(
        source_ref["sha"]
    ):
        add_error(errors, "source_ref.sha must be a git object name")
    dirty = source_ref["dirty"]
    if not isinstance(dirty, bool):
        add_error(errors, "source_ref.dirty must be a boolean")
        dirty = None
    paths = source_ref["modified_paths"]
    recorded: list[str] | None = None
    if not isinstance(paths, list):
        add_error(errors, "source_ref.modified_paths must be a list")
    else:
        recorded = [item for item in paths if isinstance(item, str)]
        if len(paths) > MAX_MODIFIED_PATHS:
            add_error(
                errors, f"source_ref.modified_paths exceeds {MAX_MODIFIED_PATHS} paths"
            )
        for index, item in enumerate(paths):
            check_rel_path(item, f"source_ref.modified_paths[{index}]", errors)
        if recorded != sorted(recorded):
            add_error(errors, "source_ref.modified_paths must be sorted")
        if len(recorded) != len(set(recorded)):
            add_error(errors, "source_ref.modified_paths must not repeat a path")
    omitted = source_ref["modified_paths_omitted"]
    if not check_int(omitted, "source_ref.modified_paths_omitted", errors, minimum=0):
        omitted = None
    if recorded is not None and dirty is True and not recorded and not omitted:
        add_error(errors, "a dirty source_ref must record its modified paths")
    if dirty is False and (recorded or omitted):
        add_error(errors, "a clean source_ref must not record modified paths")


def validate_metadata(meta: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(meta, dict):
        return ["run-metadata.json must be an object"]
    if meta.get("schema_version") != SCHEMA_VERSION:
        add_error(errors, "run-metadata.json has unsupported schema_version")
    run_id = meta.get("run_id")
    if not isinstance(run_id, str) or not safe_run_name(run_id):
        add_error(errors, "run_id must match a safe run directory name")
    check_string(meta.get("repo"), "repo", errors)
    check_string(meta.get("target"), "target", errors)
    validate_source_ref(meta.get("source_ref"), errors)
    if meta.get("profile") not in PROFILES:
        add_error(errors, f"profile must be one of {', '.join(PROFILES)}")
    check_paths(meta.get("scope_paths"), "scope_paths", errors, nonempty=False)
    budget = meta.get("budget")
    if budget is not None and (
        not isinstance(budget, int) or isinstance(budget, bool) or budget < 1
    ):
        add_error(errors, "budget must be null or a positive integer")
    if meta.get("execution_policy") != EXECUTION_POLICY:
        add_error(errors, f"execution_policy must be {EXECUTION_POLICY!r}")
    prior_runs = meta.get("prior_runs")
    if not isinstance(prior_runs, list):
        add_error(errors, "prior_runs must be a list")
    else:
        for index, item in enumerate(prior_runs):
            check_string(item, f"prior_runs[{index}]", errors)
    status = meta.get("run_status")
    if status not in RUN_STATUSES:
        add_error(errors, f"run_status must be one of {', '.join(RUN_STATUSES)}")
    if status == "incomplete":
        check_string(meta.get("incomplete_reason"), "incomplete_reason", errors)
    created = meta.get("created_at_utc")
    if not isinstance(created, str) or not ISO_RE.fullmatch(created):
        add_error(errors, "created_at_utc must be a UTC ISO timestamp")
    return errors


def artifact_file_problem(artifact: str, run_dir: Path) -> str | None:
    """Return why the artifact is not a regular file below run_dir, else None."""
    current = run_dir
    segments = artifact.split("/")
    for index, segment in enumerate(segments):
        current = current / segment
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return f"artifact does not exist: {artifact}"
        except OSError:
            return f"artifact could not be checked: {artifact}"
        if stat.S_ISLNK(info.st_mode):
            return f"artifact must not be or pass through a symlink: {artifact}"
        if index == len(segments) - 1 and not stat.S_ISREG(info.st_mode):
            return f"artifact must be a regular file: {artifact}"
    return None


def check_artifact_exists(
    artifacts: list[str], run_dir: Path | None, where: str, errors: list[str]
) -> None:
    if run_dir is None:
        return
    for artifact in artifacts:
        problem = artifact_file_problem(artifact, run_dir)
        if problem is not None:
            add_error(errors, f"{where} {problem}")


def collect_artifacts(payload: Any) -> list[str]:
    artifacts: list[str] = []
    if not isinstance(payload, dict):
        return artifacts
    checks = payload.get("checks")
    if not isinstance(checks, list):
        return artifacts
    for check in checks:
        if isinstance(check, dict) and isinstance(check.get("artifact"), str):
            artifacts.append(check["artifact"])
    return artifacts


def ref_signature(payload: Any) -> tuple[Any, ...] | None:
    if not isinstance(payload, dict):
        return None
    refs = payload.get("canonical_refs")
    if not isinstance(refs, dict):
        return None
    return tuple(refs.get(key) for key in (*REF_FIELDS, "lifecycle"))


def validate_refs_and_labels(
    payload: dict[str, Any], where: str, errors: list[str]
) -> None:
    """canonical_refs is the single source of truth; labels must copy it."""
    refs = payload.get("canonical_refs")
    if not isinstance(refs, dict):
        add_error(errors, f"{where}.canonical_refs must be an object")
        return
    unexpected = sorted(set(refs) - CANONICAL_REF_FIELDS)
    if unexpected:
        add_error(
            errors, f"{where}.canonical_refs has unexpected {', '.join(unexpected)}"
        )
    for field in REF_FIELDS:
        if field not in refs:
            add_error(errors, f"{where}.canonical_refs is missing {field}")
    for field in ("lifecycle",):
        if (field in refs) != (field in payload):
            add_error(
                errors,
                f"{where}.{field} and canonical_refs.{field} must appear together",
            )
    for field in CANONICAL_REF_FIELDS & set(refs):
        ref_value = refs[field]
        if not is_canonical_ref(ref_value):
            add_error(
                errors,
                f"{where}.canonical_refs.{field} must be an NFC canonical "
                f"reference of at most {MAX_CANONICAL_REF_LENGTH} characters",
            )
        if field not in payload:
            add_error(errors, f"{where}.{field} must copy canonical_refs.{field}")
        elif payload[field] != ref_value:
            add_error(errors, f"{where}.{field} must equal canonical_refs.{field}")


def validate_check(check: Any, where: str, errors: list[str]) -> None:
    if not check_exact_fields(check, CHECK_FIELDS, where, errors):
        return
    check_agent_id(check["agent_id"], f"{where}.agent_id", errors)
    check_paths(
        check["reviewed_paths"], f"{where}.reviewed_paths", errors, nonempty=True
    )
    check_string(check["invariant"], f"{where}.invariant", errors)
    method = check["method"]
    if method not in CHECK_METHODS:
        add_error(errors, f"{where}.method must be source or local")
    check_string(check["result"], f"{where}.result", errors)
    artifact = check["artifact"]
    if method == "source":
        if artifact is not None:
            add_error(errors, f"{where}.artifact must be null for source checks")
        return
    if method != "local":
        return
    if not check_rel_path(artifact, f"{where}.artifact", errors):
        return
    agent_id = check["agent_id"]
    prefix = f"agents/{agent_id}/artifacts/"
    if not isinstance(agent_id, str) or not artifact.startswith(prefix):
        add_error(errors, f"{where}.artifact must be under {prefix}")
        return
    remainder = artifact[len(prefix) :]
    if not remainder.strip("/"):
        add_error(errors, f"{where}.artifact must name a file")


def validate_evidence_state(
    unit: dict[str, Any], where: str, errors: list[str]
) -> None:
    status = unit.get("status")
    agent_id = unit.get("agent_id")
    reviewed = unit.get("reviewed_paths")
    checks = unit.get("checks")
    fingerprints = unit.get("result_fingerprints")
    unresolved = unit.get("unresolved")
    for key, value in (
        ("reviewed_paths", reviewed),
        ("checks", checks),
        ("result_fingerprints", fingerprints),
        ("unresolved", unresolved),
    ):
        if not isinstance(value, list):
            add_error(errors, f"{where}.{key} must be a list")
            return
        check_list_bound(value, f"{where}.{key}", errors)

    if status in UNOWNED_STATUSES:
        if agent_id is not None:
            add_error(errors, f"{where}.agent_id must be null for {status}")
        for key in ("reviewed_paths", "checks", "result_fingerprints"):
            if unit[key]:
                add_error(errors, f"{where}.{key} must be empty for {status}")
        if status == "planned":
            if unresolved:
                add_error(errors, f"{where}.unresolved must be empty for planned")
        elif not unresolved:
            add_error(errors, f"{where}.unresolved needs a reason for {status}")
        return

    if agent_id is None:
        add_error(errors, f"{where}.agent_id is required for {status}")
    else:
        check_agent_id(agent_id, f"{where}.agent_id", errors)

    if status == "in_progress":
        for key in ("reviewed_paths", "checks", "result_fingerprints", "unresolved"):
            if unit[key]:
                add_error(errors, f"{where}.{key} must be empty while in_progress")
        return

    check_paths(reviewed, f"{where}.reviewed_paths", errors, nonempty=True)
    if not checks:
        add_error(errors, f"{where}.checks must not be empty for {status}")
    union: set[str] = set()
    for index, check in enumerate(checks):
        validate_check(check, f"{where}.checks[{index}]", errors)
        if isinstance(check, dict) and isinstance(check.get("reviewed_paths"), list):
            union.update(
                item for item in check["reviewed_paths"] if isinstance(item, str)
            )
    if isinstance(reviewed, list):
        if set(reviewed) != union:
            add_error(
                errors,
                f"{where}.reviewed_paths must equal the union of check paths",
            )

    seen: set[str] = set()
    for index, fingerprint in enumerate(fingerprints):
        if check_fingerprint(
            fingerprint, f"{where}.result_fingerprints[{index}]", errors
        ):
            if fingerprint in seen:
                add_error(errors, f"{where} has duplicate fingerprint {fingerprint}")
            seen.add(fingerprint)

    if status == "blocked" and not unresolved:
        add_error(errors, f"{where}.unresolved must not be empty for blocked")
    if status == "covered" and unresolved:
        add_error(errors, f"{where}.unresolved must be empty for covered")
    if status in {"blocked", "covered"} and fingerprints:
        add_error(errors, f"{where}.result_fingerprints must be empty for {status}")
    if status == "candidate" and not fingerprints:
        add_error(
            errors, f"{where}.result_fingerprints must not be empty for candidate"
        )


def validate_attempts(
    attempts: Any, unit: dict[str, Any], where: str, errors: list[str]
) -> None:
    """Archived attempts must be independent re-work, not recycled evidence."""
    if attempts is None:
        return
    if not isinstance(attempts, list):
        add_error(errors, f"{where}.attempts must be a list")
        return
    if len(attempts) > MAX_ATTEMPTS:
        add_error(errors, f"{where}.attempts exceeds {MAX_ATTEMPTS} entries")
    live_wave = unit.get("wave")
    live_owner = unit.get("agent_id")
    live_signature = ref_signature(unit)
    live_paths = unit.get("starting_paths")
    live_artifacts = collect_artifacts(unit)
    prior_owners: set[str] = set()
    prior_check_owners: set[str] = set()
    prior_artifacts: set[str] = set()
    previous_wave = 0
    for index, attempt in enumerate(attempts):
        attempt_where = f"{where}.attempts[{index}]"
        if not isinstance(attempt, dict):
            add_error(errors, f"{attempt_where} must be an object")
            continue
        for key in ATTEMPT_REQUIRED:
            if key not in attempt:
                add_error(errors, f"{attempt_where} is missing {key}")
        if "attempts" in attempt:
            add_error(errors, f"{attempt_where} must not nest attempts")
        status = attempt.get("status")
        if status not in ATTEMPT_STATUSES:
            add_error(
                errors, f"{attempt_where}.status must be blocked, covered, or candidate"
            )
        wave = attempt.get("wave")
        if check_int(wave, f"{attempt_where}.wave", errors):
            if wave <= previous_wave:
                add_error(
                    errors,
                    f"{attempt_where}.wave must be strictly increasing across attempts",
                )
            if isinstance(live_wave, int) and wave >= live_wave:
                add_error(errors, f"{attempt_where}.wave must be below the live wave")
            previous_wave = max(previous_wave, wave)
        check_string(
            attempt.get("reassignment_reason"),
            f"{attempt_where}.reassignment_reason",
            errors,
        )
        owner = attempt.get("agent_id")
        if check_agent_id(owner, f"{attempt_where}.agent_id", errors):
            if owner in prior_owners:
                add_error(
                    errors, f"{attempt_where}.agent_id must be fresh for each attempt"
                )
            elif owner in prior_check_owners:
                add_error(
                    errors,
                    f"{attempt_where}.agent_id must keep prior verifier "
                    "evidence in its earlier attempt",
                )
        validate_refs_and_labels(attempt, attempt_where, errors)
        if live_signature is not None and ref_signature(attempt) != live_signature:
            add_error(
                errors, f"{attempt_where}.canonical_refs must match the live unit"
            )
        if isinstance(live_paths, list) and attempt.get("starting_paths") != live_paths:
            add_error(
                errors, f"{attempt_where}.starting_paths must match the live unit"
            )
        validate_evidence_state(attempt, attempt_where, errors)
        attempt_check_owners: set[str] = set()
        checks = attempt.get("checks")
        if isinstance(checks, list):
            for check_index, check in enumerate(checks):
                if not isinstance(check, dict):
                    continue
                check_owner = check.get("agent_id")
                if check_owner in prior_owners:
                    add_error(
                        errors,
                        f"{attempt_where}.checks[{check_index}].agent_id must keep "
                        "earlier evidence with its earlier attempt",
                    )
                elif check_owner in prior_check_owners:
                    add_error(
                        errors,
                        f"{attempt_where}.checks[{check_index}].agent_id must keep "
                        "prior verifier evidence in its earlier attempt",
                    )
                if isinstance(check_owner, str):
                    attempt_check_owners.add(check_owner)
        for artifact in collect_artifacts(attempt):
            if artifact in prior_artifacts:
                add_error(
                    errors,
                    f"{attempt_where} reuses an earlier archived artifact: {artifact}",
                )
            elif artifact in live_artifacts:
                add_error(errors, f"{attempt_where} reuses a live artifact: {artifact}")
            prior_artifacts.add(artifact)
        prior_check_owners.update(attempt_check_owners)
        if isinstance(owner, str):
            prior_owners.add(owner)
    if isinstance(live_owner, str):
        if live_owner in prior_owners or live_owner in prior_check_owners:
            add_error(errors, f"{where}.agent_id must be fresh after a reassignment")
    live_checks = unit.get("checks")
    if isinstance(live_checks, list):
        for check_index, check in enumerate(live_checks):
            if not isinstance(check, dict):
                continue
            check_owner = check.get("agent_id")
            if check_owner in prior_owners:
                add_error(
                    errors,
                    f"{where}.checks[{check_index}].agent_id must keep earlier "
                    "evidence with its archived attempt",
                )
            elif check_owner in prior_check_owners:
                add_error(
                    errors,
                    f"{where}.checks[{check_index}].agent_id must keep prior "
                    "verifier evidence in its archived attempt",
                )
    for artifact in live_artifacts:
        if artifact in prior_artifacts:
            add_error(errors, f"{where} reuses an archived artifact: {artifact}")


def skill_directory() -> Path:
    return Path(__file__).resolve().parent.parent


def block_exists(
    ref: str,
    skill_dir: Path,
    cache: dict[tuple[Path, str], str | None] | None = None,
) -> bool:
    file_part, _, section = ref.partition("#")
    if not file_part or not section:
        return False
    segments = file_part.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        return False
    if not file_part.endswith(".md"):
        return False
    cache = cache if cache is not None else {}
    key = (skill_dir, file_part)
    if key not in cache:
        cache[key] = None
        candidate = skill_dir / file_part
        try:
            resolved = candidate.resolve(strict=True)
            if resolved.is_relative_to(skill_dir.resolve()) and resolved.is_file():
                if resolved.stat().st_size <= MAX_FILE_BYTES:
                    cache[key] = resolved.read_bytes().decode("utf-8")
        except OSError, UnicodeDecodeError, RuntimeError:
            cache[key] = None
    text = cache.get(key)
    if not text:
        return False
    wanted = section.strip().lower()
    if not wanted:
        return False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip().lower()
            if heading == wanted or heading.startswith(f"{wanted} "):
                return True
        label = stripped
        if label.startswith("- "):
            label = label[2:].strip()
        if label.startswith("**"):
            content = label[2:].split("**", 1)[0].rstrip(".").strip().lower()
            if (
                content == wanted
                or content.startswith(f"{wanted} ")
                or content.startswith(f"{wanted}-")
                or content.startswith(f"{wanted}:")
            ):
                return True
    return False


def check_block_exists(
    ref: str,
    where: str,
    errors: list[str],
    skill_dir: Path,
    cache: dict[tuple[Path, str], str | None],
) -> None:
    if not block_exists(ref, skill_dir, cache):
        add_error(
            errors,
            f"{where} block {quote_value(ref)} is not a heading or bold class "
            "name in the skill files",
        )


def validate_blocks(
    unit: dict[str, Any],
    where: str,
    errors: list[str],
    *,
    skill_dir: Path | None = None,
    block_cache: dict[tuple[Path, str], str | None] | None = None,
) -> None:
    skill_root = skill_dir if skill_dir is not None else skill_directory()
    cache = block_cache if block_cache is not None else {}
    excluded = unit.get("excluded_blocks")
    excluded_blocks: set[str] = set()
    if excluded is not None:
        if not isinstance(excluded, list):
            add_error(errors, f"{where}.excluded_blocks must be a list")
        else:
            check_list_bound(excluded, f"{where}.excluded_blocks", errors)
            for index, block in enumerate(excluded):
                block_where = f"{where}.excluded_blocks[{index}]"
                if not check_exact_fields(
                    block, EXCLUDED_BLOCK_FIELDS, block_where, errors
                ):
                    continue
                if check_block_ref(block["block"], f"{block_where}.block", errors):
                    if block["block"] in excluded_blocks:
                        add_error(errors, f"{block_where}.block is listed twice")
                    excluded_blocks.add(block["block"])
                    check_block_exists(
                        block["block"],
                        f"{block_where}.block",
                        errors,
                        skill_root,
                        cache,
                    )
                check_string(block["reason"], f"{block_where}.reason", errors)
    selected = unit.get("selected_attack_class_blocks")
    if selected is not None:
        if not isinstance(selected, list):
            add_error(errors, f"{where}.selected_attack_class_blocks must be a list")
        else:
            check_list_bound(selected, f"{where}.selected_attack_class_blocks", errors)
            for index, block in enumerate(selected):
                block_where = f"{where}.selected_attack_class_blocks[{index}]"
                if not check_block_ref(block, block_where, errors):
                    continue
                if block in excluded_blocks:
                    add_error(errors, f"{block_where} is also excluded")
                check_block_exists(block, block_where, errors, skill_root, cache)
            if len(set(selected)) != len(selected):
                add_error(
                    errors, f"{where}.selected_attack_class_blocks repeats a block"
                )


def validate_unit(
    unit: Any,
    where: str,
    errors: list[str],
    *,
    skill_dir: Path | None = None,
    block_cache: dict[tuple[Path, str], str | None] | None = None,
) -> None:
    if not isinstance(unit, dict):
        add_error(errors, f"{where} must be an object")
        return
    for key in UNIT_REQUIRED:
        if key not in unit:
            add_error(errors, f"{where} is missing {key}")
    coverage_id = unit.get("coverage_id")
    if not (
        isinstance(coverage_id, str)
        and FINGERPRINT_RE.fullmatch(coverage_id)
        and is_visible_text(coverage_id, MAX_COVERAGE_ID_LENGTH)
    ):
        add_error(errors, f"{where}.coverage_id must be a stable identifier")
    validate_refs_and_labels(unit, where, errors)
    check_paths(
        unit.get("starting_paths"), f"{where}.starting_paths", errors, nonempty=True
    )
    status = unit.get("status")
    if status not in UNIT_STATUSES:
        add_error(errors, f"{where}.status is invalid: {status!r}")
        return
    if "wave" in unit:
        check_int(unit["wave"], f"{where}.wave", errors)
    if "prior_status" in unit and unit["prior_status"] not in PRIOR_STATUSES:
        add_error(errors, f"{where}.prior_status is invalid")
    for legacy in LEGACY_UNIT_FIELDS:
        if legacy in unit:
            add_error(
                errors,
                f"{where}.{legacy} is not part of the ledger contract; "
                "use selected_attack_class_blocks",
            )
    validate_blocks(unit, where, errors, skill_dir=skill_dir, block_cache=block_cache)
    validate_evidence_state(unit, where, errors)
    validate_attempts(unit.get("attempts"), unit, where, errors)


def validate_ledger(
    units: Any,
    *,
    root: Path | None = None,
    run_dir: Path | None = None,
    check_paths_exist: bool = False,
    skill_dir: Path | None = None,
    parent_agent: str | None = None,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(units, list):
        return ["coverage-ledger.json must be a JSON array"]
    if len(units) > MAX_UNITS:
        add_error(errors, f"coverage ledger exceeds {MAX_UNITS} units")
    if json_depth(units) > MAX_DEPTH:
        add_error(errors, f"coverage ledger exceeds {MAX_DEPTH} nesting levels")
    resolved_skill_dir = skill_dir if skill_dir is not None else skill_directory()
    block_cache: dict[tuple[Path, str], str | None] = {}
    identifiers: set[str] = set()
    tuples: set[tuple[str, ...]] = set()
    previous_id: str | None = None
    for index, unit in enumerate(units):
        where = f"units[{index}]"
        validate_unit(
            unit, where, errors, skill_dir=resolved_skill_dir, block_cache=block_cache
        )
        if not isinstance(unit, dict):
            continue
        coverage_id = unit.get("coverage_id")
        if isinstance(coverage_id, str):
            if coverage_id in identifiers:
                add_error(errors, f"duplicate coverage_id {coverage_id!r}")
            identifiers.add(coverage_id)
            if previous_id is not None and previous_id > coverage_id:
                add_error(
                    errors,
                    f"{where}.coverage_id: units must be sorted lexicographically",
                )
            previous_id = coverage_id
        if parent_agent is not None:
            if unit.get("agent_id") == parent_agent:
                add_error(
                    errors,
                    f"{where}.agent_id: the parent owns this unit; "
                    "a delegated agent must own it",
                )
            checks = unit.get("checks")
            if isinstance(checks, list):
                for check_index, check in enumerate(checks):
                    if (
                        isinstance(check, dict)
                        and check.get("agent_id") == parent_agent
                    ):
                        add_error(
                            errors,
                            f"{where}.checks[{check_index}].agent_id: "
                            "a check is owned by the parent",
                        )
        signature = ref_signature(unit)
        if signature is not None and all(
            isinstance(value, str) for value in signature[:4]
        ):
            key = tuple(str(value) for value in signature)
            if key in tuples:
                add_error(
                    errors, f"semantic tuple is represented twice: {coverage_id!r}"
                )
            tuples.add(key)
        if check_paths_exist and root is not None:
            for key in ("starting_paths", "reviewed_paths"):
                values = unit.get(key)
                if not isinstance(values, list):
                    continue
                for path in values:
                    if isinstance(path, str) and check_rel_path(path, where, errors):
                        if not (root / path).exists():
                            add_error(errors, f"{where}.{key} does not exist: {path}")
        if check_paths_exist and run_dir is not None:
            check_artifact_exists(
                collect_artifacts(unit), run_dir, f"{where}.checks", errors
            )
            attempts = unit.get("attempts")
            if isinstance(attempts, list):
                for attempt_index, attempt in enumerate(attempts):
                    check_artifact_exists(
                        collect_artifacts(attempt),
                        run_dir,
                        f"{where}.attempts[{attempt_index}].checks",
                        errors,
                    )
    return errors


def validate_trace(trace: Any, where: str, errors: list[str]) -> None:
    if not isinstance(trace, list) or not trace:
        add_error(errors, f"{where}.trace must be a nonempty list")
        return
    check_list_bound(trace, f"{where}.trace", errors)
    kinds: list[str] = []
    seen: set[tuple[Any, ...]] = set()
    for index, item in enumerate(trace):
        item_where = f"{where}.trace[{index}]"
        if not check_exact_fields(item, TRACE_FIELDS, item_where, errors):
            continue
        kind = item["kind"]
        if kind not in TRACE_KINDS:
            add_error(errors, f"{item_where}.kind is invalid")
        kinds.append(kind if isinstance(kind, str) else "")
        check_rel_path(item["file"], f"{item_where}.file", errors)
        check_int(item["line"], f"{item_where}.line", errors, maximum=MAX_SOURCE_LINE)
        check_string(item["scope"], f"{item_where}.scope", errors)
        check_string(item["description"], f"{item_where}.description", errors)
        key = (item["kind"], item["file"], item["line"], item["scope"])
        if key in seen:
            add_error(errors, f"{item_where} duplicates an earlier step")
        seen.add(key)
    if len(kinds) == 1:
        if kinds[0] not in {"entrypoint", "sink"}:
            add_error(
                errors, f"{where}.trace has one step that is not entrypoint or sink"
            )
    elif kinds:
        if kinds[0] != "entrypoint":
            add_error(errors, f"{where}.trace must start at entrypoint")
        if kinds[-1] != "sink":
            add_error(errors, f"{where}.trace must end at sink")
        for index, kind in enumerate(kinds[1:-1], 1):
            if kind != "propagation":
                add_error(errors, f"{where}.trace[{index}] must be propagation")


def validate_evidence(evidence: Any, where: str, errors: list[str]) -> None:
    if not isinstance(evidence, list) or not evidence:
        add_error(errors, f"{where}.evidence must be a nonempty list")
        return
    check_list_bound(evidence, f"{where}.evidence", errors)
    seen: set[tuple[Any, ...]] = set()
    for index, item in enumerate(evidence):
        item_where = f"{where}.evidence[{index}]"
        if not check_exact_fields(item, EVIDENCE_FIELDS, item_where, errors):
            continue
        check_rel_path(item["file"], f"{item_where}.file", errors)
        check_int(item["line"], f"{item_where}.line", errors, maximum=MAX_SOURCE_LINE)
        check_string(item["description"], f"{item_where}.description", errors)
        key = (item["file"], item["line"], item["description"])
        if key in seen:
            add_error(errors, f"{item_where} duplicates an earlier entry")
        seen.add(key)


def validate_conditions(conditions: Any, where: str, errors: list[str]) -> None:
    if not isinstance(conditions, list):
        add_error(errors, f"{where}.conditions must be a list")
        return
    check_list_bound(conditions, f"{where}.conditions", errors)
    for index, item in enumerate(conditions):
        item_where = f"{where}.conditions[{index}]"
        if not check_exact_fields(item, CONDITION_FIELDS, item_where, errors):
            continue
        if item["kind"] not in CONDITION_KINDS:
            add_error(errors, f"{item_where}.kind is invalid")
        check_string(item["description"], f"{item_where}.description", errors)


def validate_execution(execution: Any, where: str, errors: list[str]) -> None:
    if not check_exact_fields(
        execution, EXECUTION_FIELDS, f"{where}.execution", errors
    ):
        return
    check_string(
        execution["attacker_perspective"],
        f"{where}.execution.attacker_perspective",
        errors,
    )
    payloads = execution["payloads"]
    if not isinstance(payloads, list) or not payloads:
        add_error(errors, f"{where}.execution.payloads must be a nonempty list")
    else:
        check_list_bound(payloads, f"{where}.execution.payloads", errors)
        for index, item in enumerate(payloads):
            check_string(
                item, f"{where}.execution.payloads[{index}]", errors, allow_empty=True
            )
    instructions = execution["instructions"]
    if not isinstance(instructions, list) or not instructions:
        add_error(errors, f"{where}.execution.instructions must be a nonempty list")
    else:
        check_list_bound(instructions, f"{where}.execution.instructions", errors)
        for index, item in enumerate(instructions):
            check_string(item, f"{where}.execution.instructions[{index}]", errors)
    check_string(
        execution["observed_result"], f"{where}.execution.observed_result", errors
    )


def validate_remediation(remediation: Any, where: str, errors: list[str]) -> None:
    if not check_exact_fields(
        remediation, REMEDIATION_FIELDS, f"{where}.remediation", errors
    ):
        return
    check_string(remediation["strategy"], f"{where}.remediation.strategy", errors)
    changes = remediation.get("code_changes")
    if changes is None:
        return
    if not isinstance(changes, list):
        add_error(errors, f"{where}.remediation.code_changes must be a list")
        return
    check_list_bound(changes, f"{where}.remediation.code_changes", errors)
    for index, change in enumerate(changes):
        item_where = f"{where}.remediation.code_changes[{index}]"
        if not check_exact_fields(change, CODE_CHANGE_FIELDS, item_where, errors):
            continue
        check_rel_path(change["file_name"], f"{item_where}.file_name", errors)
        check_string(
            change["fixed_code"], f"{item_where}.fixed_code", errors, allow_empty=True
        )


def validate_severity(severity: Any, where: str, errors: list[str]) -> None:
    if not check_exact_fields(severity, SEVERITY_FIELDS, f"{where}.severity", errors):
        return
    scores: dict[str, str] = {}
    for key in ("likelihood", "impact"):
        score_obj = severity.get(key)
        if not check_exact_fields(
            score_obj, SEVERITY_SCORE_FIELDS, f"{where}.severity.{key}", errors
        ):
            continue
        score = score_obj.get("score")
        if score not in SEVERITIES:
            add_error(errors, f"{where}.severity.{key}.score is invalid")
        else:
            scores[key] = score
        check_string(score_obj.get("reason"), f"{where}.severity.{key}.reason", errors)
    overall = severity.get("overall_severity")
    if overall not in SEVERITIES:
        add_error(errors, f"{where}.severity.overall_severity is invalid")
        return
    impact = scores.get("impact")
    if impact and SEVERITY_RANK[overall] > SEVERITY_RANK[impact]:
        add_error(errors, f"{where}.severity overall exceeds demonstrated impact")


def validate_confidence(confidence: Any, where: str, errors: list[str]) -> None:
    if not check_exact_fields(
        confidence, CONFIDENCE_FIELDS, f"{where}.confidence", errors
    ):
        return
    if confidence.get("score") not in CONFIDENCES:
        add_error(errors, f"{where}.confidence.score is invalid")
    check_string(confidence.get("reason"), f"{where}.confidence.reason", errors)


def validate_record(record: Any, where: str, errors: list[str]) -> None:
    if not isinstance(record, dict):
        add_error(errors, f"{where} must be an object")
        return
    verdict = record.get("verdict")
    expected = {
        "confirmed": CONFIRMED_FIELDS,
        "needs_validation": NEEDS_FIELDS,
        "rejected": REJECTED_FIELDS,
    }.get(verdict)
    if expected is None:
        add_error(errors, f"{where}.verdict is invalid")
        return
    if not check_exact_fields(record, expected, where, errors):
        return
    check_fingerprint(record["fingerprint"], f"{where}.fingerprint", errors)
    for key in ("title", "description"):
        check_string(record[key], f"{where}.{key}", errors)
    if "root_cause" in record:
        check_string(record["root_cause"], f"{where}.root_cause", errors)
    if "intended_behavior" in record:
        check_string(record["intended_behavior"], f"{where}.intended_behavior", errors)
    if "claimed_root_cause" in record:
        check_string(
            record["claimed_root_cause"], f"{where}.claimed_root_cause", errors
        )
    validate_trace(record["trace"], where, errors)
    validate_evidence(record["evidence"], where, errors)
    if verdict == "confirmed":
        validate_conditions(record["conditions"], where, errors)
        validate_execution(record["execution"], where, errors)
        validate_remediation(record["remediation"], where, errors)
        validate_severity(record["severity"], where, errors)
        validate_confidence(record["confidence"], where, errors)
    elif verdict == "needs_validation":
        blockers = record["blockers"]
        if not isinstance(blockers, list) or not blockers:
            add_error(errors, f"{where}.blockers must be a nonempty list")
        else:
            for index, blocker in enumerate(blockers):
                check_string(blocker, f"{where}.blockers[{index}]", errors)
        plan = record["validation_plan"]
        if not check_exact_fields(
            plan, PLAN_FIELDS, f"{where}.validation_plan", errors
        ):
            return
        if not any(
            isinstance(plan.get(key), str) and is_visible(plan[key])
            for key in ("local", "deployment")
        ):
            add_error(
                errors, f"{where}.validation_plan needs local or deployment detail"
            )
        for key in ("local", "deployment"):
            if plan.get(key) is None:
                continue
            check_string(plan[key], f"{where}.validation_plan.{key}", errors)
    else:
        check_string(record["reason"], f"{where}.reason", errors)


def count_source_lines(path: Path) -> int:
    """Count lines like upstream: CR, LF, or CRLF end a line; trailing bytes add one."""
    lines = 0
    last = 0x0A
    with path.open("rb") as handle:
        while chunk := handle.read(64 * 1024):
            for byte in chunk:
                if byte == 0x0D or (byte == 0x0A and last != 0x0D):
                    lines += 1
                last = byte
    return lines if last in (0x0A, 0x0D) else lines + 1


def inspect_source_file(root: Path, file_name: str) -> tuple[int | None, str | None]:
    """Return the line count for a repository file, or the reason it is unusable."""
    try:
        resolved_root = root.resolve(strict=True)
        if not resolved_root.is_dir():
            return None, "repository directory must be an existing directory"
    except OSError:
        return None, "repository directory must be an existing directory"
    try:
        resolved = (resolved_root / file_name).resolve(strict=True)
    except FileNotFoundError:
        return None, f"source file does not exist: {file_name}"
    except OSError, RuntimeError:
        return None, f"source file could not be read safely: {file_name}"
    if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
        return None, f"source file resolves outside the repository: {file_name}"
    try:
        info = resolved.stat()
    except OSError:
        return None, f"source file could not be read safely: {file_name}"
    if not stat.S_ISREG(info.st_mode):
        return None, f"source file must be a regular file: {file_name}"
    if info.st_size > MAX_SOURCE_FILE_BYTES:
        return (
            None,
            f"source file exceeds {MAX_SOURCE_FILE_BYTES} bytes: {file_name}",
        )
    try:
        return count_source_lines(resolved), None
    except OSError:
        return None, f"source file could not be read safely: {file_name}"


def validate_findings(
    records: Any, *, root: Path | None = None, check_paths_exist: bool = False
) -> list[str]:
    errors: list[str] = []
    if (
        isinstance(records, dict)
        and "findings" in records
        and isinstance(records.get("summary"), dict)
        and "units" in records["summary"]
    ):
        return [
            "$: this is a unit-review findings.json (an object); the validators "
            "check the files of a six-phase audit (findings.json is a top-level "
            "array)"
        ]
    if not isinstance(records, list):
        return ["findings.json must be a JSON array"]
    if len(records) > MAX_FINDINGS:
        add_error(errors, f"findings exceed {MAX_FINDINGS} records")
    if json_depth(records) > MAX_DEPTH:
        add_error(errors, f"findings exceed {MAX_DEPTH} nesting levels")
    fingerprints: list[str] = []
    inspected: dict[str, tuple[int | None, str | None]] = {}
    for index, record in enumerate(records):
        where = f"findings[{index}]"
        validate_record(record, where, errors)
        if isinstance(record, dict) and isinstance(record.get("fingerprint"), str):
            fingerprints.append(record["fingerprint"])
        if check_paths_exist and root is not None and isinstance(record, dict):
            for key in ("trace", "evidence"):
                items = record.get(key)
                if not isinstance(items, list):
                    continue
                for item_index, item in enumerate(items):
                    if not isinstance(item, dict):
                        continue
                    file_name = item.get("file")
                    line = item.get("line")
                    if not isinstance(file_name, str) or path_problem(file_name):
                        continue
                    if (
                        not isinstance(line, int)
                        or isinstance(line, bool)
                        or line < 1
                        or line > MAX_SOURCE_LINE
                    ):
                        continue
                    if file_name not in inspected:
                        inspected[file_name] = inspect_source_file(root, file_name)
                    lines, reason = inspected[file_name]
                    location = f"{where}.{key}[{item_index}]"
                    if reason is not None:
                        add_error(errors, f"{location}.file: {reason}")
                    elif line > (lines or 0):
                        add_error(
                            errors,
                            f"{location}.line: {line} is past the last line of "
                            f"source file {file_name!r}, which has {lines} line(s)",
                        )
    if len(fingerprints) != len(set(fingerprints)):
        add_error(errors, "findings contain duplicate fingerprints")
    if fingerprints != sorted(fingerprints):
        add_error(errors, "findings must be sorted by fingerprint")
    return errors[:MAX_ERRORS]


def cross_validate(meta: Any, units: Any, records: Any) -> list[str]:
    errors: list[str] = []
    if (
        not isinstance(meta, dict)
        or not isinstance(units, list)
        or not isinstance(records, list)
    ):
        return errors
    if meta.get("run_status") == "complete" and not units:
        add_error(errors, "complete run has no coverage units")
    record_fingerprints = {
        record.get("fingerprint")
        for record in records
        if isinstance(record, dict) and isinstance(record.get("fingerprint"), str)
    }
    unit_fingerprints: set[str] = set()
    archived_fingerprints: set[str] = set()
    live_candidate_fingerprints: set[str] = set()
    for unit in units:
        if not isinstance(unit, dict):
            continue
        fingerprints = unit.get("result_fingerprints")
        if isinstance(fingerprints, list):
            live = {item for item in fingerprints if isinstance(item, str)}
            unit_fingerprints.update(live)
            live_candidate_fingerprints.update(live)
        attempts = unit.get("attempts")
        if isinstance(attempts, list):
            for attempt in attempts:
                if not isinstance(attempt, dict):
                    continue
                attempt_fingerprints = attempt.get("result_fingerprints")
                if isinstance(attempt_fingerprints, list):
                    archived_fingerprints.update(
                        item for item in attempt_fingerprints if isinstance(item, str)
                    )
        if meta.get("run_status") == "complete":
            if unit.get("status") in {"planned", "in_progress"}:
                add_error(errors, f"complete run has a {unit.get('status')} unit")
            if unit.get("status") == "candidate":
                linked = unit.get("result_fingerprints")
                if not isinstance(linked, list) or not any(
                    item in record_fingerprints for item in linked
                ):
                    add_error(
                        errors,
                        f"complete run leaves unit {unit.get('coverage_id')!r} "
                        "as an unvalidated candidate",
                    )
    linked_fingerprints = unit_fingerprints | archived_fingerprints
    for fingerprint in sorted(record_fingerprints):
        if fingerprint not in linked_fingerprints:
            add_error(
                errors, f"finding {fingerprint!r} is not linked from a ledger unit"
            )
    for fingerprint in sorted(live_candidate_fingerprints - record_fingerprints):
        add_error(
            errors,
            f"fingerprint {fingerprint!r} of a candidate unit has no record "
            "in findings.json",
        )
    if meta.get("run_status") == "complete":
        for fingerprint in sorted(unit_fingerprints - record_fingerprints):
            add_error(
                errors, f"complete run has no record for fingerprint {fingerprint!r}"
            )
    return errors


def validate_run(
    meta: Any,
    units: Any,
    records: Any,
    *,
    root: Path | None = None,
    run_dir: Path | None = None,
    check_paths_exist: bool = False,
    parent_agent: str | None = None,
) -> list[str]:
    errors = []
    errors.extend(validate_metadata(meta))
    errors.extend(
        validate_ledger(
            units,
            root=root,
            run_dir=run_dir,
            check_paths_exist=check_paths_exist,
            parent_agent=parent_agent,
        )
    )
    errors.extend(
        validate_findings(records, root=root, check_paths_exist=check_paths_exist)
    )
    errors.extend(cross_validate(meta, units, records))
    return errors[:MAX_ERRORS]


def collect_modified_paths(root: Path) -> tuple[list[str], int]:
    """Return sorted, safe worktree paths plus a count of unrecorded ones."""
    raw = run_git(
        root,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        strip=False,
    )
    entries: list[str] = []
    tokens = raw.split("\x00")
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            continue
        code = token[:2]
        if "R" in code or "C" in code:
            index += 1  # the rename or copy source follows and is not a live path
        entry = token[3:] if len(token) > 3 else ""
        if entry:
            entries.append(entry)
    kept: set[str] = set()
    for entry in entries:
        candidate = entry.replace("\\", "/")
        if candidate.startswith("./"):
            candidate = candidate[2:]
        if path_problem(candidate) is None:
            kept.add(candidate)
    recorded = sorted(kept)[:MAX_MODIFIED_PATHS]
    return recorded, len(entries) - len(recorded)


def cmd_init(args: argparse.Namespace) -> int:
    root = repo_root()
    base = runs_root(root)
    base.mkdir(parents=True, exist_ok=True)
    run_id = args.run_id or next_run_id(base)
    if not safe_run_name(run_id):
        raise SecurityAuditError("--run-id must be a safe lowercase directory name")
    if args.budget is not None and args.budget < 1:
        raise SecurityAuditError("--budget must be a positive integer")
    run_dir = base / run_id
    if run_dir.exists():
        raise SecurityAuditError(f"run directory already exists: {run_dir}")
    target = Path(args.target).expanduser()
    target = (root / target).resolve() if not target.is_absolute() else target.resolve()
    if not target.is_dir():
        raise SecurityAuditError(f"target is not a directory: {target}")
    if not target.is_relative_to(root):
        raise SecurityAuditError("target must be inside this checkout")
    scopes: list[str] = []
    for scope in args.scope:
        candidate = Path(scope).expanduser()
        resolved = (
            candidate if candidate.is_absolute() else root / candidate
        ).resolve()
        if not resolved.exists():
            raise SecurityAuditError(f"scope path does not exist: {scope}")
        try:
            relative = resolved.relative_to(root)
        except ValueError as exc:
            raise SecurityAuditError(
                f"scope path is outside the checkout: {scope}"
            ) from exc
        scopes.append(relative.as_posix())
    prior = sorted(
        path.name
        for path in base.glob("run-*")
        if path.is_dir() and path.name != run_id
    )
    modified, omitted = collect_modified_paths(root)
    metadata = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "repo": "Xero-Team/AstrBot",
        "target": target.relative_to(root).as_posix() if target != root else ".",
        "source_ref": {
            "sha": run_git(root, "rev-parse", "HEAD"),
            "dirty": bool(modified or omitted),
            "modified_paths": modified,
            "modified_paths_omitted": omitted,
        },
        "profile": args.profile,
        "scope_paths": scopes,
        "budget": args.budget,
        "execution_policy": EXECUTION_POLICY,
        "prior_runs": prior,
        "run_status": "in_progress",
        "created_at_utc": now_utc(),
    }
    (run_dir / "agents").mkdir(parents=True)
    (run_dir / "run-metadata.json").write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (run_dir / "coverage-ledger.json").write_text("[]\n", encoding="utf-8")
    (run_dir / "findings.json").write_text("[]\n", encoding="utf-8")
    (run_dir / "architecture.md").write_text(
        "<!-- Parent: replace this with the Phase 1 architecture summary. -->\n",
        encoding="utf-8",
    )
    (base / "LATEST").write_text(run_dir.name + "\n", encoding="utf-8")
    print(run_dir)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    root = repo_root()
    run_dir = resolve_run_dir(root, args.run_dir)
    meta = load_json(run_dir / "run-metadata.json")
    units = load_json(run_dir / "coverage-ledger.json")
    records = load_json(run_dir / "findings.json")
    if not isinstance(meta, dict):
        raise SecurityAuditError("run-metadata.json must be an object")
    print(f"run\t{meta.get('run_id')}\t{run_dir}")
    print(f"profile\t{meta.get('profile')}\tstatus={meta.get('run_status')}")
    source = meta.get("source_ref") if isinstance(meta.get("source_ref"), dict) else {}
    print(f"source\t{source.get('sha')}\tdirty={source.get('dirty')}")
    modified = source.get("modified_paths")
    if source.get("dirty") and isinstance(modified, list):
        print(
            "modified"
            f"\t{len(modified)} recorded"
            f"\tomitted={source.get('modified_paths_omitted')}"
        )
    if isinstance(units, list):
        counts: dict[str, int] = {}
        for unit in units:
            if isinstance(unit, dict):
                key = str(unit.get("status"))
                counts[key] = counts.get(key, 0) + 1
        rendered = " ".join(f"{key}={counts[key]}" for key in sorted(counts))
        print(f"units\t{len(units)}\t{rendered}")
    if isinstance(records, list):
        counts = {}
        for record in records:
            if isinstance(record, dict):
                key = str(record.get("verdict"))
                counts[key] = counts.get(key, 0) + 1
        rendered = " ".join(f"{key}={counts[key]}" for key in sorted(counts))
        print(f"findings\t{len(records)}\t{rendered}")
    if meta.get("incomplete_reason"):
        print(f"incomplete_reason\t{meta['incomplete_reason']}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    root = repo_root()
    run_dir = resolve_run_dir(root, args.run_dir)
    meta = load_json(run_dir / "run-metadata.json")
    units = load_json(run_dir / "coverage-ledger.json")
    records = load_json(run_dir / "findings.json")
    parent = getattr(args, "parent", None)
    if parent is not None:
        parent_errors: list[str] = []
        if not check_agent_id(parent, "--parent", parent_errors):
            raise SecurityAuditError("\n".join(parent_errors))
    errors = validate_run(
        meta,
        units,
        records,
        root=root,
        run_dir=run_dir,
        check_paths_exist=args.check_paths,
        parent_agent=parent,
    )
    if args.strict and isinstance(meta, dict) and meta.get("run_status") != "complete":
        errors.append("--strict requires run_status=complete")
    if errors:
        raise SecurityAuditError("\n".join(errors[:MAX_ERRORS]))
    unit_count = len(units) if isinstance(units, list) else 0
    record_count = len(records) if isinstance(records, list) else 0
    print(f"ok\tunits={unit_count}\tfindings={record_count}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run-dir",
        help="explicit run directory, absolute or relative to .tmp/security-audit",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create a new security-audit run")
    init.add_argument("--profile", choices=PROFILES, default="standard")
    init.add_argument("--scope", nargs="*", default=[], help="in-scope paths")
    init.add_argument("--target", default=".", help="repository or subtree to audit")
    init.add_argument("--run-id")
    init.add_argument("--budget", type=int)
    init.set_defaults(func=cmd_init)

    status = sub.add_parser("status", help="summarize a run")
    status.set_defaults(func=cmd_status)

    validate = sub.add_parser("validate", help="validate a run")
    validate.add_argument(
        "--check-paths",
        action="store_true",
        help="require cited paths and local artifacts to exist",
    )
    validate.add_argument(
        "--strict", action="store_true", help="require run_status=complete"
    )
    validate.add_argument(
        "--parent",
        help="agent id whose ownership of a live unit or check is forbidden",
    )
    validate.set_defaults(func=cmd_validate)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except SecurityAuditError as exc:
        print(f"security-audit: {exc}", file=sys.stderr)
        return 2
    except RecursionError:
        print("security-audit: input is nested too deeply", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
