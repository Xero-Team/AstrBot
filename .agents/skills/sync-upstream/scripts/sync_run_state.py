#!/usr/bin/env python3
"""Track an upstream sync interval and render its review report."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from upstream_decisions import FINDING_CATEGORIES, latest_by_commit, load_events

SKILL_DIR = Path(__file__).resolve().parent.parent
REVIEW_PROMPT_FILE = SKILL_DIR / "REVIEW_PROMPT.md"
REVIEW_RULES_FILE = SKILL_DIR / "REVIEW_RULES.md"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
DISPOSITIONS = {"cherry-pick", "adapt", "skip", "replay", "revisit"}
VERDICTS = {"pass", "fix", "revisit"}
SEVERITIES = {"critical", "high", "medium", "low", "blocker", "major", "minor"}
CONFIDENCES = {"high", "medium", "low"}
CATEGORIES = set(FINDING_CATEGORIES)
STATUSES = {"pending", "in_progress", "needs_fix", "reviewed", "complete", "revisit"}
SCHEMA_VERSION = 1
EVIDENCE_FIELDS = ("quote", "scenario", "actual", "expected")
REVIEW_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "summary",
        "reviewed_files",
        "skipped_files",
        "verdict",
        "findings",
        "tests",
        "residual_risk",
    ],
    "properties": {
        "summary": {"type": "string"},
        "reviewed_files": {"type": "array", "items": {"type": "string"}},
        "skipped_files": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "reason"],
                "properties": {
                    "path": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
        "verdict": {"type": "string", "enum": sorted(VERDICTS)},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "severity",
                    "category",
                    "confidence",
                    "path",
                    "line",
                    "quote",
                    "scenario",
                    "actual",
                    "expected",
                    "summary",
                    "instruction",
                ],
                "properties": {
                    "severity": {"type": "string", "enum": sorted(SEVERITIES)},
                    "category": {"type": "string", "enum": sorted(CATEGORIES)},
                    "confidence": {"type": "string", "enum": sorted(CONFIDENCES)},
                    "path": {"type": "string"},
                    "line": {"type": ["integer", "null"]},
                    "quote": {"type": "string"},
                    "scenario": {"type": "string"},
                    "actual": {"type": "string"},
                    "expected": {"type": "string"},
                    "summary": {"type": "string"},
                    "instruction": {"type": "string"},
                },
            },
        },
        "tests": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["command", "result"],
                "properties": {
                    "command": {"type": "string"},
                    "result": {"type": "string"},
                },
            },
        },
        "questions": {"type": "array", "items": {"type": "string"}},
        "ruled_out": {"type": "array", "items": {"type": "string"}},
        "residual_risk": {"type": "string"},
    },
}


class StateError(ValueError):
    """Raised for invalid run state or input."""


def now_utc() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def prompt_version() -> str:
    digest = hashlib.sha256()
    for path in (REVIEW_PROMPT_FILE, REVIEW_RULES_FILE):
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def parse_reviewer(reviewer: str) -> tuple[str | None, str | None]:
    value = reviewer.strip()
    if value == "codex":
        return None, None
    if not value.startswith("codex/"):
        raise StateError("the reviewer must be Codex (codex/<model>)")
    model, _, effort = value.split("/", 1)[1].partition(":")
    return model or None, effort or None


def normalize_sha(value: str) -> str:
    value = value.strip().lower()
    if not SHA_RE.fullmatch(value):
        raise StateError(f"expected a full 40-character SHA: {value!r}")
    return value


def run_git(repo: Path, *arguments: str) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *arguments],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise StateError(exc.stderr.strip() or "git command failed") from exc


def read_marker(sync_file: Path) -> str:
    text = sync_file.read_text(encoding="utf-8")
    match = re.search(r"(?m)^\s+commit:\s*([0-9a-f]{40})\s*$", text)
    if not match:
        raise StateError(f"could not find a full sync marker in {sync_file}")
    return match.group(1)


def default_state_path(repo: Path, marker: str, head: str) -> Path:
    return repo / ".tmp" / "sync-run" / f"{marker[:12]}-{head[:12]}.json"


def new_state(marker: str, head: str) -> dict[str, Any]:
    timestamp = now_utc()
    return {
        "schema_version": SCHEMA_VERSION,
        "marker": marker,
        "head": head,
        "created_at_utc": timestamp,
        "updated_at_utc": timestamp,
        "commits": {},
    }


def new_entry() -> dict[str, Any]:
    return {
        "status": "pending",
        "disposition": None,
        "integration_commits": [],
        "tests": [],
        "review": None,
        "residual_risk": "",
    }


def validate_review(review: Any) -> None:
    if not isinstance(review, dict):
        raise StateError("review must be an object")
    if review.get("verdict") not in VERDICTS:
        raise StateError("review.verdict must be pass, fix, or revisit")
    if not str(review.get("reviewer", "")).strip():
        raise StateError("review.reviewer is required")
    findings = str(review.get("findings", ""))
    if review["verdict"] != "pass" and not findings.strip():
        raise StateError("review.findings is required unless the verdict is pass")
    summary = review.get("summary")
    if summary is not None and not isinstance(summary, str):
        raise StateError("review.summary must be a string")
    for key in ("reviewed_files", "skipped_files"):
        values = review.get(key, [])
        if not isinstance(values, list):
            raise StateError(f"review.{key} must be an array")
    for value in review.get("reviewed_files", []):
        if not isinstance(value, str) or not value.strip():
            raise StateError("review.reviewed_files must contain non-empty paths")
    for value in review.get("skipped_files", []):
        if not isinstance(value, dict) or not str(value.get("path", "")).strip():
            raise StateError("review.skipped_files must contain path objects")
        if not isinstance(value.get("reason", ""), str):
            raise StateError("review.skipped_files reasons must be strings")
    rounds = review.get("rounds")
    if not isinstance(rounds, int) or rounds < 1:
        raise StateError("review.rounds must be a positive integer")
    reviewed = review.get("reviewed_at_utc")
    if not isinstance(reviewed, str) or not ISO_RE.fullmatch(reviewed):
        raise StateError("review.reviewed_at_utc must be UTC ISO format")
    for key in ("questions", "ruled_out"):
        values = review.get(key, [])
        if not isinstance(values, list) or not all(
            isinstance(item, str) and item.strip() for item in values
        ):
            raise StateError(f"review.{key} must be a string array")
    prompt = review.get("prompt_version")
    if prompt is not None and (not isinstance(prompt, str) or not prompt.strip()):
        raise StateError("review.prompt_version must be a non-empty string")


def validate_entry(entry: Any) -> None:
    if not isinstance(entry, dict):
        raise StateError("commit entry must be an object")
    if entry.get("status") not in STATUSES:
        raise StateError("invalid commit status")
    disposition = entry.get("disposition")
    if disposition is not None and disposition not in DISPOSITIONS:
        raise StateError("invalid disposition")
    for key in ("integration_commits", "tests"):
        values = entry.get(key, [])
        if not isinstance(values, list) or not all(isinstance(x, str) for x in values):
            raise StateError(f"{key} must be a string array")
    for value in entry.get("integration_commits", []):
        normalize_sha(value)
    for value in entry.get("tests", []):
        if not value.strip():
            raise StateError("tests cannot contain empty values")
    review = entry.get("review")
    if review is not None:
        validate_review(review)
    pending = entry.get("pending_review")
    if pending is not None:
        if not isinstance(pending, dict):
            raise StateError("pending_review must be an object")
        for key in (
            "reviewer",
            "worktree",
            "output",
            "log",
            "prompt_file",
            "prompt_version",
            "review_ref",
            "started_at_utc",
            "command",
        ):
            if not str(pending.get(key, "")).strip():
                raise StateError(f"pending_review.{key} is required")
        if not isinstance(pending.get("pid"), int) or pending["pid"] <= 0:
            raise StateError("pending_review.pid must be a positive integer")
    risk = entry.get("residual_risk", "")
    if not isinstance(risk, str):
        raise StateError("residual_risk must be a string")


def validate_state(state: Any) -> None:
    if not isinstance(state, dict):
        raise StateError("run state must be a JSON object")
    if state.get("schema_version") != SCHEMA_VERSION:
        raise StateError("unsupported run state schema_version")
    normalize_sha(str(state.get("marker", "")))
    normalize_sha(str(state.get("head", "")))
    for key in ("created_at_utc", "updated_at_utc"):
        value = state.get(key)
        if not isinstance(value, str) or not ISO_RE.fullmatch(value):
            raise StateError(f"{key} must be UTC ISO format")
    commits = state.get("commits")
    if not isinstance(commits, dict):
        raise StateError("commits must be an object")
    for commit, entry in commits.items():
        normalize_sha(commit)
        validate_entry(entry)


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise StateError(f"run state does not exist: {path}")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise StateError(f"invalid run state JSON: {exc}") from exc
    validate_state(state)
    return state


def save_state(path: Path, state: dict[str, Any]) -> None:
    state["updated_at_utc"] = now_utc()
    validate_state(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def ensure_entry(state: dict[str, Any], commit: str) -> dict[str, Any]:
    commits = state["commits"]
    entry = commits.setdefault(commit, new_entry())
    validate_entry(entry)
    return entry


def git_commits(repo: Path, marker: str, head: str) -> list[tuple[str, str]]:
    raw = run_git(
        repo,
        "log",
        "--reverse",
        "--topo-order",
        "--format=%H%x1f%s",
        f"{marker}..{head}",
    )
    commits: list[tuple[str, str]] = []
    for line in raw.splitlines():
        if "\x1f" not in line:
            continue
        commit, subject = line.split("\x1f", 1)
        commits.append((commit, subject))
    return commits


def print_result(value: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(value)


def add_state_argument(
    parser: argparse.ArgumentParser, *, required: bool = True
) -> None:
    parser.add_argument("--state", type=Path, required=required)


def cmd_init(args: argparse.Namespace) -> None:
    repo = args.repo.resolve()
    marker = normalize_sha(args.marker or read_marker(repo / args.sync_file))
    head = normalize_sha(
        run_git(repo, "rev-parse", "--verify", f"{args.head}^{{commit}}")
    )
    ancestor = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", marker, head],
        capture_output=True,
    )
    if ancestor.returncode:
        raise StateError(f"sync marker {marker} is not an ancestor of {head}")
    state_path = args.state or default_state_path(repo, marker, head)
    if state_path.exists() and not args.force:
        raise StateError(f"run state already exists: {state_path}")
    save_state(state_path, new_state(marker, head))
    print_result(state_path, args.json)


def cmd_start(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    commit = normalize_sha(args.commit)
    entry = ensure_entry(state, commit)
    if entry["status"] == "complete":
        raise StateError(f"{commit} is already complete")
    entry["status"] = "in_progress"
    entry["started_at_utc"] = now_utc()
    save_state(args.state, state)
    print_result({"commit": commit, "status": entry["status"]}, args.json)


def normalize_path(value: Any) -> str:
    if not isinstance(value, str):
        raise StateError("review paths must be strings")
    path = value.strip()
    if path.startswith("./"):
        path = path[2:]
    if not path:
        raise StateError("review paths cannot be empty")
    return path


def normalize_paths(items: Any) -> list[str]:
    if not isinstance(items, list):
        raise StateError("reviewed_files must be an array")
    return list(dict.fromkeys(normalize_path(item) for item in items))


def normalize_skipped(items: Any) -> list[dict[str, str]]:
    if not isinstance(items, list):
        raise StateError("skipped_files must be an array")
    result: list[dict[str, str]] = []
    for item in items:
        if isinstance(item, str):
            path, reason = item, ""
        elif isinstance(item, dict):
            path = item.get("path")
            reason = str(item.get("reason", "")).strip()
        else:
            raise StateError("each skipped file must be a path or an object")
        result.append({"path": normalize_path(path), "reason": reason})
    return result


def changed_files(repo: Path, ref: str) -> list[str]:
    raw = run_git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", ref)
    return [line for line in raw.splitlines() if line]


def parse_findings(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        raise StateError("review JSON findings must be an array")
    findings: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            raise StateError("each review JSON finding must be an object")
        severity = str(item.get("severity", "")).strip()
        category = str(item.get("category", "")).strip()
        confidence = str(item.get("confidence", "")).strip()
        if severity not in SEVERITIES:
            raise StateError(f"review severity must be one of {sorted(SEVERITIES)}")
        if not category:
            raise StateError("each review JSON finding needs a category")
        if category not in CATEGORIES:
            raise StateError(f"review category must be one of {sorted(CATEGORIES)}")
        if confidence not in CONFIDENCES:
            raise StateError(f"review confidence must be one of {sorted(CONFIDENCES)}")
        path = str(item.get("path", "")).strip()
        line = item.get("line")
        if line is not None and (not isinstance(line, int) or line < 1):
            raise StateError("review finding line must be a positive integer or null")
        evidence: dict[str, str] = {}
        for key in EVIDENCE_FIELDS:
            value = str(item.get(key, "")).strip()
            if not value:
                raise StateError(
                    f"each review JSON finding needs {key}: quote the changed "
                    "code, name a concrete scenario, and state actual and "
                    "expected behavior"
                )
            evidence[key] = value
        if not path and category != "provenance":
            raise StateError("only provenance findings may omit a path")
        summary = str(item.get("summary", "")).strip()
        instruction = str(item.get("instruction", "")).strip()
        if not summary:
            raise StateError("each review JSON finding needs a summary")
        if not instruction:
            raise StateError("each review JSON finding needs an instruction")
        findings.append(
            {
                "severity": severity,
                "category": category,
                "confidence": confidence,
                "path": path,
                "line": line,
                "summary": summary,
                "instruction": instruction,
                **evidence,
            }
        )
    return findings


def normalize_ws(text: str) -> str:
    return " ".join(text.split())


def quote_line_ranges(text: str, quote: str) -> list[tuple[int, int]]:
    lines = [normalize_ws(line) for line in text.splitlines()]
    target = normalize_ws(quote)
    if not target:
        return []
    ranges: list[tuple[int, int]] = []
    for start in range(len(lines)):
        chunk = ""
        for cursor in range(start, len(lines)):
            chunk = f"{chunk} {lines[cursor]}".strip()
            if chunk == target:
                ranges.append((start + 1, cursor + 1))
                break
            if not target.startswith(chunk):
                break
    return ranges


def verify_finding_quotes(repo: Path, findings: list[dict[str, Any]]) -> None:
    for finding in findings:
        path = finding["path"]
        if not path:
            continue
        target = repo / path
        if not target.is_file():
            raise StateError(f"finding path does not exist: {path}")
        ranges = quote_line_ranges(
            target.read_text(encoding="utf-8", errors="replace"), finding["quote"]
        )
        if not ranges:
            raise StateError(
                f"finding quote was not found in {path}: {finding['summary']}"
            )
        line = finding["line"]
        if line is not None and not any(
            start - 5 <= line <= end + 5 for start, end in ranges
        ):
            raise StateError(
                f"finding quote is not near {path}:{line}: {finding['summary']}"
            )


def render_finding(finding: dict[str, Any]) -> str:
    path = finding["path"]
    line = finding["line"]
    location = f"{path}:{line}" if path and line else path
    prefix = "/".join(
        part
        for part in (
            finding["severity"],
            finding["category"],
            finding["confidence"],
        )
        if part
    )
    return (
        f"[{prefix}] {location}: {finding['summary']} -> {finding['instruction']}"
    ).strip()


def render_findings(items: Any) -> str:
    return "\n".join(render_finding(item) for item in parse_findings(items))


def review_tests(items: Any) -> list[str]:
    if not isinstance(items, list):
        raise StateError("review JSON tests must be an array")
    tests: list[str] = []
    for item in items:
        if isinstance(item, str):
            tests.append(item)
        elif isinstance(item, dict) and item.get("command"):
            command = str(item["command"])
            result = str(item.get("result", "")).strip()
            tests.append(f"{command}: {result}" if result else command)
        else:
            raise StateError("each review JSON test needs a command")
    return tests


def normalize_strings(items: Any, name: str) -> list[str]:
    if items is None:
        return []
    if not isinstance(items, list):
        raise StateError(f"review JSON {name} must be an array")
    return [str(item).strip() for item in items if str(item).strip()]


def apply_review_json(
    *,
    state: dict[str, Any],
    entry: dict[str, Any],
    reviewer: str,
    payload: dict[str, Any],
    repo: Path | None,
    changed_ref: str | None,
    integration_shas: list[str],
    prompt_ver: str | None,
    args_verdict: str | None = None,
) -> None:
    parse_reviewer(reviewer)
    if not isinstance(payload, dict):
        raise StateError("review JSON must be an object")
    verdict = payload.get("verdict")
    if verdict not in VERDICTS:
        raise StateError("review JSON verdict must be pass, fix, or revisit")
    if args_verdict and args_verdict != verdict:
        raise StateError("--verdict does not match the review JSON")
    summary = str(payload.get("summary", "")).strip()
    if not summary:
        raise StateError("review JSON needs a one-paragraph summary")
    reviewed_files = normalize_paths(payload.get("reviewed_files", []))
    skipped_files = normalize_skipped(payload.get("skipped_files", []))
    if changed_ref:
        if repo is None:
            raise StateError("review verification requires a repository path")
        expected = set(changed_files(repo, changed_ref))
        for sha in integration_shas:
            expected.update(changed_files(repo, sha))
        covered = set(reviewed_files) | {item["path"] for item in skipped_files}
        missing = sorted(expected - covered)
        if missing:
            raise StateError(
                "review did not cover changed files: " + ", ".join(missing)
            )
    finding_records = parse_findings(payload.get("findings", []))
    if repo is not None and finding_records:
        verify_finding_quotes(repo, finding_records)
    findings = "\n".join(render_finding(item) for item in finding_records)
    tests = review_tests(payload.get("tests", []))
    risk = str(payload.get("residual_risk", "")).strip() or None
    questions = normalize_strings(payload.get("questions"), "questions")
    ruled_out = normalize_strings(payload.get("ruled_out"), "ruled_out")
    previous = entry.get("review") or {}
    rounds = int(previous.get("rounds", 0)) + 1
    if verdict == "fix" and rounds > 2:
        raise StateError("after two fix rounds, record revisit instead")
    review: dict[str, Any] = {
        "verdict": verdict,
        "reviewer": reviewer,
        "rounds": rounds,
        "summary": summary,
        "findings": findings,
        "reviewed_at_utc": now_utc(),
        "prompt_version": prompt_ver or prompt_version(),
    }
    if reviewed_files:
        review["reviewed_files"] = reviewed_files
    if skipped_files:
        review["skipped_files"] = skipped_files
    if finding_records:
        review["finding_records"] = finding_records
    if questions:
        review["questions"] = questions
    if ruled_out:
        review["ruled_out"] = ruled_out
    entry["review"] = review
    if tests:
        entry["tests"] = list(dict.fromkeys(tests))
    if risk is not None:
        entry["residual_risk"] = risk
    entry["status"] = {
        "pass": "reviewed",
        "fix": "needs_fix",
        "revisit": "revisit",
    }[verdict]


def cmd_review(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    commit = normalize_sha(args.commit)
    entry = state["commits"].get(commit)
    if entry is None:
        raise StateError(f"{commit} has not been started")
    if entry.get("status") == "complete":
        raise StateError(f"{commit} is already complete; run start to reopen it")
    reviewer = args.reviewer.strip()
    parse_reviewer(reviewer)
    review_json = getattr(args, "review_json", None)
    integration_shas = [
        normalize_sha(value)
        for value in getattr(args, "integration_commit", None) or []
    ]
    if review_json is not None:
        try:
            payload = json.loads(review_json.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise StateError(f"invalid review JSON: {exc}") from exc
        apply_review_json(
            state=state,
            entry=entry,
            reviewer=reviewer,
            payload=payload,
            repo=Path(getattr(args, "repo", Path("."))).resolve(),
            changed_ref=getattr(args, "changed_files_from", None),
            integration_shas=integration_shas,
            prompt_ver=getattr(args, "prompt_version", None),
            args_verdict=getattr(args, "verdict", None),
        )
    else:
        verdict = args.verdict
        if verdict not in VERDICTS:
            raise StateError("--verdict is required")
        findings = args.findings
        if args.findings_file is not None:
            findings = args.findings_file.read_text(encoding="utf-8").strip()
        if verdict != "pass" and not findings:
            raise StateError("review findings cannot be empty")
        previous = entry.get("review") or {}
        rounds = int(previous.get("rounds", 0)) + 1
        if verdict == "fix" and rounds > 2:
            raise StateError("after two fix rounds, record revisit instead")
        entry["review"] = {
            "verdict": verdict,
            "reviewer": reviewer,
            "rounds": rounds,
            "findings": findings,
            "reviewed_at_utc": now_utc(),
            "prompt_version": prompt_version(),
        }
        if args.test:
            entry["tests"] = list(dict.fromkeys(args.test))
        entry["status"] = {
            "pass": "reviewed",
            "fix": "needs_fix",
            "revisit": "revisit",
        }[verdict]
    save_state(args.state, state)
    print_result(
        {"commit": commit, "status": entry["status"], "review": entry["review"]},
        args.json,
    )


def render_review_prompt(
    *,
    commit: str,
    source_pr: str,
    disposition: str,
    integration_shas: list[str],
    integration_base: str,
    claimed_tests: list[str],
    ledger_entry: str,
    precheck: str,
    worktree: Path,
) -> str:
    integration_text = (
        ", ".join(f"`{sha}`" for sha in integration_shas)
        if integration_shas
        else "none"
    )
    header = "\n".join(
        [
            "# Review inputs",
            "",
            f"- Upstream commit: `{commit}`",
            f"- Upstream PR: {source_pr}",
            f"- Disposition: {disposition}",
            f"- Integration commit(s): {integration_text}",
            f"- Integration base: `{integration_base}`",
            "- Actor's claimed tests: "
            + (", ".join(claimed_tests) if claimed_tests else "none"),
            f"- Ledger entry: {ledger_entry}",
            f"- Precheck JSON: `{precheck}`",
            f"- Review worktree: `{worktree}`",
            f"- Review prompt version: `{prompt_version()}`",
            "",
            "Run every command from the review worktree. The worktree is at the "
            + "integration commit under review; do not modify its tracked files.",
            "",
            "---",
            "",
        ]
    )
    body = REVIEW_PROMPT_FILE.read_text(encoding="utf-8").rstrip()
    footer = (
        "\n\n---\n\nApply the path-specific rules in "
        "`.agents/skills/sync-upstream/REVIEW_RULES.md` from this worktree. Start "
        "with the `matched_rules` subset in the precheck JSON, then apply every "
        "other rule whose pattern matches a changed file.\n"
    )
    return header + body + footer


def ensure_review_worktree(repo: Path, worktree: Path, review_ref: str) -> str:
    target = run_git(repo, "rev-parse", "--verify", f"{review_ref}^{{commit}}")
    listed = run_git(repo, "worktree", "list", "--porcelain")
    registered = any(
        Path(line.split(" ", 1)[1]).resolve() == worktree.resolve()
        for line in listed.splitlines()
        if line.startswith("worktree ")
    )
    if not registered:
        worktree.parent.mkdir(parents=True, exist_ok=True)
        run_git(repo, "worktree", "add", "--detach", str(worktree), target)
    else:
        run_git(worktree, "checkout", "--detach", target)
    head = run_git(worktree, "rev-parse", "HEAD")
    if head != target:
        raise StateError(f"review worktree {worktree} is at {head}, expected {target}")
    return head


def codex_command(
    worktree: Path,
    schema: Path,
    output: Path,
    reviewer: str,
) -> list[str]:
    model, effort = parse_reviewer(reviewer)
    command = [
        "codex",
        "exec",
        "-C",
        str(worktree),
        "--sandbox",
        "workspace-write",
        "--output-schema",
        str(schema),
        "--output-last-message",
        str(output),
    ]
    if model:
        command.extend(["--model", model])
    if effort:
        command.extend(["-c", f"model_reasoning_effort={effort}"])
    command.append("-")
    return command


def launch_codex(command: list[str], prompt_path: Path, log_path: Path) -> int:
    with prompt_path.open("rb") as stdin, log_path.open("wb") as log:
        process = subprocess.Popen(
            command,
            stdin=stdin,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return process.pid


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def cmd_review_prepare(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    commit = normalize_sha(args.commit)
    entry = state["commits"].get(commit)
    if entry is None:
        raise StateError(f"{commit} has not been started")
    if entry.get("status") == "complete":
        raise StateError(f"{commit} is already complete")
    if entry.get("pending_review"):
        raise StateError(
            f"{commit} already has a pending review; collect it before launching "
            "another"
        )
    reviewer = args.reviewer.strip()
    parse_reviewer(reviewer)
    repo = args.repo.resolve()
    worktree = (
        args.worktree or repo / ".tmp" / "sync-run" / "review-worktree"
    ).resolve()
    review_sha = ensure_review_worktree(repo, worktree, args.review_ref)
    integration_shas = [normalize_sha(value) for value in args.integration_commit or []]
    reviews_dir = args.state.resolve().parent / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    name = commit[:12]
    prompt_path = reviews_dir / f"{name}.prompt.md"
    output_path = reviews_dir / f"{name}.json"
    log_path = reviews_dir / f"{name}.log"
    schema_path = reviews_dir / "review-schema.json"
    schema_path.write_text(
        json.dumps(REVIEW_JSON_SCHEMA, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    prompt_path.write_text(
        render_review_prompt(
            commit=commit,
            source_pr=args.source_pr or "none",
            disposition=args.disposition or "adapt",
            integration_shas=integration_shas,
            integration_base=args.review_ref,
            claimed_tests=args.test or [],
            ledger_entry=args.ledger_entry or "none",
            precheck=args.precheck or "none",
            worktree=worktree,
        ),
        encoding="utf-8",
    )
    command = codex_command(worktree, schema_path, output_path, reviewer)
    pid = launch_codex(command, prompt_path, log_path)
    entry["pending_review"] = {
        "reviewer": reviewer,
        "worktree": str(worktree),
        "review_ref": args.review_ref,
        "review_sha": review_sha,
        "integration_commits": integration_shas,
        "prompt_file": str(prompt_path),
        "prompt_version": prompt_version(),
        "output": str(output_path),
        "log": str(log_path),
        "command": shlex.join(command),
        "pid": pid,
        "started_at_utc": now_utc(),
    }
    entry["status"] = "in_progress"
    save_state(args.state, state)
    print_result(
        {
            "commit": commit,
            "pid": pid,
            "reviewer": reviewer,
            "prompt_version": entry["pending_review"]["prompt_version"],
            "prompt_file": str(prompt_path),
            "output": str(output_path),
            "log": str(log_path),
            "worktree": str(worktree),
            "command": shlex.join(command),
        },
        args.json,
    )


def wait_for_review(output: Path, log_path: Path, pid: int, timeout: float) -> None:
    deadline = time.monotonic() + max(timeout, 0.0)

    def log_tail() -> str:
        if not log_path.exists():
            return ""
        return log_path.read_text(encoding="utf-8", errors="replace")[-2000:].strip()

    while True:
        written = output.exists() and output.stat().st_size
        if written:
            try:
                json.loads(output.read_text(encoding="utf-8"))
                return
            except json.JSONDecodeError:
                if not pid_alive(pid):
                    raise StateError(
                        "reviewer wrote invalid JSON; log tail:\n" + log_tail()
                    )
        elif not pid_alive(pid):
            raise StateError(
                "reviewer exited without writing its JSON answer; log tail:\n"
                + log_tail()
            )
        if time.monotonic() >= deadline:
            raise StateError("review is still running; collect again later")
        time.sleep(2)


def cmd_review_collect(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    commit = normalize_sha(args.commit)
    entry = state["commits"].get(commit)
    if entry is None:
        raise StateError(f"{commit} has not been started")
    pending = entry.get("pending_review")
    if not pending:
        raise StateError(f"{commit} has no pending review")
    output_path = Path(pending["output"])
    log_path = Path(pending["log"])
    wait_for_review(output_path, log_path, pending["pid"], args.wait)
    worktree = Path(pending["worktree"])
    dirty = run_git(worktree, "status", "--porcelain", "--untracked-files=no")
    if dirty.strip():
        raise StateError(
            "reviewer modified tracked files in the review worktree:\n" + dirty
        )
    try:
        payload = json.loads(output_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise StateError(f"invalid review JSON: {exc}") from exc
    apply_review_json(
        state=state,
        entry=entry,
        reviewer=pending["reviewer"],
        payload=payload,
        repo=worktree,
        changed_ref=commit,
        integration_shas=list(pending.get("integration_commits", [])),
        prompt_ver=pending.get("prompt_version"),
    )
    entry.pop("pending_review", None)
    save_state(args.state, state)
    print_result(
        {"commit": commit, "status": entry["status"], "review": entry["review"]},
        args.json,
    )


def cmd_complete(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    commit = normalize_sha(args.commit)
    entry = state["commits"].get(commit)
    if entry is None:
        raise StateError(f"{commit} has not been started")
    review = entry.get("review")
    if review is None:
        raise StateError(f"{commit} has no independent review")
    integration = [normalize_sha(value) for value in args.integration_commit]
    if args.disposition == "revisit":
        if review["verdict"] != "revisit":
            raise StateError("a revisit decision needs a revisit review verdict")
        if integration:
            raise StateError("a revisit decision cannot name integration commits")
        entry["status"] = "revisit"
    else:
        if review["verdict"] != "pass":
            raise StateError("completion requires a passing review")
        if args.disposition in {"cherry-pick", "adapt", "replay"} and not integration:
            raise StateError(
                f"{args.disposition} requires at least one integration commit"
            )
        if args.disposition == "skip" and integration:
            raise StateError("a skip decision cannot name integration commits")
        entry["status"] = "complete"
    entry["disposition"] = args.disposition
    entry["integration_commits"] = integration
    if args.test:
        entry["tests"] = list(dict.fromkeys(args.test))
    if args.risk is not None:
        entry["residual_risk"] = args.risk.strip()
    entry["completed_at_utc"] = now_utc()
    save_state(args.state, state)
    print_result(
        {
            "commit": commit,
            "status": entry["status"],
            "disposition": entry["disposition"],
        },
        args.json,
    )


def cmd_show(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True))
        return
    counts = Counter(entry["status"] for entry in state["commits"].values())
    print(f"state: {args.state}")
    print(f"interval: {state['marker']}..{state['head']}")
    print(
        "commits: "
        + ", ".join(f"{name}={counts.get(name, 0)}" for name in sorted(STATUSES))
    )
    for commit, entry in state["commits"].items():
        review = entry.get("review") or {}
        pending = entry.get("pending_review") or {}
        suffix = (
            f" review-pending pid={pending['pid']} output={pending['output']}"
            if pending
            else ""
        )
        print(
            f"{entry['status']:12} {commit[:12]} "
            f"{entry.get('disposition') or '-':12} "
            f"{review.get('verdict') or '-'}{suffix}"
        )


def table_cell(value: Any) -> str:
    return str(value or "").replace("|", "\\|").replace("\n", " ").strip()


def cmd_report(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    ledger: dict[str, dict[str, Any]] = {}
    if args.ledger.exists():
        ledger = {
            commit: record
            for commit, record in latest_by_commit(load_events(args.ledger)).items()
            if record is not None
        }
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for commit, subject in git_commits(
        args.repo.resolve(), state["marker"], state["head"]
    ):
        seen.add(commit)
        entry = state["commits"].get(commit, {})
        record = ledger.get(commit, {})
        review = entry.get("review") or {}
        if entry:
            status = entry.get("status", "pending")
        elif record:
            status = "revisit" if record.get("disposition") == "revisit" else "complete"
        else:
            status = "pending"
        rows.append(
            {
                "commit": commit,
                "subject": entry.get("summary") or record.get("summary") or subject,
                "status": status,
                "disposition": entry.get("disposition")
                or record.get("disposition", ""),
                "integration": entry.get("integration_commits")
                or record.get("integration_commits", []),
                "tests": entry.get("tests") or record.get("tests", []),
                "reviewer": review.get("reviewer") or record.get("reviewer", ""),
                "verdict": review.get("verdict") or record.get("review_verdict", ""),
                "rounds": review.get("rounds") or record.get("review_rounds", ""),
                "findings": review.get("findings") or record.get("review_notes", ""),
                "summary": review.get("summary", ""),
                "reviewed_files": review.get("reviewed_files", []),
                "skipped_files": review.get("skipped_files", []),
                "risk": entry.get("residual_risk", ""),
                "prompt_version": review.get("prompt_version")
                or record.get("review_prompt_version", ""),
                "questions": review.get("questions", []),
                "ruled_out": review.get("ruled_out", []),
            }
        )
    for commit, entry in state["commits"].items():
        if commit in seen:
            continue
        record = ledger.get(commit, {})
        review = entry.get("review") or {}
        rows.append(
            {
                "commit": commit,
                "subject": record.get("summary") or "(not in interval)",
                "status": entry.get("status", "pending"),
                "disposition": entry.get("disposition")
                or record.get("disposition", ""),
                "integration": entry.get("integration_commits")
                or record.get("integration_commits", []),
                "tests": entry.get("tests") or record.get("tests", []),
                "reviewer": review.get("reviewer") or record.get("reviewer", ""),
                "verdict": review.get("verdict") or record.get("review_verdict", ""),
                "rounds": review.get("rounds") or record.get("review_rounds", ""),
                "findings": review.get("findings") or record.get("review_notes", ""),
                "summary": review.get("summary", ""),
                "reviewed_files": review.get("reviewed_files", []),
                "skipped_files": review.get("skipped_files", []),
                "risk": entry.get("residual_risk", ""),
                "prompt_version": review.get("prompt_version")
                or record.get("review_prompt_version", ""),
                "questions": review.get("questions", []),
                "ruled_out": review.get("ruled_out", []),
            }
        )
    lines = [
        f"# Upstream sync {state['marker'][:12]}..{state['head'][:12]}",
        "",
        f"- Marker: `{state['marker']}`",
        f"- Head: `{state['head']}`",
        f"- Generated: {now_utc()}",
        f"- Commits: {len(rows)}",
        "",
        "| Upstream | Subject | Disposition | Status | Review | Integration | Tests |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        review = ""
        if row["verdict"]:
            review = f"{row['verdict']} by {row['reviewer']}"
            if row["rounds"]:
                review += f" (round {row['rounds']})"
        lines.append(
            "| "
            + " | ".join(
                table_cell(value)
                for value in (
                    row["commit"][:12],
                    row["subject"],
                    row["disposition"],
                    row["status"],
                    review,
                    ", ".join(x[:12] for x in row["integration"]),
                    ", ".join(row["tests"]),
                )
            )
            + " |"
        )
    lines.extend(["", "## Details", ""])
    for row in rows:
        lines.extend(
            [
                f"### `{row['commit'][:12]}` {row['subject']}",
                "",
                f"- Status: {row['status']}",
                f"- Disposition: {row['disposition'] or '-'}",
                f"- Integration: {', '.join(row['integration']) or '-'}",
                f"- Review: {row['verdict'] or '-'}"
                f"{f' by {row["reviewer"]}' if row['reviewer'] else ''}"
                f"{f' (round {row["rounds"]})' if row['rounds'] else ''}",
                f"- Summary: {row['summary'] or '-'}",
                f"- Reviewed files: {', '.join(row['reviewed_files']) or '-'}",
                "- Skipped files: "
                + (
                    ", ".join(
                        f"{item['path']} ({item['reason'] or 'no reason'})"
                        for item in row["skipped_files"]
                    )
                    or "-"
                ),
                f"- Findings: {row['findings'] or '-'}",
                f"- Tests: {', '.join(row['tests']) or '-'}",
                f"- Prompt version: {row['prompt_version'] or '-'}",
                f"- Questions: {', '.join(row['questions']) or '-'}",
                f"- Ruled out: {', '.join(row['ruled_out']) or '-'}",
                f"- Residual risk: {row['risk'] or '-'}",
                "",
            ]
        )
    report = "\n".join(lines).rstrip() + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")
        print(args.output)
    else:
        print(report)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    init = subparsers.add_parser("init", help="create an interval checkpoint")
    init.add_argument("--repo", type=Path, default=Path("."))
    init.add_argument("--sync-file", type=Path, default=Path("upstream-sync.yaml"))
    init.add_argument("--marker")
    init.add_argument("--head", default="upstream/master")
    add_state_argument(init, required=False)
    init.add_argument("--force", action="store_true")
    init.add_argument("--json", action="store_true")
    init.set_defaults(handler=cmd_init)

    start = subparsers.add_parser("start", help="mark a commit as in progress")
    add_state_argument(start)
    start.add_argument("--commit", required=True)
    start.add_argument("--json", action="store_true")
    start.set_defaults(handler=cmd_start)

    review = subparsers.add_parser("review", help="record an independent review")
    add_state_argument(review)
    review.add_argument("--commit", required=True)
    findings = review.add_mutually_exclusive_group(required=True)
    findings.add_argument("--findings")
    findings.add_argument("--findings-file", type=Path)
    findings.add_argument("--review-json", type=Path)
    review.add_argument("--verdict", choices=sorted(VERDICTS))
    review.add_argument("--reviewer", default="codex")
    review.add_argument("--repo", type=Path, default=Path("."))
    review.add_argument(
        "--changed-files-from",
        help="check reviewed_files and skipped_files cover this commit's changed files",
    )
    review.add_argument(
        "--integration-commit",
        action="append",
        default=[],
        help="fork integration commit; its changed files also need review coverage",
    )
    review.add_argument("--prompt-version")
    review.add_argument("--test", action="append", default=[])
    review.add_argument("--json", action="store_true")
    review.set_defaults(handler=cmd_review)

    prepare = subparsers.add_parser(
        "review-prepare",
        help="launch an independent Codex review in a reusable worktree",
    )
    add_state_argument(prepare)
    prepare.add_argument("--commit", required=True)
    prepare.add_argument("--repo", type=Path, default=Path("."))
    prepare.add_argument("--reviewer", default="codex")
    prepare.add_argument(
        "--review-ref",
        default="HEAD",
        help="git ref checked out in the review worktree (default: HEAD)",
    )
    prepare.add_argument("--worktree", type=Path)
    prepare.add_argument("--integration-commit", action="append", default=[])
    prepare.add_argument("--disposition", choices=sorted(DISPOSITIONS))
    prepare.add_argument("--source-pr")
    prepare.add_argument("--precheck", help="path to precheck_commit.py JSON output")
    prepare.add_argument("--ledger-entry", help="current ledger record for this commit")
    prepare.add_argument("--test", action="append", default=[])
    prepare.add_argument("--json", action="store_true")
    prepare.set_defaults(handler=cmd_review_prepare)

    collect = subparsers.add_parser(
        "review-collect",
        help="verify and record a pending asynchronous review",
    )
    add_state_argument(collect)
    collect.add_argument("--commit", required=True)
    collect.add_argument("--repo", type=Path, default=Path("."))
    collect.add_argument(
        "--wait",
        type=float,
        default=0.0,
        help="seconds to wait for the reviewer to finish before failing",
    )
    collect.add_argument("--json", action="store_true")
    collect.set_defaults(handler=cmd_review_collect)

    complete = subparsers.add_parser("complete", help="record the final decision")
    add_state_argument(complete)
    complete.add_argument("--commit", required=True)
    complete.add_argument("--disposition", choices=sorted(DISPOSITIONS), required=True)
    complete.add_argument("--integration-commit", action="append", default=[])
    complete.add_argument("--test", action="append", default=[])
    complete.add_argument("--risk")
    complete.add_argument("--json", action="store_true")
    complete.set_defaults(handler=cmd_complete)

    show = subparsers.add_parser("show", help="show checkpoint status")
    add_state_argument(show)
    show.add_argument("--json", action="store_true")
    show.set_defaults(handler=cmd_show)

    report = subparsers.add_parser("report", help="render the interval report")
    add_state_argument(report)
    report.add_argument("--repo", type=Path, default=Path("."))
    report.add_argument("--ledger", type=Path, default=Path("upstream-decisions.jsonl"))
    report.add_argument("--output", type=Path)
    report.set_defaults(handler=cmd_report)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.handler(args)
    except (StateError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
