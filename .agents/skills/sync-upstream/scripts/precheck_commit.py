#!/usr/bin/env python3
"""Run deterministic pre-checks for one upstream sync commit."""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_RULES = SKILL_DIR / "REVIEW_RULES.md"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PR_SUFFIX_RE = re.compile(r"\(#(\d+)\)\.?\s*$")
CHERRY_RE = re.compile(r"(?im)\(cherry picked from commit ([0-9a-f]{40})\)")
TRAILER_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9-]*):\s*(.*?)\s*$")
INLINE_CODE_RE = re.compile(r"`([^`]+)`")
PYPROJECT_VERSION_RE = re.compile(r"^[+-]\s*version\s*=")

OPENAPI_SOURCE = "openspec/openapi-v1.yaml"
OPENAPI_COMPANIONS = (
    "dashboard/src/api/generated/openapi-v1/",
    "docs/public/openapi.json",
)
DEPENDENCY_FILES = ("pyproject.toml", "requirements.txt", "uv.lock")
NAPCAT_GENERATED = "astrbot/core/platform/sources/napcat/generated/"
PROVENANCE_TRAILERS = {"upstream-commit", "upstream commit"}


class PrecheckError(RuntimeError):
    """Raised when Git or the rules table cannot be read."""


def git(repo: Path, *arguments: str) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *arguments],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise PrecheckError(exc.stderr.strip() or "git command failed") from exc


def parse_rules(path: Path) -> list[dict[str, Any]]:
    """Parse the Markdown rules table so precheck and reviewers share one list."""
    rules: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 2:
            continue
        patterns = INLINE_CODE_RE.findall(cells[0])
        if not patterns:
            continue
        rules.append({"patterns": patterns, "checks": cells[1]})
    if not rules:
        raise PrecheckError(f"no rule rows found in {path}")
    return rules


def path_matches(path: str, pattern: str) -> bool:
    if fnmatch.fnmatchcase(path, pattern):
        return True
    while "/**/" in pattern:
        pattern = pattern.replace("/**/", "/")
        if fnmatch.fnmatchcase(path, pattern):
            return True
    return False


def match_rules(rules: list[dict[str, Any]], files: list[str]) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for rule in rules:
        hits = sorted(
            {
                path
                for path in files
                if any(path_matches(path, pattern) for pattern in rule["patterns"])
            }
        )
        if hits:
            matched.append(
                {
                    "patterns": rule["patterns"],
                    "files": hits,
                    "checks": rule["checks"],
                }
            )
    return matched


def parse_trailers(body: str) -> dict[str, str]:
    lines = body.splitlines()
    try:
        start = lines.index("") + 1
    except ValueError:
        return {}
    trailers: dict[str, str] = {}
    for line in lines[start:]:
        match = TRAILER_RE.match(line)
        if match:
            trailers.setdefault(match.group(1), match.group(2))
    return trailers


def provenance_shas(body: str, trailers: dict[str, str]) -> set[str]:
    shas = set(CHERRY_RE.findall(body))
    for key, value in trailers.items():
        if key.casefold() in PROVENANCE_TRAILERS and SHA_RE.fullmatch(value):
            shas.add(value)
    return shas


def commit_info(repo: Path, sha: str) -> dict[str, Any]:
    raw = git(
        repo, "show", "-s", "--format=%H%x1f%an <%ae>%x1f%cn <%ce>%x1f%s%x1f%B", sha
    )
    sha_full, author, committer, subject, body = raw.split("\x1f", 4)
    body = body.rstrip("\n")
    trailers = parse_trailers(body)
    pr_match = PR_SUFFIX_RE.search(subject)
    files = [
        line
        for line in git(
            repo, "diff-tree", "--no-commit-id", "--name-only", "-r", sha
        ).splitlines()
        if line
    ]
    return {
        "sha": sha_full,
        "subject": subject,
        "author": author,
        "committer": committer,
        "body": body,
        "trailers": trailers,
        "source_pr": pr_match.group(1) if pr_match else None,
        "files": files,
        "provenance": sorted(provenance_shas(body, trailers)),
    }


def file_diff(repo: Path, sha: str, path: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "show", "--format=", sha, "--", path],
        capture_output=True,
        text=True,
    )
    return result.stdout if result.returncode == 0 else ""


