"""Shared helpers for the repository GitHub automation scripts."""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

BOT_LOGIN = "github-actions[bot]"

AI_REVIEW_MARKER = "<!-- astrbot-ai-review:v1 -->"
UPSTREAM_ISSUE_MARKER = "<!-- astrbot-upstream-watch:v1 -->"
UPSTREAM_ISSUE_TITLE = "Upstream sync tracking"
UPSTREAM_TRIAGE_MARKER = "<!-- astrbot-upstream-triage:v1 -->"
ALLOWED_REVIEW_LABELS = frozenset(
    {
        "needs: info",
        "needs: reproduction",
        "needs: tests",
        "risk: security",
        "risk: breaking",
        "waiting-on-author",
    }
)
REVIEWED_HEAD_RE = re.compile(r"(?m)^Reviewed head:\s*([0-9a-f]{40})\s*$")
ANALYZED_HEAD_RE = re.compile(r"(?m)^Analyzed upstream head:\s*([0-9a-f]{40})\s*$")

SENSITIVE_ENV_NAMES = (
    "ASTRBOT_REVIEW_API_KEY",
    "ASTRBOT_REVIEW_TAVILY_API_KEY",
    "ASTRBOT_REVIEW_BASE_URL",
    "TAVILY_API_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
)

_SECRET_PATTERNS = (
    (
        re.compile(r"\b(?:sk|tvly)[-_][A-Za-z0-9_\-]{8,}"),
        lambda match: "[redacted]",
    ),
    (
        re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{8,}"),
        lambda match: "[redacted]",
    ),
    (
        re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{8,}"),
        lambda match: f"{match.group(1)}[redacted]",
    ),
)

_MARKER_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HEADING_RE = re.compile(r"(?m)^#{2,3}\s+(.+?)\s*$")


class CommandError(RuntimeError):
    """Raised when a subprocess command exits non-zero."""


