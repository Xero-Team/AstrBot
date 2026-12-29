#!/usr/bin/env python3
"""Deterministic label sync and PR/issue triage automation."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import yaml
from common import (
    AI_REVIEW_MARKER,
    REVIEWED_HEAD_RE,
    CommandError,
    add_labels,
    extract_marker_head,
    find_bot_marker_comment,
    find_note,
    get_issue_comments,
    get_pr,
    get_pr_files,
    gh_api_list,
    label_names,
    load_event,
    matches_any,
    remove_label,
    run_gh,
    write_outputs,
)

MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
TITLE_TYPE_RE = re.compile(
    r"^(?P<type>[a-z]+)(?:\((?P<scope>[^()\s]+)\))?(?P<breaking>!)?: "
)
BREAKING_RE = re.compile(r"(?m)^BREAKING CHANGE:")
AI_TRAILER_RE = re.compile(r"(?m)^AI-Generated:\s*true\s*$")
TYPE_LABELS = {
    "fix": "bug",
    "feat": "enhancement",
    "docs": "documentation",
    "perf": "performance",
    "refactor": "task",
    "style": "task",
    "test": "task",
    "build": "task",
    "ops": "task",
    "chore": "task",
}
TITLE_PREFIX_LABELS = {"[bug]": "bug", "[feat]": "enhancement", "[chore]": "task"}
MANAGED_LABEL_PREFIXES = ("size:", "area:")
COLOR_RE = re.compile(r"^[0-9a-fA-F]{6}$")
GENERATED_PATHS = ("astrbot/core/platform/sources/napcat/generated/",)


class TriageError(RuntimeError):
    """Raised for invalid triage configuration or inputs."""


def load_rules(path: Path) -> dict[str, Any]:
    """Load the deterministic label rules mapping."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TriageError(f"{path} must contain a mapping")
    return data


def sync_labels(repo: str, labels_file: Path) -> int:
    """Create or update every managed label definition."""
    labels = yaml.safe_load(labels_file.read_text(encoding="utf-8"))
    if not isinstance(labels, list):
        raise TriageError(f"{labels_file} must contain a list")
    seen: set[str] = set()
    count = 0
    for item in labels:
        if not isinstance(item, dict):
            raise TriageError(f"invalid label entry: {item!r}")
        name = str(item.get("name", "")).strip()
        color = str(item.get("color", "")).strip().lstrip("#")
        description = str(item.get("description", "")).strip()
        if not name or name in seen or not COLOR_RE.match(color):
            raise TriageError(f"invalid label definition: {item!r}")
        seen.add(name)
        run_gh(
            "label",
            "create",
            name,
            "--repo",
            repo,
            "--color",
            color,
            "--description",
            description,
            "--force",
        )
        count += 1
    print(f"synced {count} labels")
    return count


def size_label(files: list[dict[str, Any]], rules: dict[str, Any]) -> str | None:
    """Compute the size bucket while excluding generated and lock files."""
    size_rules = rules.get("size", {}) or {}
    excluded = size_rules.get("excluded_patterns", []) or []
    total = 0
    counted = 0
    for file in files:
        path = str(file.get("filename", ""))
        if not path or matches_any(path, excluded):
            continue
        total += int(file.get("additions", 0)) + int(file.get("deletions", 0))
        counted += 1
    if counted == 0:
        return None
    thresholds = size_rules.get("thresholds", {}) or {}
    for name in ("xs", "s", "m", "l"):
        limit = thresholds.get(name)
        if limit is None:
            continue
        if total <= int(limit):
            return f"size: {name.upper()}"
    return "size: XL"


def area_labels(paths: list[str], rules: dict[str, Any]) -> set[str]:
    """Match changed paths against the configured area rules."""
    area = rules.get("area", {}) or {}
    labels: set[str] = set()
    for rule in area.get("rules", []) or []:
        label = str(rule.get("label", "")).strip()
        patterns = rule.get("patterns", []) or []
        if label and any(matches_any(path, patterns) for path in paths):
            labels.add(label)
    fallback = str(area.get("fallback", "")).strip()
    fallback_patterns = area.get("fallback_patterns", []) or []
    if fallback and any(matches_any(path, fallback_patterns) for path in paths):
        labels.add(fallback)
    if not labels and fallback:
        labels.add(fallback)
    return labels