def gate(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def evaluate_gates(
    repo: Path, files: list[str], commits: list[str]
) -> list[dict[str, str]]:
    gates: list[dict[str, str]] = []
    if OPENAPI_SOURCE in files:
        missing = [
            path
            for path in OPENAPI_COMPANIONS
            if not any(entry.startswith(path) for entry in files)
        ]
        gates.append(
            gate(
                "openapi-companions",
                "missing" if missing else "ok",
                "missing: " + ", ".join(missing)
                if missing
                else "generated client and public JSON changed together",
            )
        )
    deps_touched = [path for path in DEPENDENCY_FILES if path in files]
    if deps_touched:
        missing = [path for path in DEPENDENCY_FILES if path not in files]
        gates.append(
            gate(
                "dependency-lockstep",
                "missing" if missing else "ok",
                "missing: " + ", ".join(missing)
                if missing
                else "pyproject, requirements, and uv.lock changed together",
            )
        )
    if any(path.startswith(NAPCAT_GENERATED) for path in files):
        gates.append(
            gate(
                "napcat-generated",
                "advisory",
                "regenerate with `make napcat-check`; review the generator input "
                "and the generated diff together",
            )
        )
    english = [path for path in files if path.startswith("docs/en/")]
    chinese = [path for path in files if path.startswith("docs/zh/")]
    if english or chinese:
        if bool(english) != bool(chinese):
            missing_side = "docs/zh/" if english else "docs/en/"
            gates.append(
                gate(
                    "docs-bilingual",
                    "missing",
                    f"{missing_side} not changed; keep both languages aligned",
                )
            )
        else:
            gates.append(gate("docs-bilingual", "ok", "both language trees changed"))
    version_bump = any(
        PYPROJECT_VERSION_RE.match(line)
        for commit in commits
        for line in file_diff(repo, commit, "pyproject.toml").splitlines()
    )
    if version_bump and "astrbot/__init__.py" not in files:
        gates.append(
            gate(
                "version-sync",
                "missing",
                "pyproject.toml version changed without astrbot/__init__.py",
            )
        )
    elif version_bump:
        gates.append(
            gate(
                "version-sync",
                "ok",
                "pyproject.toml and astrbot/__init__.py changed together",
            )
        )
    python_changed = any(
        path.startswith("astrbot/") and path.endswith(".py") for path in files
    )
    if python_changed and not any(path.startswith("tests/") for path in files):
        gates.append(
            gate(
                "tests",
                "advisory",
                "no test file changed; confirm existing tests exercise the behavior",
            )
        )
    if python_changed and not (english or chinese):
        gates.append(
            gate(
                "docs",
                "advisory",
                "no bilingual docs changed; confirm the change has no "
                "user-visible behavior",
            )
        )
    return gates


def evaluate_provenance(
    upstream: dict[str, Any],
    integrations: list[dict[str, Any]],
    disposition: str | None,
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []

    def issue(code: str, status: str, detail: str) -> None:
        issues.append({"code": code, "status": status, "detail": detail})

    if disposition in {"skip", "revisit"}:
        if integrations:
            issue(
                "unexpected-integration",
                "error",
                f"{disposition} must name no integration commit",
            )
        return issues
    if disposition in {"cherry-pick", "adapt", "replay"} and not integrations:
        issue(
            "missing-integration",
            "error",
            f"{disposition} names no integration commit",
        )
    for commit in integrations:
        if upstream["sha"] not in commit["provenance"]:
            issue(
                "missing-provenance",
                "error",
                f"{commit['sha'][:12]} does not name Upstream-Commit "
                f"{upstream['sha']} or a cherry-pick line",
            )
        if commit["author"] != upstream["author"]:
            issue(
                "author-mismatch",
                "error",
                f"{commit['sha'][:12]} author {commit['author']!r} differs from "
                f"upstream author {upstream['author']!r}",
            )
        if commit["subject"] != upstream["subject"]:
            issue(
                "subject-changed",
                "advisory",
                f"{commit['sha'][:12]} subject {commit['subject']!r} differs from "
                f"upstream subject {upstream['subject']!r}; explain the change",
            )
        if disposition == "adapt":
            if commit["trailers"].get("Sync-Disposition", "").strip() != "adapt":
                issue(
                    "missing-sync-disposition",
                    "error",
                    f"{commit['sha'][:12]} lacks `Sync-Disposition: adapt`",
                )
            if not commit["trailers"].get("Fork-Adaptation", "").strip():
                issue(
                    "missing-fork-adaptation",
                    "error",
                    f"{commit['sha'][:12]} lacks a `Fork-Adaptation` trailer",
                )
    return issues


def find_duplicate_commits(
    repo: Path, upstream_sha: str, integration_shas: set[str]
) -> list[str]:
    raw = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "log",
            "--all",
            "--format=%H%x1f%B",
            f"--grep={upstream_sha}",
        ],
        capture_output=True,
        text=True,
    ).stdout
    duplicates: list[str] = []
    for chunk in raw.split("\x1e"):
        if "\x1f" not in chunk:
            continue
        sha, body = chunk.split("\x1f", 1)
        sha = sha.strip()
        if not SHA_RE.fullmatch(sha) or sha in integration_shas:
            continue
        body = body.rstrip("\n")
        if upstream_sha in provenance_shas(body, parse_trailers(body)):
            duplicates.append(sha)
    return sorted(set(duplicates))


