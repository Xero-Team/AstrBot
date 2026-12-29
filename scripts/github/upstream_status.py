#!/usr/bin/env python3
"""Classify the pending upstream interval for watch automation."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from common import (
    ANALYZED_HEAD_RE,
    UPSTREAM_TRIAGE_MARKER,
    CommandError,
    extract_marker_head,
    find_bot_marker_comment,
    find_upstream_tracking_issue,
    get_issue_comments,
    write_outputs,
)

SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class StatusError(RuntimeError):
    """Raised when upstream inspection fails."""


def inspect_upstream(
    repo_path: Path,
    inspect_script: Path,
    sync_file: str,
    decisions_file: str,
    remote: str,
    branch: str | None,
) -> dict[str, Any]:
    """Invoke the shared upstream inspection script and parse its JSON."""
    command = [
        sys.executable,
        str(inspect_script),
        "--repo",
        str(repo_path),
        "--sync-file",
        sync_file,
        "--decisions-file",
        decisions_file,
        "--remote",
        remote,
        "--json",
    ]
    if branch:
        command.extend(["--branch", branch])
    completed = subprocess.run(command, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise StatusError(detail or "upstream inspection failed")
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise StatusError(f"inspect_upstream returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise StatusError("inspect_upstream report must be an object")
    return payload


def classify_commit(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize one upstream commit and its ledger decision."""
    commit = str(item.get("commit", ""))
    base = {
        "commit": commit,
        "date": str(item.get("date", "")),
        "subject": str(item.get("subject", "")),
        "paths": [str(path) for path in item.get("paths") or []],
    }
    decision = item.get("decision")
    if not isinstance(decision, dict):
        base["decided"] = False
        return base
    base.update(
        {
            "decided": True,
            "disposition": decision.get("disposition"),
            "status": decision.get("status"),
            "summary": decision.get("summary"),
            "recorded_at_utc": decision.get("recorded_at_utc"),
            "reviewed_at_utc": decision.get("reviewed_at_utc"),
            "reason_codes": list(decision.get("reason_codes") or []),
        }
    )
    return base


def build_report(
    inspect_report: dict[str, Any],
    *,
    prior_head: str | None,
    force_analysis: bool,
    existing_issue: bool,
    issue_number: int | None,
) -> dict[str, Any]:
    """Classify pending commits into undecided and decided-pending buckets."""
    marker = str(inspect_report.get("marker", ""))
    upstream_head = str(inspect_report.get("upstream_head", ""))
    if not SHA_RE.match(marker) or not SHA_RE.match(upstream_head):
        raise StatusError("inspection report is missing full marker or head SHAs")
    commits = [classify_commit(item) for item in inspect_report.get("commits") or []]
    undecided = [commit for commit in commits if not commit["decided"]]
    decided_pending = [commit for commit in commits if commit["decided"]]
    pending = len(commits)
    if pending == 0:
        status = "no_pending"
    elif undecided:
        status = "pending_undecided"
    else:
        status = "pending_decided_only"
    already = bool(prior_head and prior_head == upstream_head)
    run_analysis = bool(undecided) and (force_analysis or not already)
    return {
        "status": status,
        "marker": marker,
        "upstream_ref": str(inspect_report.get("upstream_ref", "")),
        "upstream_head": upstream_head,
        "pending_count": pending,
        "undecided_count": len(undecided),
        "decided_pending_count": len(decided_pending),
        "undecided": undecided,
        "decided_pending": decided_pending,
        "prior_triage_head": prior_head,
        "already_analyzed": already,
        "existing_issue": existing_issue,
        "issue_number": issue_number,
        "force_analysis": force_analysis,
        "run_analysis": run_analysis,
    }


def lookup_existing(repo: str) -> tuple[bool, int | None, str | None]:
    """Find the open tracking issue and the head its triage comment covers."""
    try:
        issue = find_upstream_tracking_issue(repo)
    except CommandError as exc:
        print(f"warning: could not list tracking issues: {exc}", file=sys.stderr)
        return False, None, None
    if not issue:
        return False, None, None
    number = int(issue.get("number") or 0) or None
    if not number:
        return True, None, None
    try:
        comments = get_issue_comments(repo, number)
    except CommandError as exc:
        print(f"warning: could not list issue comments: {exc}", file=sys.stderr)
        return True, number, None
    comment = find_bot_marker_comment(comments, UPSTREAM_TRIAGE_MARKER)
    prior = None
    if comment:
        prior = extract_marker_head(str(comment.get("body", "")), ANALYZED_HEAD_RE)
    return True, number, prior


def emit_outputs(report: dict[str, Any]) -> None:
    """Write report fields to GitHub Actions outputs."""
    write_outputs(
        {
            "status": report.get("status", "error"),
            "marker": report.get("marker", ""),
            "upstream_head": report.get("upstream_head", ""),
            "pending_count": report.get("pending_count", 0),
            "undecided_count": report.get("undecided_count", 0),
            "decided_pending_count": report.get("decided_pending_count", 0),
            "run_analysis": "true" if report.get("run_analysis") else "false",
            "existing_issue": "true" if report.get("existing_issue") else "false",
            "issue_number": report.get("issue_number") or "",
            "already_analyzed": "true" if report.get("already_analyzed") else "false",
        }
    )


def main(argv: list[str] | None = None) -> int:
    """Inspect upstream, write a status report, and emit workflow outputs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-path", type=Path, default=Path("."))
    parser.add_argument(
        "--inspect-script",
        type=Path,
        default=Path(".agents/skills/sync-upstream/scripts/inspect_upstream.py"),
    )
    parser.add_argument("--sync-file", default="upstream-sync.yaml")
    parser.add_argument("--decisions-file", default="upstream-decisions.jsonl")
    parser.add_argument("--remote", default="upstream")
    parser.add_argument("--branch", default=None)
    parser.add_argument("--repo", default=None)
    parser.add_argument("--force-analysis", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        inspect_report = inspect_upstream(
            args.repo_path,
            args.inspect_script,
            args.sync_file,
            args.decisions_file,
            args.remote,
            args.branch,
        )
        existing_issue = False
        issue_number: int | None = None
        prior_head: str | None = None
        if args.repo:
            existing_issue, issue_number, prior_head = lookup_existing(args.repo)
        report = build_report(
            inspect_report,
            prior_head=prior_head,
            force_analysis=args.force_analysis,
            existing_issue=existing_issue,
            issue_number=issue_number,
        )
    except StatusError as exc:
        error_report: dict[str, Any] = {
            "status": "error",
            "error": str(exc),
            "run_analysis": False,
            "upstream_head": "",
            "marker": "",
            "pending_count": 0,
            "undecided_count": 0,
            "decided_pending_count": 0,
            "existing_issue": False,
            "issue_number": None,
            "already_analyzed": False,
        }
        if "not an ancestor" in str(exc).lower():
            error_report["status"] = "marker_not_ancestor"
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(error_report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        emit_outputs(error_report)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    emit_outputs(report)
    print(
        f"upstream status={report['status']} pending={report['pending_count']} "
        f"undecided={report['undecided_count']} "
        f"decided_pending={report['decided_pending_count']} "
        f"run_analysis={str(report['run_analysis']).lower()} "
        f"head={report['upstream_head'][:7]}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