def risk_labels(
    title: str,
    body: str,
    commits: list[dict[str, Any]],
    paths: list[str],
    rules: dict[str, Any],
) -> set[str]:
    """Add security or breaking-change risk labels."""
    labels: set[str] = set()
    sensitive = rules.get("sensitive", {}) or {}
    label = str(sensitive.get("label", "risk: security")).strip()
    if label and any(
        matches_any(path, sensitive.get("patterns", [])) for path in paths
    ):
        labels.add(label)
    match = TITLE_TYPE_RE.match(title)
    breaking = bool(match and match.group("breaking"))
    if not breaking and BREAKING_RE.search(body or ""):
        breaking = True
    if not breaking:
        breaking = any(
            BREAKING_RE.search(str(commit.get("commit", {}).get("message", "")))
            for commit in commits
        )
    if breaking:
        labels.add("risk: breaking")
    return labels


def is_ai_authored(body: str, commits: list[dict[str, Any]]) -> bool:
    """Detect generated contributions from the Agent note or commit trailers."""
    if find_note(body or "", "agent"):
        return True
    return any(
        AI_TRAILER_RE.search(str(commit.get("commit", {}).get("message", "")))
        for commit in commits
    )


def desired_pr_labels(
    pr: dict[str, Any],
    files: list[dict[str, Any]],
    commits: list[dict[str, Any]],
    rules: dict[str, Any],
) -> set[str]:
    """Compute the deterministic label set for a pull request."""
    title = str(pr.get("title", ""))
    body = str(pr.get("body") or "")
    paths = [str(file.get("filename", "")) for file in files if file.get("filename")]
    labels: set[str] = set()
    match = TITLE_TYPE_RE.match(title)
    if match and match.group("type") in TYPE_LABELS:
        labels.add(TYPE_LABELS[match.group("type")])
    size = size_label(files, rules)
    if size:
        labels.add(size)
    labels.update(area_labels(paths, rules))
    labels.update(risk_labels(title, body, commits, paths, rules))
    if is_ai_authored(body, commits):
        labels.add("ai-authored")
    code_paths = [
        path
        for path in paths
        if path.startswith("astrbot/")
        and path.endswith(".py")
        and not path.startswith(GENERATED_PATHS)
    ]
    test_paths = [
        path
        for path in paths
        if path.startswith("tests/") or path.startswith("docs/tests/")
    ]
    if code_paths and not test_paths:
        labels.add("needs: tests")
    return labels


def is_exempt(item: dict[str, Any], labels: list[str]) -> bool:
    """Return whether maintainer authorship or label exempts automation."""
    association = str(item.get("author_association", ""))
    return association in MAINTAINER_ASSOCIATIONS or "maintainer" in labels


def stale_ai_review_head(repo: str, number: int, head_sha: str) -> bool:
    """Return whether the ai-reviewed label no longer matches the current head."""
    comments = get_issue_comments(repo, number)
    comment = find_bot_marker_comment(comments, AI_REVIEW_MARKER)
    if comment is None:
        return True
    head = extract_marker_head(str(comment.get("body", "")), REVIEWED_HEAD_RE)
    return head != head_sha


def triage_pr(repo: str, number: int, rules: dict[str, Any]) -> int:
    """Apply deterministic labels to a non-exempt pull request."""
    pr = get_pr(repo, number)
    labels = label_names(pr)
    head_sha = str(pr.get("head", {}).get("sha", ""))
    if is_exempt(pr, labels):
        print(f"skip PR #{number}: maintainer-exempt")
        write_outputs({"skipped": "true", "pr": number, "head": head_sha})
        return 0
    files = get_pr_files(repo, number)
    commits = gh_api_list(f"repos/{repo}/pulls/{number}/commits")[:100]
    desired = desired_pr_labels(pr, files, commits, rules)
    existing = set(labels)
    additions = sorted(desired - existing)
    removals = sorted(
        label
        for label in existing
        if label.startswith(MANAGED_LABEL_PREFIXES) and label not in desired
    )
    if "ai-reviewed" in existing and head_sha:
        if stale_ai_review_head(repo, number, head_sha):
            removals.append("ai-reviewed")
    removals = sorted(set(removals))
    for label in removals:
        remove_label(repo, number, label)
    add_labels(repo, number, additions)
    print(
        f"PR #{number}: added={','.join(additions) or '-'} "
        f"removed={','.join(removals) or '-'}"
    )
    write_outputs(
        {
            "skipped": "false",
            "pr": number,
            "head": head_sha,
            "added": ",".join(additions),
            "removed": ",".join(removals),
        }
    )
    return 0


