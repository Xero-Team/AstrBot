#!/usr/bin/env python3
"""Publish a validated AI review comment and advisory labels."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from common import (
    AI_REVIEW_MARKER,
    ALLOWED_REVIEW_LABELS,
    CommandError,
    add_labels,
    create_issue_comment,
    escape_markdown,
    find_bot_marker_comment,
    get_issue_comments,
    get_pr,
    inline_code,
    label_names,
    redact_secrets,
    truncate,
    update_issue_comment,
    write_outputs,
)

MAX_COMMENT_CHARS = 60_000
SAFE_URL_RE = re.compile(r"^https://github\.com/[A-Za-z0-9._/\-]+$")


class PublishError(RuntimeError):
    """Raised when publishing inputs are invalid."""


def safe_run_url(value: str) -> str | None:
    """Return a validated workflow run URL or None."""
    candidate = value.strip()
    if candidate and SAFE_URL_RE.match(candidate):
        return candidate
    return None


def render_finding(finding: dict[str, Any]) -> list[str]:
    """Render one validated finding as safe Markdown lines."""
    path = inline_code(str(finding.get("path", "")))
    line = finding.get("line")
    location = f"{path}:{int(line)}" if isinstance(line, int) else path
    severity = escape_markdown(str(finding.get("severity", "")))
    title = escape_markdown(str(finding.get("title", "")))
    detail = escape_markdown(str(finding.get("detail", "")))
    return [
        f"#### {severity} — {location} — {title}",
        "",
        detail,
        "",
    ]


def render_comment(
    result: dict[str, Any],
    meta: dict[str, Any],
    run_url: str | None,
) -> str:
    """Render the single rolling AI review comment for a PR."""
    lines = [
        AI_REVIEW_MARKER,
        "## AI-assisted review",
        "",
        f"Reviewed head: {meta.get('head_sha', '')}",
        "",
        f"Verdict: {escape_markdown(str(result.get('verdict', '')))}",
        "",
    ]
    model = str(meta.get("model") or "").strip()
    if model:
        lines.extend([f"Model: {inline_code(model)}", ""])
    if run_url:
        lines.extend([f"Run: {run_url}", ""])
    lines.extend(
        [
            "### Summary",
            "",
            escape_markdown(str(result.get("summary", ""))),
            "",
        ]
    )
    findings = result.get("findings") or []
    lines.extend(["### Findings", ""])
    if not findings:
        lines.extend(["No findings reported by this review.", ""])
    for finding in findings:
        lines.extend(render_finding(finding))
    labels = [
        str(label)
        for label in result.get("labels", [])
        if str(label) in ALLOWED_REVIEW_LABELS
    ]
    lines.extend(["### Suggested advisory labels", ""])
    if labels:
        lines.append(
            "The deterministic publisher applied these whitelisted labels: "
            + ", ".join(inline_code(label) for label in sorted(set(labels)))
        )
    else:
        lines.append("No additional advisory labels suggested.")
    lines.append("")
    related = result.get("related_issues") or []
    if related:
        lines.extend(
            [
                "### Related issues",
                "",
                ", ".join(str(ref) for ref in related),
                "",
            ]
        )
    notes = str(result.get("notes") or "").strip()
    if notes:
        lines.extend(
            [
                "### Notes",
                "",
                escape_markdown(notes),
                "",
            ]
        )
    lines.extend(
        [
            "### Advisory only",
            "",
            "This comment is an AI-assisted review of untrusted PR content. It is",
            "advisory: a human maintainer reviews and merges. The automation does",
            "not approve, request changes, merge, close, or push to this PR.",
            "",
        ]
    )
    body = redact_secrets("\n".join(lines))
    return truncate(body, MAX_COMMENT_CHARS, note="\n\n_[comment truncated]_")


def load_inputs(
    result_path: Path, meta_path: Path
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load and sanity-check the result and metadata JSON files."""
    result = json.loads(result_path.read_text(encoding="utf-8"))
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(result, dict) or result.get("kind") != "review":
        raise PublishError("result file is not a validated review result")
    if not isinstance(meta, dict):
        raise PublishError("metadata file must be an object")
    for key in ("pr_number", "head_sha"):
        if not meta.get(key):
            raise PublishError(f"metadata is missing {key}")
    return result, meta


def publish(
    repo: str,
    result: dict[str, Any],
    meta: dict[str, Any],
    run_url: str | None,
) -> int:
    """Publish the review comment and labels if the reviewed head is current."""
    number = int(meta["pr_number"])
    reviewed_head = str(meta["head_sha"])
    pr = get_pr(repo, number)
    if pr.get("state") != "open" or pr.get("merged"):
        print(f"skip PR #{number}: not open")
        write_outputs({"published": "false", "reason": "not-open", "pr": number})
        return 0
    current_head = str((pr.get("head") or {}).get("sha", ""))
    if current_head != reviewed_head:
        print(
            f"skip PR #{number}: reviewed head {reviewed_head[:7]} is stale "
            f"(current {current_head[:7]})"
        )
        write_outputs(
            {
                "published": "false",
                "reason": "stale-head",
                "pr": number,
                "head": current_head,
            }
        )
        return 0
    body = render_comment(result, meta, run_url)
    comments = get_issue_comments(repo, number)
    existing = find_bot_marker_comment(comments, AI_REVIEW_MARKER)
    if existing:
        comment_id = int(existing["id"])
        update_issue_comment(repo, comment_id, body)
        action = "updated"
    else:
        created = create_issue_comment(repo, number, body)
        comment_id = int(created["id"])
        action = "created"
    existing_labels = set(label_names(pr))
    candidates = {
        str(label)
        for label in result.get("labels", [])
        if str(label) in ALLOWED_REVIEW_LABELS
    }
    candidates.add("ai-reviewed")
    to_add = sorted(candidates - existing_labels)
    add_labels(repo, number, to_add)
    print(
        f"PR #{number}: {action} review comment {comment_id} "
        f"labels added={','.join(to_add) or '-'}"
    )
    write_outputs(
        {
            "published": "true",
            "reason": "published",
            "pr": number,
            "head": reviewed_head,
            "comment_id": comment_id,
            "labels": ",".join(to_add),
        }
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--metadata", type=Path, required=True)
    parser.add_argument("--run-url", default="")
    args = parser.parse_args(argv)
    try:
        result, meta = load_inputs(args.result, args.metadata)
    except (OSError, ValueError, PublishError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    run_url = safe_run_url(args.run_url or os.environ.get("AI_REVIEW_RUN_URL", ""))
    try:
        return publish(args.repo, result, meta, run_url)
    except (CommandError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
