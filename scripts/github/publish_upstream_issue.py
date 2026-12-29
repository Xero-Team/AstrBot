#!/usr/bin/env python3
"""Maintain one upstream tracking issue and publish advisory triage comments."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from common import (
    ANALYZED_HEAD_RE,
    UPSTREAM_ISSUE_MARKER,
    UPSTREAM_ISSUE_TITLE,
    UPSTREAM_TRIAGE_MARKER,
    CommandError,
    add_labels,
    create_issue_comment,
    escape_markdown,
    extract_marker_head,
    find_bot_marker_comment,
    find_upstream_tracking_issue,
    get_issue_comments,
    gh_api_json,
    inline_code,
    label_names,
    redact_secrets,
    remove_label,
    truncate,
    update_issue_comment,
    write_outputs,
)

UPSTREAM_REPO_URL = "https://github.com/AstrBotDevs/AstrBot"
MAX_ISSUE_LIST = 50
MAX_ISSUE_CHARS = 60_000
MAX_COMMENT_CHARS = 60_000
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class PublishError(RuntimeError):
    """Raised when upstream publish inputs are invalid."""


def status_sentence(status: dict[str, Any]) -> str:
    """Describe the pending classification in plain language."""
    pending = int(status.get("pending_count", 0))
    undecided = int(status.get("undecided_count", 0))
    decided = int(status.get("decided_pending_count", 0))
    if pending == 0:
        return "In sync: no upstream commits are pending after the sync cursor."
    if undecided:
        return (
            f"{pending} pending upstream commit(s); {undecided} have no ledger "
            f"decision and {decided} are decided but cursor-pending."
        )
    return (
        f"{pending} pending upstream commit(s); all have ledger decisions and "
        "the sync cursor has not advanced yet."
    )


def commit_link(sha: str) -> str:
    """Render a validated upstream SHA as a link."""
    if not SHA_RE.match(sha):
        return inline_code(escape_markdown(sha))
    return f"[{inline_code(sha[:12])}]({UPSTREAM_REPO_URL}/commit/{sha})"


def render_issue_body(status: dict[str, Any]) -> str:
    """Render the deterministic tracking issue body."""
    lines = [
        UPSTREAM_ISSUE_MARKER,
        "## Upstream sync tracking",
        "",
        f"- Upstream: {UPSTREAM_REPO_URL} (`{status.get('upstream_ref', 'upstream/master')}`)",
        f"- Fork sync cursor: {inline_code(str(status.get('marker', '')))}",
        f"- Upstream head: {inline_code(str(status.get('upstream_head', '')))}",
        f"- Pending commits: {status.get('pending_count', 0)}",
        f"- Undecided commits: {status.get('undecided_count', 0)}",
        f"- Decided but cursor-pending: {status.get('decided_pending_count', 0)}",
        "",
        status_sentence(status),
        "",
    ]
    undecided = [
        item for item in status.get("undecided") or [] if isinstance(item, dict)
    ]
    if undecided:
        lines.extend(["### Undecided commits (oldest first)", ""])
        for item in undecided[:MAX_ISSUE_LIST]:
            sha = str(item.get("commit", ""))
            subject = escape_markdown(truncate(str(item.get("subject", "")), 200))
            date = escape_markdown(str(item.get("date", "")))
            paths = len(item.get("paths") or [])
            lines.append(f"- {commit_link(sha)} {date} {subject} ({paths} path(s))")
        if len(undecided) > MAX_ISSUE_LIST:
            lines.append(
                f"- _{len(undecided) - MAX_ISSUE_LIST} more undecided commits_"
            )
        lines.append("")
    decided = [
        item for item in status.get("decided_pending") or [] if isinstance(item, dict)
    ]
    if decided:
        lines.extend(
            [
                "### Decided but cursor-pending (no new analysis needed)",
                "",
            ]
        )
        for item in decided[:30]:
            sha = str(item.get("commit", ""))
            subject = escape_markdown(truncate(str(item.get("subject", "")), 200))
            disposition = escape_markdown(str(item.get("disposition") or "unknown"))
            state = escape_markdown(str(item.get("status") or "unknown"))
            lines.append(
                f"- {commit_link(sha)} {subject} "
                f"({inline_code(disposition)}/{inline_code(state)})"
            )
        if len(decided) > 30:
            lines.append(f"- _{len(decided) - 30} more decided commits_")
        lines.append("")
    lines.extend(
        [
            "### Automation notice",
            "",
            "This issue is maintained by `.github/workflows/upstream-watch.yml`.",
            "The workflow only detects pending upstream commits and publishes",
            "advisory AI triage comments. It never edits `upstream-sync.yaml` or",
            "`upstream-decisions.jsonl`, never cherry-picks, and never opens",
            "sync pull requests. Apply syncs with the `sync-upstream` skill and",
            "human review.",
            "",
        ]
    )
    return truncate(
        redact_secrets("\n".join(lines)),
        MAX_ISSUE_CHARS,
        note="\n\n_[issue body truncated]_",
    )


def render_triage_comment(status: dict[str, Any], triage: dict[str, Any]) -> str:
    """Render the rolling advisory triage comment."""
    head = str(status.get("upstream_head", ""))
    undecided_map = {
        str(item.get("commit")): item
        for item in status.get("undecided") or []
        if isinstance(item, dict)
    }
    lines = [
        UPSTREAM_TRIAGE_MARKER,
        "## AI-assisted upstream triage",
        "",
        f"Analyzed upstream head: {head}",
        "",
        f"Sync cursor: {inline_code(str(status.get('marker', '')))}",
        "",
        "### Summary",
        "",
        escape_markdown(str(triage.get("summary", ""))),
        "",
        "### Commit suggestions (advisory only)",
        "",
    ]
    commits = [item for item in triage.get("commits") or [] if isinstance(item, dict)]
    if not commits:
        lines.extend(["No undecided commit suggestions were returned.", ""])
    for item in commits:
        sha = str(item.get("commit", ""))
        meta = undecided_map.get(sha, {})
        subject = escape_markdown(
            truncate(str(meta.get("subject", "upstream commit")), 200)
        )
        lines.append(f"#### {inline_code(sha)} — {subject}")
        lines.append("")
        lines.append(
            f"- Suggested disposition: {inline_code(str(item.get('suggested_disposition', '')))}"
            f" (confidence {escape_markdown(str(item.get('confidence', '')))}, "
            f"conflict risk {escape_markdown(str(item.get('conflict_risk', '')))})"
        )
        codes = ", ".join(
            inline_code(str(code)) for code in item.get("reason_codes") or []
        )
        if codes:
            lines.append(f"- Reason codes: {codes}")
        paths = ", ".join(
            inline_code(str(path)) for path in (item.get("affected_paths") or [])[:20]
        )
        if paths:
            lines.append(f"- Affected paths: {paths}")
        related = ", ".join(str(ref) for ref in item.get("related_issues") or [])
        if related:
            lines.append(f"- Related issues: {related}")
        lines.extend(
            [
                "",
                escape_markdown(str(item.get("rationale", ""))),
                "",
            ]
        )
        questions = item.get("questions") or []
        if questions:
            lines.append("Questions for the maintainer:")
            lines.append("")
            lines.extend(
                f"- {escape_markdown(str(question))}" for question in questions
            )
            lines.append("")
    notes = str(triage.get("overall_notes") or "").strip()
    if notes:
        lines.extend(["### Overall notes", "", escape_markdown(notes), ""])
    lines.extend(
        [
            "### Advisory only",
            "",
            "This comment is advisory AI triage of untrusted upstream commit data.",
            "It is not a ledger record and authorizes no integration. A maintainer",
            "decides dispositions and runs the `sync-upstream` apply workflow with",
            "human review before any sync PR.",
            "",
        ]
    )
    return truncate(
        redact_secrets("\n".join(lines)),
        MAX_COMMENT_CHARS,
        note="\n\n_[comment truncated]_",
    )


def publish_issue(
    repo: str,
    status: dict[str, Any],
) -> tuple[int | None, bool, bool]:
    """Create or update the single tracking issue; return (number, created, updated)."""
    existing = find_upstream_tracking_issue(repo)
    body = render_issue_body(status)
    pending = int(status.get("pending_count", 0))
    if existing is None:
        if pending == 0:
            return None, False, False
        created = gh_api_json(
            f"repos/{repo}/issues",
            method="POST",
            payload={
                "title": UPSTREAM_ISSUE_TITLE,
                "body": body,
                "labels": ["area: upstream-sync", "upstream: pending"],
            },
        )
        return int(created["number"]), True, False
    number = int(existing["number"])
    updated = False
    title = str(existing.get("title") or "")
    if title != UPSTREAM_ISSUE_TITLE or str(existing.get("body") or "") != body:
        gh_api_json(
            f"repos/{repo}/issues/{number}",
            method="PATCH",
            payload={"title": UPSTREAM_ISSUE_TITLE, "body": body},
        )
        updated = True
    labels = set(label_names(existing))
    to_add: set[str] = set()
    if "area: upstream-sync" not in labels:
        to_add.add("area: upstream-sync")
    if pending > 0 and "upstream: pending" not in labels:
        to_add.add("upstream: pending")
    if to_add:
        add_labels(repo, number, to_add)
        updated = True
    if pending == 0 and "upstream: pending" in labels:
        remove_label(repo, number, "upstream: pending")
        updated = True
    return number, False, updated


def publish_comment(
    repo: str,
    number: int,
    status: dict[str, Any],
    triage: dict[str, Any] | None,
    force_comment: bool,
) -> tuple[int | None, bool]:
    """Post or update the rolling triage comment; return (comment_id, updated)."""
    if triage is None:
        return None, False
    if triage.get("kind") != "upstream":
        raise PublishError("triage file is not a validated upstream result")
    head = str(status.get("upstream_head", ""))
    comments = get_issue_comments(repo, number)
    existing = find_bot_marker_comment(comments, UPSTREAM_TRIAGE_MARKER)
    if existing:
        prior_head = extract_marker_head(
            str(existing.get("body", "")), ANALYZED_HEAD_RE
        )
        same_head = prior_head == head
        forced = force_comment or bool(status.get("force_analysis"))
        if same_head and not forced:
            print(f"skip triage comment on #{number}: head {head[:7]} already analyzed")
            return int(existing["id"]), False
        body = render_triage_comment(status, triage)
        update_issue_comment(repo, int(existing["id"]), body)
        return int(existing["id"]), True
    body = render_triage_comment(status, triage)
    created = create_issue_comment(repo, number, body)
    return int(created["id"]), True


def load_json(path: Path) -> dict[str, Any]:
    """Load a JSON object file."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise PublishError(f"{path} must contain a JSON object")
    return payload


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--status", type=Path, required=True)
    parser.add_argument("--triage", type=Path, default=None)
    parser.add_argument("--force-comment", action="store_true")
    args = parser.parse_args(argv)
    try:
        status = load_json(args.status)
        triage = load_json(args.triage) if args.triage else None
        number, created, updated = publish_issue(args.repo, status)
        comment_id: int | None = None
        comment_updated = False
        if number is not None:
            comment_id, comment_updated = publish_comment(
                args.repo,
                number,
                status,
                triage,
                args.force_comment,
            )
    except (CommandError, OSError, ValueError, PublishError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if number is None:
        print("no tracking issue needed: no pending commits and no open issue")
    else:
        print(
            f"tracking issue #{number} created={str(created).lower()} "
            f"updated={str(updated).lower()} comment={comment_id or '-'} "
            f"comment_updated={str(comment_updated).lower()}"
        )
    write_outputs(
        {
            "issue_number": number or "",
            "issue_created": "true" if created else "false",
            "issue_updated": "true" if updated else "false",
            "comment_id": comment_id or "",
            "comment_updated": "true" if comment_updated else "false",
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
