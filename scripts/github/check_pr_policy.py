#!/usr/bin/env python3
"""Evaluate deterministic pull request policy checks."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml
from common import (
    AI_REVIEW_MARKER,
    REVIEWED_HEAD_RE,
    CommandError,
    count_note_sections,
    extract_marker_head,
    find_note,
    get_issue_comments,
    get_pr,
    get_pr_files,
    gh_api_list,
    load_event,
    matches_any,
    write_outputs,
)

ALLOWED_TYPES = (
    "feat",
    "fix",
    "refactor",
    "perf",
    "style",
    "test",
    "docs",
    "build",
    "ops",
    "chore",
)
TITLE_RE = re.compile(
    r"^(?P<type>[a-z]+)(?:\((?P<scope>[^()\s]+)\))?(?P<breaking>!)?: "
    r"(?P<desc>.+)$"
)
BREAKING_FOOTER_RE = re.compile(r"(?m)^BREAKING CHANGE:\s*\S")
OPENAPI_SPEC = "openspec/openapi-v1.yaml"
OPENAPI_GENERATED_PREFIX = "dashboard/src/api/generated/openapi-v1/"
OPENAPI_PUBLIC = "docs/public/openapi.json"
NOTE_MIN_CHARS = 10
SENSITIVE_WARNING = (
    "PR touches security-sensitive paths; ensure the PR states how boundary, "
    "failure paths, and resource limits were verified (AI_POLICY.md)."
)


class PolicyError(RuntimeError):
    """Raised when the policy check cannot run."""


class Report:
    """Collects policy errors and warnings."""

    def __init__(self) -> None:
        self.items: list[tuple[str, str, str]] = []

    def error(self, check: str, message: str) -> None:
        self.items.append(("error", check, message))

    def warning(self, check: str, message: str) -> None:
        self.items.append(("warning", check, message))

    def count(self, level: str) -> int:
        return sum(1 for item in self.items if item[0] == level)

    @property
    def ok(self) -> bool:
        return self.count("error") == 0

    def render(self) -> str:
        lines: list[str] = []
        for level, check, message in self.items:
            lines.append(f"{level.upper()} [{check}] {message}")
        return "\n".join(lines)


def check_title(
    title: str,
    body: str,
    commits: list[dict[str, Any]],
    report: Report,
) -> None:
    """Validate the Conventional Commits PR title and breaking footer."""
    match = TITLE_RE.match(title.strip())
    if not match:
        report.error(
            "title",
            "title must follow Conventional Commits `<type>(<scope>): <description>`",
        )
        return
    kind = match.group("type")
    if kind == "ci":
        report.error("title", "type `ci` is not allowed; use `ops`")
    elif kind not in ALLOWED_TYPES:
        report.error("title", f"type `{kind}` is not in {', '.join(ALLOWED_TYPES)}")
    description = match.group("desc").strip()
    if description.endswith("."):
        report.error("title", "description must not end with a period")
    if description[:1].isupper():
        report.warning("title", "description should start with a lowercase verb")
    if len(title.strip()) > 70:
        report.warning("title", f"title is {len(title.strip())} characters (>70)")
    if match.group("breaking"):
        messages = [body or ""]
        messages.extend(
            str(commit.get("commit", {}).get("message", "")) for commit in commits
        )
        if not any(BREAKING_FOOTER_RE.search(message) for message in messages):
            report.error(
                "title",
                "breaking change marker `!` requires a `BREAKING CHANGE:` footer",
            )


def check_note(body: str, report: Report) -> None:
    """Require exactly one non-empty Human note or Agent note section."""
    sections = count_note_sections(body)
    if sections > 1:
        report.error(
            "note",
            "keep exactly one of `## Human note` or `## Agent note` "
            "and delete the extra section",
        )
        return
    if sections == 0:
        report.error("note", "PR body needs `## Human note` or `## Agent note`")
        return
    note = find_note(body, "human")
    if note is None:
        note = find_note(body, "agent")
    if note is None:
        report.error("note", "PR body needs `## Human note` or `## Agent note`")
        return
    if len(note.strip()) < NOTE_MIN_CHARS:
        report.error("note", "the author note is too short to explain intent")


def check_docs_pairing(paths: list[str], report: Report) -> None:
    """Require docs/zh and docs/en changes to be paired."""
    zh = [path for path in paths if path.startswith("docs/zh/")]
    en = [path for path in paths if path.startswith("docs/en/")]
    if bool(zh) != bool(en):
        missing = "docs/en/" if zh else "docs/zh/"
        report.error("docs", f"documentation change must update {missing} too")


def check_openapi(paths: list[str], report: Report) -> None:
    """Require OpenAPI spec, generated client, public JSON, and tests together."""
    changed = set(paths)
    spec_changed = OPENAPI_SPEC in changed
    generated_changed = any(
        path.startswith(OPENAPI_GENERATED_PREFIX) for path in changed
    )
    public_changed = OPENAPI_PUBLIC in changed
    if spec_changed:
        if not generated_changed:
            report.error(
                "openapi",
                f"{OPENAPI_SPEC} changes must regenerate the Dashboard client",
            )
        if not public_changed:
            report.error(
                "openapi",
                f"{OPENAPI_SPEC} changes must update {OPENAPI_PUBLIC}",
            )
        has_tests = any(
            path.startswith(("tests/", "dashboard/tests/", "docs/tests/"))
            for path in changed
        )
        if not has_tests:
            report.warning("openapi", "OpenAPI changes should include tests")
    if generated_changed and not spec_changed:
        report.error(
            "openapi",
            f"generated OpenAPI client changed without {OPENAPI_SPEC}",
        )
    if public_changed and not spec_changed:
        report.error("openapi", f"{OPENAPI_PUBLIC} changed without {OPENAPI_SPEC}")


def _iter_changed_pyproject_lines(patch: str) -> Iterator[tuple[str, str]]:
    """Yield ``(section, changed line)`` pairs from a pyproject.toml patch.

    Args:
        patch: Unified diff hunk text for pyproject.toml.

    Yields:
        The section header in effect and the stripped added or removed line.
    """
    section = ""
    for line in patch.splitlines():
        if line.startswith("@@"):
            continue
        content = line[1:] if line[:1] in {"+", "-", " "} else line
        stripped = content.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped
            continue
        if not line.startswith(("+", "-")) or line.startswith(("+++", "---")):
            continue
        yield section, stripped


def pyproject_runtime_deps_changed(patch: str) -> bool:
    """Return whether a pyproject.toml patch touches runtime dependencies."""
    for section, stripped in _iter_changed_pyproject_lines(patch):
        if section == "[project]" and re.search(r"\bdependencies\s*=\s*\[", stripped):
            return True
        if (
            section.startswith("[project.optional-dependencies]")
            and stripped
            and not stripped.startswith("#")
        ):
            return True
    return False


def pyproject_dependencies_changed(patch: str) -> bool:
    """Return whether a pyproject.toml patch touches dependency declarations."""
    for section, stripped in _iter_changed_pyproject_lines(patch):
        if section == "[project]" and re.search(r"\bdependencies\s*=\s*\[", stripped):
            return True
        if (
            section.startswith(
                ("[project.optional-dependencies]", "[dependency-groups]")
            )
            and stripped
            and not stripped.startswith("#")
        ):
            return True
    return False


def check_dependencies(files: list[dict[str, Any]], report: Report) -> None:
    """Require lockfile and requirements updates for dependency changes."""
    changed = {
        str(file.get("filename", "")): str(file.get("patch") or "") for file in files
    }
    if "pyproject.toml" not in changed:
        return
    patch = changed["pyproject.toml"]
    if pyproject_dependencies_changed(patch) and "uv.lock" not in changed:
        report.error(
            "dependencies", "dependency changes in pyproject.toml must update uv.lock"
        )
    if pyproject_runtime_deps_changed(patch):
        if "requirements.txt" not in changed:
            report.error(
                "dependencies",
                "runtime dependency changes must update requirements.txt",
            )


def check_ai_review(
    repo: str,
    head_sha: str,
    comments: list[dict[str, Any]],
    report: Report,
) -> None:
    """Require a bot AI review comment bound to the current head SHA."""
    heads: set[str] = set()
    for comment in comments:
        author = str(comment.get("user", {}).get("login", ""))
        body = str(comment.get("body", ""))
        if author != "github-actions[bot]" or AI_REVIEW_MARKER not in body:
            continue
        head = extract_marker_head(body, REVIEWED_HEAD_RE)
        if head:
            heads.add(head)
    if head_sha in heads:
        return
    if heads:
        reviewed = ", ".join(sorted(short_sha(head) for head in heads))
        report.error(
            "ai-review",
            f"AI-assisted review is stale for head {short_sha(head_sha)} "
            f"(latest comment covers {reviewed})",
        )
        return
    report.error(
        "ai-review",
        f"AI-assisted review required for head {short_sha(head_sha)}; "
        "same-repository PRs are reviewed automatically, while fork PRs need "
        "a maintainer `ai-review` label or `/ai-review` comment",
    )


def short_sha(sha: str) -> str:
    """Return the first 7 characters of a SHA."""
    return sha[:7]


def check_sensitive(
    paths: list[str],
    rules_path: Path,
    report: Report,
) -> None:
    """Warn when security-sensitive paths change without narrative checks."""
    try:
        rules = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    except OSError, yaml.YAMLError:
        return
    sensitive = (rules or {}).get("sensitive", {}) if isinstance(rules, dict) else {}
    patterns = sensitive.get("patterns", []) if isinstance(sensitive, dict) else []
    if patterns and any(matches_any(path, patterns) for path in paths):
        report.warning("security", SENSITIVE_WARNING)


def resolve_pr_number(
    event_name: str,
    payload: dict[str, Any],
    explicit: int | None,
) -> int | None:
    """Resolve the pull request number from flags or event payloads."""
    if explicit:
        return int(explicit)
    inputs = payload.get("inputs") or {}
    if isinstance(inputs, dict) and inputs.get("pr"):
        try:
            return int(str(inputs["pr"]).strip())
        except ValueError:
            return None
    if event_name in {"pull_request", "pull_request_target"}:
        pr = payload.get("pull_request") or {}
        if pr.get("number"):
            return int(pr["number"])
        if payload.get("number"):
            return int(payload["number"])
    if event_name == "issue_comment":
        issue = payload.get("issue") or {}
        if issue.get("pull_request") and issue.get("number"):
            return int(issue["number"])
    return None


def evaluate(
    repo: str,
    number: int,
    rules_path: Path,
) -> tuple[Report, dict[str, Any]]:
    """Run every policy check for a pull request."""
    pr = get_pr(repo, number)
    files = get_pr_files(repo, number)
    commits = gh_api_list(f"repos/{repo}/pulls/{number}/commits")[:100]
    comments = get_issue_comments(repo, number)
    paths = [str(file.get("filename", "")) for file in files if file.get("filename")]
    head_sha = str(pr.get("head", {}).get("sha", ""))
    title = str(pr.get("title", ""))
    body = str(pr.get("body") or "")
    report = Report()
    check_title(title, body, commits, report)
    check_note(body, report)
    check_docs_pairing(paths, report)
    check_openapi(paths, report)
    check_dependencies(files, report)
    check_ai_review(repo, head_sha, comments, report)
    check_sensitive(paths, rules_path, report)
    return report, {"head": head_sha, "title": title, "files": len(paths)}


def write_summary(number: int, report: Report, meta: dict[str, Any]) -> None:
    """Append a Markdown summary to the workflow step summary, if present."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    status = "pass" if report.ok else "fail"
    lines = [
        f"### PR policy #{number}: {status}",
        "",
        f"Head: `{meta.get('head', '')}`",
        "",
    ]
    if report.items:
        for level, check, message in report.items:
            lines.append(f"- **{level.upper()}** `{check}`: {message}")
    else:
        lines.append("All policy checks passed.")
    lines.append("")
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write("\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    """Run policy checks and exit non-zero on errors."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", type=int, default=None)
    parser.add_argument("--event-file", type=Path, default=None)
    parser.add_argument(
        "--rules-file",
        type=Path,
        default=Path(".github/label-rules.yml"),
    )
    args = parser.parse_args(argv)
    event = load_event(str(args.event_file) if args.event_file else None)
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    try:
        number = resolve_pr_number(event_name, event, args.pr)
        if number is None:
            raise PolicyError("could not resolve pull request number from event")
        report, meta = evaluate(args.repo, number, args.rules_file)
    except (
        PolicyError,
        CommandError,
        OSError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(report.render() or "all policy checks passed")
    write_summary(number, report, meta)
    write_outputs(
        {
            "pr": number,
            "head": meta["head"],
            "errors": report.count("error"),
            "warnings": report.count("warning"),
            "ok": "true" if report.ok else "false",
        }
    )
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
