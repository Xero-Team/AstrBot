#!/usr/bin/env python3
"""Gate AI review runs for PR events, maintainer commands, and dispatches."""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Any

from common import (
    AI_REVIEW_MARKER,
    REVIEWED_HEAD_RE,
    CommandError,
    extract_marker_head,
    find_bot_marker_comment,
    get_issue_comments,
    get_pr,
    load_event,
    write_outputs,
)

MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
COMMAND_RE = re.compile(r"(?m)^\s*/ai-review\s*$")
AUTO_ACTIONS = frozenset({"opened", "synchronize", "reopened", "ready_for_review"})


class GateError(RuntimeError):
    """Raised when the gate cannot resolve its inputs."""


def command_in_body(body: str) -> bool:
    """Return whether a comment contains an exact /ai-review command line."""
    return bool(COMMAND_RE.search(body or ""))


def skip(reason: str, number: int | None = None) -> int:
    """Emit a skip decision and return success."""
    outputs: dict[str, Any] = {"should_run": "false", "reason": reason}
    if number:
        outputs["pr_number"] = number
    print(f"skip AI review: {reason}")
    write_outputs(outputs)
    return 0


def decide_from_issue_comment(
    event: dict[str, Any],
) -> tuple[int | None, str | None, bool]:
    """Return (pr_number, skip_reason, force) for an issue_comment event."""
    issue = event.get("issue") or {}
    comment = event.get("comment") or {}
    if not issue.get("pull_request"):
        return None, "comment-not-on-pr", False
    number = int(issue.get("number") or 0)
    association = str(comment.get("author_association", ""))
    if association not in MAINTAINER_ASSOCIATIONS:
        return number, "command-not-from-maintainer", False
    if str(comment.get("user", {}).get("login", "")).endswith("[bot]"):
        return number, "command-from-bot", False
    if not command_in_body(str(comment.get("body", ""))):
        return number, "no-ai-review-command", False
    return number, None, True


def decide_from_pull_request(
    event: dict[str, Any],
) -> tuple[int | None, str | None, bool]:
    """Return (pr_number, skip_reason, force) for a pull_request_target event."""
    pr = event.get("pull_request") or {}
    number = int(pr.get("number") or event.get("number") or 0)
    action = str(event.get("action", ""))
    label = str((event.get("label") or {}).get("name", ""))
    if action == "labeled":
        if label != "ai-review":
            return number, "label-not-ai-review", False
        return number, None, True
    if action not in AUTO_ACTIONS:
        return number, f"unsupported-action-{action or 'unknown'}", False
    if not number:
        return None, "missing-pr-number", False
    return number, None, False


def check_auto_gate(
    pr: dict[str, Any],
    repo: str,
    *,
    manual: bool,
) -> str | None:
    """Return a skip reason when automatic review is not allowed."""
    if pr.get("state") != "open" or pr.get("merged"):
        return "pr-not-open"
    labels = {
        str(label.get("name", ""))
        for label in pr.get("labels") or []
        if isinstance(label, dict)
    }
    head_repo = str((pr.get("head", {}).get("repo") or {}).get("full_name", ""))
    if head_repo != repo and not manual and "ai-review" not in labels:
        return "external-fork-gated"
    if pr.get("draft") and not manual and "ai-review" not in labels:
        return "draft-pr"
    return None


def already_reviewed(repo: str, number: int, head_sha: str) -> bool:
    """Return whether a bot review comment already covers this head SHA."""
    comments = get_issue_comments(repo, number)
    comment = find_bot_marker_comment(comments, AI_REVIEW_MARKER)
    if comment is None:
        return False
    return (
        extract_marker_head(str(comment.get("body", "")), REVIEWED_HEAD_RE) == head_sha
    )


def run(args: argparse.Namespace) -> int:
    """Evaluate the event and emit workflow outputs."""
    event = load_event(str(args.event_file) if args.event_file else None)
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    force = bool(args.force)
    manual = bool(args.force)
    if args.pr:
        number: int | None = int(args.pr)
        manual = True
    elif event_name == "issue_comment":
        number, reason, event_force = decide_from_issue_comment(event)
        if reason:
            return skip(reason, number)
        force = force or event_force
        manual = True
    elif event_name in {"pull_request_target", "pull_request"}:
        number, reason, event_force = decide_from_pull_request(event)
        if reason:
            return skip(reason, number)
        force = force or event_force
        manual = manual or event_force
    elif event_name == "workflow_dispatch":
        inputs = event.get("inputs") or {}
        raw_pr = str(inputs.get("pr") or "").strip()
        if not raw_pr.isdigit():
            return skip("missing-dispatch-pr")
        number = int(raw_pr)
        force = force or str(inputs.get("force", "")).lower() in {"true", "1"}
        manual = True
    else:
        return skip(f"unsupported-event-{event_name or 'unknown'}")
    if not number:
        return skip("missing-pr-number")
    try:
        pr = get_pr(args.repo, number)
        gate_reason = check_auto_gate(pr, args.repo, manual=manual)
        if gate_reason:
            return skip(gate_reason, number)
        head_sha = str((pr.get("head") or {}).get("sha", ""))
        base_sha = str((pr.get("base") or {}).get("sha", ""))
        if not head_sha or not base_sha:
            raise GateError("pull request is missing head or base SHA")
        if not force and already_reviewed(args.repo, number, head_sha):
            return skip("already-reviewed", number)
    except (CommandError, GateError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    head_repo = str((pr.get("head", {}).get("repo") or {}).get("full_name", ""))
    print(
        f"run AI review for PR #{number} head={head_sha[:7]} base={base_sha[:7]} "
        f"force={str(force).lower()} fork={str(head_repo != args.repo).lower()}"
    )
    write_outputs(
        {
            "should_run": "true",
            "reason": "eligible",
            "pr_number": number,
            "head_sha": head_sha,
            "base_sha": base_sha,
            "force": "true" if force else "false",
            "from_fork": "true" if head_repo != args.repo else "false",
        }
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", type=int, default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--event-file", type=Path, default=None)
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
