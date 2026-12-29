#!/usr/bin/env python3
"""Parse and validate OpenCode JSON-lines output for review automation."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from common import ALLOWED_REVIEW_LABELS, redact_value, truncate, write_outputs

OPEN_SENTINELS = {
    "review": "<<<ASTRBOT_REVIEW_JSON",
    "upstream": "<<<ASTRBOT_UPSTREAM_JSON",
}
VERDICTS = frozenset({"no_findings", "findings", "needs_discussion"})
SEVERITIES = frozenset({"blocker", "high", "medium", "low", "nit"})
DISPOSITIONS = frozenset({"cherry-pick", "adapt", "skip", "revisit"})
CONFIDENCES = frozenset({"high", "medium", "low"})
RISK_LEVELS = frozenset({"low", "medium", "high"})
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PATH_RE = re.compile(r"^[A-Za-z0-9._\-]+(?:/[A-Za-z0-9._\-]+)*$")
ISSUE_RE = re.compile(r"^#\d+$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9\-]*$")
MAX_STREAM_BYTES = 8 * 1024 * 1024
MAX_TEXT = 4000
MAX_SUMMARY = 2000
MAX_FINDINGS = 40
MAX_UPSTREAM_COMMITS = 200


class ResultError(ValueError):
    """Raised when the model stream does not contain a valid result."""


def read_text_parts(stream_path: Path, max_bytes: int) -> str:
    """Extract assistant text parts from an OpenCode JSONL stream."""
    data = stream_path.read_bytes()
    if len(data) > max_bytes:
        raise ResultError(f"stream exceeds {max_bytes} bytes ({len(data)} bytes)")
    parts: list[str] = []
    for raw_line in data.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") != "text":
            continue
        part = event.get("part")
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            parts.append(part["text"])
    if not parts:
        raise ResultError("no text parts found in OpenCode stream")
    return "\n".join(parts)


def extract_json_block(text: str, kind: str) -> dict[str, Any]:
    """Return the last sentinel-wrapped JSON object in the assistant text."""
    opening = OPEN_SENTINELS[kind]
    pattern = re.compile(re.escape(opening) + r"\s*\n(.*?)\n>>>", re.DOTALL)
    matches = list(pattern.finditer(text))
    if not matches:
        raise ResultError(f"missing {opening} ... >>> block")
    raw = matches[-1].group(1).strip()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ResultError(f"invalid JSON inside sentinel block: {exc}") from exc
    if not isinstance(payload, dict):
        raise ResultError("sentinel JSON must be an object")
    return payload


def _require_str(
    value: Any,
    field: str,
    *,
    allow_empty: bool = False,
    limit: int = MAX_TEXT,
) -> str:
    if not isinstance(value, str):
        raise ResultError(f"{field} must be a string")
    text = value.strip()
    if not text and not allow_empty:
        raise ResultError(f"{field} must not be empty")
    return truncate(text, limit)


def _optional_str(value: Any, field: str, *, limit: int = MAX_SUMMARY) -> str:
    if value is None:
        return ""
    return _require_str(value, field, allow_empty=True, limit=limit)


def _require_list(value: Any, field: str, limit: int) -> list[Any]:
    if not isinstance(value, list):
        raise ResultError(f"{field} must be a list")
    if len(value) > limit:
        raise ResultError(f"{field} has {len(value)} items (limit {limit})")
    return value


def _safe_path(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ResultError(f"{field} must be a string")
    path = value.strip()
    if not PATH_RE.match(path) or ".." in path.split("/"):
        raise ResultError(f"{field} is not a safe repository-relative path")
    return path


def _issue_refs(value: Any, field: str, limit: int = 20) -> list[str]:
    refs: set[str] = set()
    for item in _require_list(value, field, limit):
        if not isinstance(item, str) or not ISSUE_RE.match(item.strip()):
            raise ResultError(f"{field} entries must look like #123")
        refs.add(item.strip())
    return sorted(refs)


def _string_list(
    value: Any, field: str, limit: int, item_limit: int = 200
) -> list[str]:
    items: list[str] = []
    for item in _require_list(value, field, limit):
        items.append(_require_str(item, f"{field} entry", limit=item_limit))
    return items


def _normalize_findings(value: Any) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for index, item in enumerate(_require_list(value, "findings", MAX_FINDINGS)):
        if not isinstance(item, dict):
            raise ResultError(f"findings[{index}] must be an object")
        severity = item.get("severity")
        if severity not in SEVERITIES:
            raise ResultError(f"findings[{index}].severity is invalid")
        line = item.get("line")
        if line is not None and (
            isinstance(line, bool) or not isinstance(line, int) or line < 1
        ):
            raise ResultError(f"findings[{index}].line must be a positive integer")
        findings.append(
            {
                "severity": severity,
                "path": _safe_path(item.get("path"), f"findings[{index}].path"),
                "line": line,
                "title": _require_str(
                    item.get("title"),
                    f"findings[{index}].title",
                    limit=240,
                ),
                "detail": _require_str(
                    item.get("detail"),
                    f"findings[{index}].detail",
                    limit=MAX_TEXT,
                ),
            }
        )
    return findings


def normalize_review(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and bound a pull request review result."""
    verdict = payload.get("verdict")
    if verdict not in VERDICTS:
        raise ResultError("verdict must be no_findings, findings, or needs_discussion")
    findings = _normalize_findings(payload.get("findings", []))
    if verdict == "no_findings" and findings:
        raise ResultError("verdict is no_findings but findings is not empty")
    if verdict == "findings" and not findings:
        raise ResultError("verdict is findings but findings is empty")
    labels: set[str] = set()
    ignored: set[str] = set()
    for item in _require_list(payload.get("labels", []), "labels", 20):
        if not isinstance(item, str):
            raise ResultError("labels entries must be strings")
        name = item.strip()
        if name in ALLOWED_REVIEW_LABELS:
            labels.add(name)
        else:
            ignored.add(name[:80])
    return {
        "kind": "review",
        "verdict": verdict,
        "summary": _require_str(payload.get("summary"), "summary", limit=MAX_SUMMARY),
        "findings": findings,
        "labels": sorted(labels),
        "ignored_labels": sorted(ignored),
        "related_issues": _issue_refs(
            payload.get("related_issues", []),
            "related_issues",
        ),
        "notes": _optional_str(payload.get("notes"), "notes"),
    }