def run_precheck(
    repo: Path,
    commit: str,
    integration_commits: list[str],
    disposition: str | None = None,
    rules_path: Path = DEFAULT_RULES,
) -> dict[str, Any]:
    if not SHA_RE.fullmatch(commit):
        raise PrecheckError(f"expected a full 40-character upstream SHA: {commit!r}")
    upstream = commit_info(repo, commit)
    integrations = [commit_info(repo, sha) for sha in integration_commits]
    integration_files = sorted(
        {path for item in integrations for path in item["files"]}
    )
    fork_only = sorted(set(integration_files) - set(upstream["files"]))
    missing_upstream = sorted(set(upstream["files"]) - set(integration_files))
    changed = integration_files or upstream["files"]
    rules = parse_rules(rules_path)
    return {
        "upstream": {
            key: upstream[key]
            for key in ("sha", "subject", "author", "source_pr", "files")
        },
        "integration_commits": [
            {
                "sha": item["sha"],
                "subject": item["subject"],
                "author": item["author"],
                "committer": item["committer"],
                "files": item["files"],
                "trailers": item["trailers"],
                "provenance": item["provenance"],
            }
            for item in integrations
        ],
        "gates_basis": "integration" if integrations else "upstream",
        "fork_only_files": fork_only,
        "missing_upstream_files": missing_upstream,
        "matched_rules": match_rules(rules, changed),
        "gates": evaluate_gates(repo, changed, integration_commits),
        "provenance_issues": evaluate_provenance(upstream, integrations, disposition),
        "duplicate_commits": find_duplicate_commits(
            repo, commit, set(integration_commits)
        ),
    }


def render_text(result: dict[str, Any]) -> str:
    upstream = result["upstream"]
    lines = [
        f"upstream {upstream['sha'][:12]} {upstream['subject']}",
        f"author: {upstream['author']}",
        f"source PR: {upstream['source_pr'] or '-'}",
        f"upstream files: {len(upstream['files'])}",
    ]
    for item in result["integration_commits"]:
        lines.append(f"integration {item['sha'][:12]} {item['subject']}")
    if result["fork_only_files"]:
        lines.append("fork-only files: " + ", ".join(result["fork_only_files"]))
    if result["missing_upstream_files"]:
        lines.append(
            "upstream files not in integration: "
            + ", ".join(result["missing_upstream_files"])
        )
    for rule in result["matched_rules"]:
        lines.append(
            f"rule {', '.join(rule['patterns'])}: {len(rule['files'])} file(s)"
        )
    for item in result["gates"]:
        lines.append(f"gate [{item['status']}] {item['name']}: {item['detail']}")
    for item in result["provenance_issues"]:
        lines.append(f"provenance [{item['status']}] {item['code']}: {item['detail']}")
    for sha in result["duplicate_commits"]:
        lines.append(f"duplicate integration candidate: {sha}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--commit", required=True, help="full upstream commit SHA")
    parser.add_argument(
        "--integration-commit",
        action="append",
        default=[],
        help="full fork commit SHA attributable to this upstream commit",
    )
    parser.add_argument(
        "--disposition", choices=["cherry-pick", "adapt", "skip", "replay", "revisit"]
    )
    parser.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = run_precheck(
            args.repo.resolve(),
            args.commit.strip().lower(),
            [sha.strip().lower() for sha in args.integration_commit],
            args.disposition,
            args.rules,
        )
    except (PrecheckError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_text(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