def parse_form_section(body: str, heading: str) -> str:
    """Return the value of a GitHub issue form section."""
    pattern = re.compile(rf"(?ms)^###\s+{re.escape(heading)}\s*\n(.*?)(?=^###\s+|\Z)")
    match = pattern.search(body or "")
    return match.group(1).strip() if match else ""


def desired_issue_labels(
    issue: dict[str, Any],
    rules: dict[str, Any],
) -> tuple[set[str], set[str]]:
    """Compute add-only labels for an issue and return (additions, existing)."""
    title = str(issue.get("title", "")).strip()
    body = str(issue.get("body") or "")
    existing = set(label_names(issue))
    desired: set[str] = set()
    for prefix, label in TITLE_PREFIX_LABELS.items():
        if title.lower().startswith(prefix):
            desired.add(label)
    affected = parse_form_section(body, "Affected area")
    issue_areas = (rules.get("issue_areas", {}) or {}).get(affected)
    if isinstance(issue_areas, list):
        desired.update(str(label) for label in issue_areas if str(label).strip())
    author = parse_form_section(body, "Author").strip().lower()
    if author == "agent" or find_note(body, "agent"):
        desired.add("ai-authored")
    if not desired.intersection({"bug", "enhancement", "task"}) and not existing:
        desired.add("task")
    desired.add("needs: triage")
    return desired - existing, existing


def triage_issue(repo: str, number: int, rules: dict[str, Any]) -> int:
    """Apply add-only deterministic labels to a non-exempt issue."""
    from common import get_issue

    issue = get_issue(repo, number)
    if issue.get("pull_request"):
        print(f"skip #{number}: pull request, not an issue")
        write_outputs({"skipped": "true", "issue": number})
        return 0
    labels = label_names(issue)
    if is_exempt(issue, labels):
        print(f"skip issue #{number}: maintainer-exempt")
        write_outputs({"skipped": "true", "issue": number})
        return 0
    additions, _ = desired_issue_labels(issue, rules)
    add_labels(repo, number, additions)
    print(f"issue #{number}: added={','.join(sorted(additions)) or '-'}")
    write_outputs(
        {
            "skipped": "false",
            "issue": number,
            "added": ",".join(sorted(additions)),
        }
    )
    return 0


def resolve_number(value: int | None, event: dict[str, Any], kind: str) -> int:
    """Resolve the issue or PR number from CLI flag or event payload."""
    if value:
        return int(value)
    if kind == "pr":
        pr = event.get("pull_request") or {}
        if pr.get("number"):
            return int(pr["number"])
        issue = event.get("issue") or {}
        if issue.get("number"):
            return int(issue["number"])
        raise TriageError("could not resolve pull request number from event")
    issue = event.get("issue") or {}
    if issue.get("number"):
        return int(issue["number"])
    raise TriageError("could not resolve issue number from event")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync = subparsers.add_parser("sync-labels", help="sync managed labels")
    sync.add_argument("--repo", required=True)
    sync.add_argument(
        "--labels-file",
        type=Path,
        default=Path(".github/labels.yml"),
    )

    pr = subparsers.add_parser("pr", help="triage a pull request")
    pr.add_argument("--repo", required=True)
    pr.add_argument("--pr", type=int, default=None)
    pr.add_argument("--event-file", type=Path, default=None)
    pr.add_argument(
        "--rules-file",
        type=Path,
        default=Path(".github/label-rules.yml"),
    )

    issue = subparsers.add_parser("issue", help="triage an issue")
    issue.add_argument("--repo", required=True)
    issue.add_argument("--issue", type=int, default=None)
    issue.add_argument("--event-file", type=Path, default=None)
    issue.add_argument(
        "--rules-file",
        type=Path,
        default=Path(".github/label-rules.yml"),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run a triage subcommand."""
    args = build_parser().parse_args(argv)
    try:
        if args.command == "sync-labels":
            sync_labels(args.repo, args.labels_file)
            return 0
        rules = load_rules(args.rules_file)
        if args.command == "pr":
            event = load_event(str(args.event_file) if args.event_file else None)
            number = resolve_number(args.pr, event, "pr")
            return triage_pr(args.repo, number, rules)
        event = load_event(str(args.event_file) if args.event_file else None)
        number = resolve_number(args.issue, event, "issue")
        return triage_issue(args.repo, number, rules)
    except (TriageError, CommandError, OSError, ValueError, yaml.YAMLError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