def _normalize_upstream_commit(
    item: Any,
    index: int,
    allowed_shas: set[str] | None,
    seen: dict[str, dict[str, Any]],
) -> str | None:
    if not isinstance(item, dict):
        raise ResultError(f"commits[{index}] must be an object")
    commit = item.get("commit")
    if not isinstance(commit, str) or not SHA_RE.match(commit.strip()):
        raise ResultError(f"commits[{index}].commit must be a full lowercase SHA")
    sha = commit.strip()
    if allowed_shas is not None and sha not in allowed_shas:
        return sha
    disposition = item.get("suggested_disposition")
    if disposition not in DISPOSITIONS:
        raise ResultError(f"commits[{index}].suggested_disposition is invalid")
    confidence = item.get("confidence")
    conflict_risk = item.get("conflict_risk")
    if confidence not in CONFIDENCES:
        raise ResultError(f"commits[{index}].confidence is invalid")
    if conflict_risk not in RISK_LEVELS:
        raise ResultError(f"commits[{index}].conflict_risk is invalid")
    reason_codes = _string_list(
        item.get("reason_codes", []),
        f"commits[{index}].reason_codes",
        12,
        item_limit=60,
    )
    for code in reason_codes:
        if not SLUG_RE.match(code):
            raise ResultError(f"commits[{index}].reason_codes contains invalid code")
    paths = [
        _safe_path(path, f"commits[{index}].affected_paths")
        for path in _require_list(
            item.get("affected_paths", []),
            f"commits[{index}].affected_paths",
            40,
        )
    ]
    seen[sha] = {
        "commit": sha,
        "suggested_disposition": disposition,
        "confidence": confidence,
        "conflict_risk": conflict_risk,
        "reason_codes": sorted(set(reason_codes)),
        "affected_paths": sorted(set(paths)),
        "related_issues": _issue_refs(
            item.get("related_issues", []),
            f"commits[{index}].related_issues",
            10,
        ),
        "rationale": _require_str(
            item.get("rationale"),
            f"commits[{index}].rationale",
        ),
        "questions": _string_list(
            item.get("questions", []),
            f"commits[{index}].questions",
            10,
            item_limit=500,
        ),
    }
    return None


def normalize_upstream(
    payload: dict[str, Any],
    allowed_shas: set[str] | None = None,
) -> dict[str, Any]:
    """Validate and bound an upstream triage result."""
    prepared: dict[str, dict[str, Any]] = {}
    dropped: list[str] = []
    items = _require_list(
        payload.get("commits", []),
        "commits",
        MAX_UPSTREAM_COMMITS,
    )
    for index, item in enumerate(items):
        rejected = _normalize_upstream_commit(item, index, allowed_shas, prepared)
        if rejected:
            dropped.append(rejected)
    return {
        "kind": "upstream",
        "summary": _require_str(payload.get("summary"), "summary", limit=MAX_SUMMARY),
        "commits": list(prepared.values()),
        "dropped_commits": sorted(set(dropped)),
        "overall_notes": _optional_str(payload.get("overall_notes"), "overall_notes"),
    }


def load_allowed_shas(status_path: Path) -> set[str]:
    """Return the undecided commit SHAs from an upstream status report."""
    status = json.loads(status_path.read_text(encoding="utf-8"))
    commits = status.get("undecided")
    if not isinstance(commits, list):
        raise ResultError("status report has no undecided commit list")
    shas: set[str] = set()
    for item in commits:
        if isinstance(item, dict):
            sha = str(item.get("commit") or "")
            if SHA_RE.match(sha):
                shas.add(sha)
    return shas


def main(argv: list[str] | None = None) -> int:
    """Validate a stream file and write the normalized result JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=sorted(OPEN_SENTINELS), required=True)
    parser.add_argument("--stream", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--status", type=Path, default=None)
    parser.add_argument("--max-stream-bytes", type=int, default=MAX_STREAM_BYTES)
    args = parser.parse_args(argv)
    try:
        text = read_text_parts(args.stream, args.max_stream_bytes)
        payload = extract_json_block(text, args.kind)
        if args.kind == "review":
            result = normalize_review(payload)
        else:
            allowed = load_allowed_shas(args.status) if args.status else None
            result = normalize_upstream(payload, allowed)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    redacted = redact_value(result)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(redacted, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    write_outputs({"valid": "true", "kind": args.kind})
    if args.kind == "review":
        print(
            f"valid review verdict={redacted['verdict']} "
            f"findings={len(redacted['findings'])} labels={','.join(redacted['labels'])}"
        )
    else:
        print(
            f"valid upstream summary commits={len(redacted['commits'])} "
            f"dropped={len(redacted['dropped_commits'])}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