def now_utc() -> str:
    """Return the current UTC time in the repository's ISO-8601 format."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def run_command(
    args: list[str],
    *,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Run a command and return stdout, raising on a non-zero exit."""
    completed = subprocess.run(
        args,
        input=input_text,
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise CommandError(f"{' '.join(args[:4])}: {detail or 'command failed'}")
    return completed.stdout


def run_gh(
    *args: str,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Run the GitHub CLI and return stdout."""
    return run_command(["gh", *args], input_text=input_text, env=env)


def gh_json(*args: str, input_text: str | None = None) -> Any:
    """Run the GitHub CLI and parse its JSON stdout."""
    output = run_gh(*args, input_text=input_text).strip()
    if not output:
        return None
    return json.loads(output)


def gh_api_list(endpoint: str) -> list[dict[str, Any]]:
    """Fetch a paginated GitHub REST list endpoint."""
    payload = gh_json("api", "--paginate", "--slurp", endpoint)
    if payload is None:
        return []
    if isinstance(payload, list):
        if payload and all(isinstance(item, list) for item in payload):
            return [item for page in payload for item in page]
        return payload
    raise CommandError(f"expected a JSON list from {endpoint}")


def gh_api_json(
    endpoint: str,
    *,
    method: str = "GET",
    payload: Any | None = None,
) -> Any:
    """Call a GitHub REST endpoint with an optional JSON body."""
    args = ["api", "-X", method, endpoint]
    input_text = None
    if payload is not None:
        args.extend(["--input", "-"])
        input_text = json.dumps(payload)
    return gh_json(*args, input_text=input_text)


def write_outputs(outputs: dict[str, Any]) -> None:
    """Write GitHub Actions outputs and echo them for local runs."""
    path = os.environ.get("GITHUB_OUTPUT")
    lines = []
    for key, value in outputs.items():
        if isinstance(value, bool):
            text = "true" if value else "false"
        else:
            text = str(value)
        lines.append(f"{key}={text}")
    for line in lines:
        print(line)
    if path:
        with Path(path).open("a", encoding="utf-8") as stream:
            for line in lines:
                stream.write(f"{line}\n")


def load_event(path: str | None = None) -> dict[str, Any]:
    """Load the GitHub Actions event payload."""
    raw = path or os.environ.get("GITHUB_EVENT_PATH", "")
    if not raw:
        return {}
    return json.loads(Path(raw).read_text(encoding="utf-8"))


def redact_value(value: Any, *, env: dict[str, str] | None = None) -> Any:
    """Recursively redact configured secret values and common token shapes."""
    environment = os.environ if env is None else env
    if isinstance(value, str):
        return redact_secrets(value, env=environment)
    if isinstance(value, list):
        return [redact_value(item, env=environment) for item in value]
    if isinstance(value, dict):
        return {key: redact_value(item, env=environment) for key, item in value.items()}
    return value


def redact_secrets(text: str, *, env: dict[str, str] | None = None) -> str:
    """Replace configured secrets and common credential shapes with a marker."""
    environment = os.environ if env is None else env
    result = text
    secrets = sorted(
        {
            value
            for name in SENSITIVE_ENV_NAMES
            if len(value := environment.get(name, "").strip()) >= 4
        },
        key=len,
        reverse=True,
    )
    for secret in secrets:
        result = result.replace(secret, "[redacted]")
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def escape_markdown(value: str) -> str:
    """Escape untrusted text for safe rendering in a generated comment."""
    escaped = html.escape(str(value), quote=False)
    escaped = escaped.replace("`", "&#96;")
    return re.sub(r"@(?=[A-Za-z0-9_\-])", "@\u200b", escaped)


def inline_code(value: str) -> str:
    """Render a short value as a safe inline code span."""
    cleaned = " ".join(str(value).split())
    cleaned = cleaned.replace("`", "'")
    return f"`{cleaned}`"


def fence(text: str, language: str = "") -> str:
    """Wrap text in a Markdown code fence longer than embedded backtick runs."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    marker = "`" * max(3, longest + 1)
    return f"{marker}{language}\n{text.rstrip()}\n{marker}"


def truncate(text: str, limit: int, note: str = "\n...[truncated]") -> str:
    """Bound a string, appending a visible truncation marker."""
    if limit <= 0 or len(text) <= limit:
        return text
    suffix = note if len(note) <= limit else note[:limit]
    return text[: limit - len(suffix)] + suffix


def strip_html_comments(text: str) -> str:
    """Remove HTML comments so template placeholders do not count as content."""
    return _MARKER_RE.sub("", text)


def find_note(body: str, kind: str) -> str | None:
    """Return the content of a Human/Agent note heading, or None when absent."""
    heading = f"{kind} note".lower()
    matches = list(_HEADING_RE.finditer(body or ""))
    for index, match in enumerate(matches):
        if match.group(1).strip().lower() != heading:
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        section = body[match.end() : end]
        content = strip_html_comments(section)
        return content.strip()
    return None


def count_note_sections(body: str) -> int:
    """Count Human note and Agent note headings in a body."""
    headings = {"human note", "agent note"}
    return sum(
        1
        for match in _HEADING_RE.finditer(body or "")
        if match.group(1).strip().lower() in headings
    )


def pattern_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a repository path glob with **, * and ? into a regex."""
    parts = ["^"]
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            parts.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            parts.append(".*")
            index += 2
        elif pattern[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(pattern[index]))
            index += 1
    parts.append("$")
    return re.compile("".join(parts))


def path_matches(path: str, pattern: str) -> bool:
    """Return whether a repository-relative path matches a glob pattern."""
    return pattern_to_regex(pattern).match(path) is not None


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    """Return whether a path matches any configured pattern."""
    return any(path_matches(path, pattern) for pattern in patterns)


def get_issue_comments(repo: str, number: int) -> list[dict[str, Any]]:
    """Return all conversation comments for an issue or pull request."""
    return gh_api_list(f"repos/{repo}/issues/{number}/comments")


def find_bot_marker_comment(
    comments: Iterable[dict[str, Any]],
    marker: str,
) -> dict[str, Any] | None:
    """Find the bot-authored comment carrying a hidden marker."""
    for comment in comments:
        author = str(comment.get("user", {}).get("login", ""))
        if author != BOT_LOGIN:
            continue
        if marker in str(comment.get("body", "")):
            return comment
    return None


def update_issue_comment(repo: str, comment_id: int, body: str) -> Any:
    """Replace the body of an existing issue comment."""
    return gh_api_json(
        f"repos/{repo}/issues/comments/{comment_id}",
        method="PATCH",
        payload={"body": body},
    )


def create_issue_comment(repo: str, number: int, body: str) -> Any:
    """Create a new conversation comment on an issue or pull request."""
    return gh_api_json(
        f"repos/{repo}/issues/{number}/comments",
        method="POST",
        payload={"body": body},
    )


def add_labels(repo: str, number: int, labels: Iterable[str]) -> None:
    """Add labels to an issue or pull request."""
    values = sorted(set(labels))
    if not values:
        return
    gh_api_json(
        f"repos/{repo}/issues/{number}/labels",
        method="POST",
        payload={"labels": values},
    )


def remove_label(repo: str, number: int, label: str) -> None:
    """Remove a single label from an issue or pull request."""
    gh_api_json(
        f"repos/{repo}/issues/{number}/labels/{quote(label, safe='')}",
        method="DELETE",
    )


def get_pr(repo: str, number: int) -> dict[str, Any]:
    """Fetch pull request metadata through the REST API."""
    return gh_api_json(f"repos/{repo}/pulls/{number}")


def get_issue(repo: str, number: int) -> dict[str, Any]:
    """Fetch issue metadata through the REST API."""
    return gh_api_json(f"repos/{repo}/issues/{number}")


def get_pr_files(repo: str, number: int) -> list[dict[str, Any]]:
    """Fetch the changed files of a pull request."""
    return gh_api_list(f"repos/{repo}/pulls/{number}/files")


def extract_marker_head(body: str, pattern: re.Pattern[str]) -> str | None:
    """Return the last full SHA recorded on a marked metadata line."""
    matches = list(pattern.finditer(body or ""))
    return matches[-1].group(1) if matches else None


def find_upstream_tracking_issue(repo: str) -> dict[str, Any] | None:
    """Return the open upstream sync tracking issue, if one exists."""
    issues = gh_json(
        "issue",
        "list",
        "--repo",
        repo,
        "--state",
        "open",
        "--search",
        f'"{UPSTREAM_ISSUE_TITLE}" in:title',
        "--limit",
        "50",
        "--json",
        "number,title,body,labels,url",
    )
    if not isinstance(issues, list):
        return None
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        if str(
            issue.get("title", "")
        ) == UPSTREAM_ISSUE_TITLE and UPSTREAM_ISSUE_MARKER in str(
            issue.get("body") or ""
        ):
            return issue
    return None


def label_names(item: dict[str, Any]) -> list[str]:
    """Return the label names in a GitHub REST issue or PR object."""
    labels = item.get("labels") or []
    return sorted(
        str(label.get("name", ""))
        for label in labels
        if isinstance(label, dict) and label.get("name")
    )
