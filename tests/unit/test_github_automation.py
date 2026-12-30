import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts" / "github"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _load(name: str):
    path = SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"github_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_stream(path: Path, payload: dict | str) -> Path:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    event = {"type": "text", "part": {"type": "text", "text": text}}
    path.write_text(json.dumps(event) + "\n", encoding="utf-8")
    return path


def _review_json(**overrides):
    payload = {
        "verdict": "no_findings",
        "summary": "Change looks consistent with the fork contracts.",
        "findings": [],
        "labels": [],
        "related_issues": [],
    }
    payload.update(overrides)
    return "<<<ASTRBOT_REVIEW_JSON\n" + json.dumps(payload) + "\n>>>"


def _capture_outputs(monkeypatch, module):
    captured: list[dict] = []
    monkeypatch.setattr(
        module, "write_outputs", lambda outputs: captured.append(dict(outputs))
    )
    return captured


# ---------------------------------------------------------------------------
# Configuration and workflow invariants
# ---------------------------------------------------------------------------


def test_label_rules_reference_defined_labels():
    labels = yaml.safe_load(
        (REPO_ROOT / ".github/labels.yml").read_text(encoding="utf-8")
    )
    names = {item["name"] for item in labels}
    rules = yaml.safe_load(
        (REPO_ROOT / ".github/label-rules.yml").read_text(encoding="utf-8")
    )
    for rule in rules["area"]["rules"]:
        assert rule["label"] in names
    assert rules["area"]["fallback"] in names
    assert rules["sensitive"]["label"] in names
    for label in [
        "maintainer",
        "ai-review",
        "ai-reviewed",
        "needs: triage",
        "needs: info",
        "needs: reproduction",
        "needs: tests",
        "waiting-on-author",
        "risk: security",
        "risk: breaking",
        "area: upstream-sync",
        "upstream: pending",
    ]:
        assert label in names
    for label_list in rules["issue_areas"].values():
        for label in label_list:
            assert label in names
    for size in ("size: XS", "size: S", "size: M", "size: L", "size: XL"):
        assert size in names


def test_review_whitelist_excludes_governance_labels():
    common = _load("common")
    forbidden = {
        "maintainer",
        "no-stale",
        "ai-review",
        "ai-reviewed",
        "upstream: pending",
        "upstream: pending-analysis",
    }
    assert common.ALLOWED_REVIEW_LABELS.isdisjoint(forbidden)
    assert "needs: tests" in common.ALLOWED_REVIEW_LABELS


def test_workflows_pin_actions_and_new_workflows_are_read_only_by_default():
    workflows = REPO_ROOT / ".github/workflows"
    pin_re = re.compile(r"@[0-9a-f]{40}(?:\s+#\s+v\d[\w.]*)?$")
    for path in sorted(workflows.glob("*.yml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job in (data.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                uses = step.get("uses")
                if uses:
                    assert pin_re.search(uses), f"{path.name}: unpinned action {uses}"
    for name in ("ai-review.yml", "pr-policy.yml", "triage.yml", "upstream-watch.yml"):
        data = yaml.safe_load((workflows / name).read_text(encoding="utf-8"))
        assert data.get("permissions") == {}, f"{name} must default to no permissions"
    ai_review = yaml.safe_load(
        (workflows / "ai-review.yml").read_text(encoding="utf-8")
    )
    assert ai_review["jobs"]["review"]["environment"] == "ai-automation"
    assert "environment" not in ai_review["jobs"]["publish"]
    assert ai_review["jobs"]["publish"]["permissions"]["issues"] == "write"
    policy_job = ai_review["jobs"]["policy"]
    assert policy_job["uses"] == "./.github/workflows/pr-policy.yml"
    assert policy_job["with"]["pr"] == "${{ needs.prepare.outputs.pr_number }}"
    pr_policy = yaml.safe_load(
        (workflows / "pr-policy.yml").read_text(encoding="utf-8")
    )
    triggers = pr_policy.get(True) or pr_policy.get("on")
    assert "workflow_call" in triggers
    assert "workflow_run" not in triggers
    assert triggers["workflow_call"]["inputs"]["pr"]["required"] is True
    for name in ("ai-review.yml", "upstream-watch.yml"):
        text = (workflows / name).read_text(encoding="utf-8")
        for var in ("ASTRBOT_REVIEW_BASE_URL", "ASTRBOT_REVIEW_MODEL"):
            expected = f"${{{{ vars.{var} || secrets.{var} }}}}"
            assert expected in text, f"{name} must accept {var} as variable or secret"
        for secret in ("ASTRBOT_REVIEW_API_KEY", "ASTRBOT_REVIEW_TAVILY_API_KEY"):
            assert f"${{{{ secrets.{secret} }}}}" in text, f"{name}: {secret}"


def test_workflow_checkouts_disable_persisted_credentials():
    workflows = REPO_ROOT / ".github/workflows"
    for path in sorted(workflows.glob("*.yml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job in (data.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                uses = step.get("uses") or ""
                if uses.startswith("actions/checkout@"):
                    assert (step.get("with") or {}).get(
                        "persist-credentials"
                    ) is False, (
                        f"{path.name}: checkout step keeps credentials in .git/config"
                    )


def test_zizmor_config_only_ignores_documented_workflows():
    config = yaml.safe_load(
        (REPO_ROOT / ".github/zizmor.yml").read_text(encoding="utf-8")
    )
    rules = config["rules"]
    assert rules["dangerous-triggers"]["ignore"] == ["ai-review.yml", "triage.yml"]
    assert rules["adhoc-packages"]["ignore"] == ["ai-review.yml", "upstream-watch.yml"]
    assert rules["self-repository"]["ignore"] == ["ai-review.yml"]


def test_reviewer_config_renders_all_placeholders():
    render = _load("render_opencode_config")
    config = render.render_config(
        REPO_ROOT / ".github/opencode/review-config.json",
        REPO_ROOT / ".github/opencode",
        "vendor/model-id",
    )
    text = json.dumps(config)
    assert "__ASTRBOT_" not in text
    assert (
        config["providers"]["astrbot-review"]["models"]["review"]["modelID"]
        == "vendor/model-id"
    )
    assert config["websearch"]["provider"] == "tavily"
    assert "untrusted" in config["agents"]["ai-reviewer"]["system"]
    assert "<<<ASTRBOT_REVIEW_JSON" in config["agents"]["ai-reviewer"]["system"]
    assert "\n>>>" in config["agents"]["ai-reviewer"]["system"]
    assert "<<<ASTRBOT_UPSTREAM_JSON" in config["agents"]["upstream-triage"]["system"]
    assert "\n>>>" in config["agents"]["upstream-triage"]["system"]
    assert config["agents"]["upstream-triage"]["mode"] == "primary"


# ---------------------------------------------------------------------------
# OpenCode result parsing
# ---------------------------------------------------------------------------


def test_parse_review_result_and_filter_labels(tmp_path, monkeypatch):
    parse = _load("parse_opencode_result")
    stream = _write_stream(
        tmp_path / "stream.jsonl",
        _review_json(
            verdict="findings",
            findings=[
                {
                    "severity": "high",
                    "path": "astrbot/core/auth/service.py",
                    "line": 42,
                    "title": "Fail-open path",
                    "detail": "The check allows on error.",
                }
            ],
            labels=["needs: tests", "maintainer", "ai-reviewed", "risk: security"],
            related_issues=["#123"],
        ),
    )
    output = tmp_path / "result.json"
    assert (
        parse.main(
            ["--kind", "review", "--stream", str(stream), "--output", str(output)]
        )
        == 0
    )
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["verdict"] == "findings"
    assert result["labels"] == ["needs: tests", "risk: security"]
    assert "maintainer" in result["ignored_labels"]
    assert "ai-reviewed" in result["ignored_labels"]


def test_parse_review_rejects_invalid_and_contradictory_results(tmp_path):
    parse = _load("parse_opencode_result")
    bad_json = "<<<ASTRBOT_REVIEW_JSON\n{not json}\n>>>"
    stream = _write_stream(tmp_path / "bad.jsonl", bad_json)
    assert (
        parse.main(
            [
                "--kind",
                "review",
                "--stream",
                str(stream),
                "--output",
                str(tmp_path / "o.json"),
            ]
        )
        == 2
    )
    contradictory = _write_stream(
        tmp_path / "contradict.jsonl",
        _review_json(
            verdict="no_findings",
            findings=[
                {
                    "severity": "low",
                    "path": "a.py",
                    "line": 1,
                    "title": "x",
                    "detail": "y",
                }
            ],
        ),
    )
    assert (
        parse.main(
            [
                "--kind",
                "review",
                "--stream",
                str(contradictory),
                "--output",
                str(tmp_path / "o2.json"),
            ]
        )
        == 2
    )


def test_parse_review_redacts_secrets_and_bounds_stream(tmp_path, monkeypatch):
    parse = _load("parse_opencode_result")
    monkeypatch.setenv("ASTRBOT_REVIEW_API_KEY", "sk-live-secret-token-123456")
    payload = _review_json(summary="leaked sk-live-secret-token-123456 in output")
    stream = _write_stream(tmp_path / "stream.jsonl", payload)
    output = tmp_path / "result.json"
    assert (
        parse.main(
            ["--kind", "review", "--stream", str(stream), "--output", str(output)]
        )
        == 0
    )
    result = json.loads(output.read_text(encoding="utf-8"))
    assert "sk-live-secret-token-123456" not in json.dumps(result)
    assert "[redacted]" in result["summary"]
    assert (
        parse.main(
            [
                "--kind",
                "review",
                "--stream",
                str(stream),
                "--output",
                str(tmp_path / "o.json"),
                "--max-stream-bytes",
                "10",
            ]
        )
        == 2
    )


def test_parse_upstream_drops_unknown_commits(tmp_path):
    parse = _load("parse_opencode_result")
    allowed = "a" * 40
    unknown = "b" * 40
    status = tmp_path / "status.json"
    status.write_text(
        json.dumps({"undecided": [{"commit": allowed}]}),
        encoding="utf-8",
    )
    payload = {
        "summary": "One commit is undecided.",
        "commits": [
            {
                "commit": allowed,
                "suggested_disposition": "adapt",
                "confidence": "high",
                "conflict_risk": "low",
                "reason_codes": ["fork-architecture"],
                "affected_paths": ["astrbot/core/example.py"],
                "related_issues": ["#7"],
                "rationale": "Fits current architecture.",
                "questions": [],
            },
            {
                "commit": unknown,
                "suggested_disposition": "skip",
                "confidence": "low",
                "conflict_risk": "low",
                "reason_codes": ["fork-architecture"],
                "affected_paths": [],
                "related_issues": [],
                "rationale": "Not from the pending list.",
                "questions": [],
            },
        ],
        "overall_notes": "",
    }
    stream = _write_stream(
        tmp_path / "stream.jsonl",
        "<<<ASTRBOT_UPSTREAM_JSON\n" + json.dumps(payload) + "\n>>>",
    )
    output = tmp_path / "triage.json"
    assert (
        parse.main(
            [
                "--kind",
                "upstream",
                "--stream",
                str(stream),
                "--status",
                str(status),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    result = json.loads(output.read_text(encoding="utf-8"))
    assert [item["commit"] for item in result["commits"]] == [allowed]
    assert result["dropped_commits"] == [unknown]


# ---------------------------------------------------------------------------
# Triage rules
# ---------------------------------------------------------------------------


def test_triage_rules_labels_and_exemptions(monkeypatch):
    triage = _load("triage_apply")
    rules = triage.load_rules(REPO_ROOT / ".github/label-rules.yml")
    files = [
        {"filename": "astrbot/core/auth/service.py", "additions": 30, "deletions": 5},
        {"filename": "uv.lock", "additions": 400, "deletions": 400},
    ]
    pr = {
        "title": "fix(auth): harden login failure path",
        "body": "## Agent note\n\nChanged the auth service and verified tests.",
        "author_association": "CONTRIBUTOR",
        "labels": [],
    }
    commits = [{"commit": {"message": "fix: harden login\n\nAI-Generated: true"}}]
    labels = triage.desired_pr_labels(pr, files, commits, rules)
    assert "bug" in labels
    assert "size: S" in labels
    assert "area: backend" in labels
    assert "area: agents" not in labels
    assert "risk: security" in labels
    assert "ai-authored" in labels
    assert "needs: tests" in labels
    assert triage.is_exempt({"author_association": "OWNER"}, [])
    assert triage.is_exempt({"author_association": "NONE"}, ["maintainer"])
    assert not triage.is_exempt({"author_association": "CONTRIBUTOR"}, [])


def test_triage_pr_adds_and_removes_only_managed_labels(monkeypatch):
    triage = _load("triage_apply")
    rules = triage.load_rules(REPO_ROOT / ".github/label-rules.yml")
    pr = {
        "number": 12,
        "title": "docs: clarify setup",
        "body": "## Human note\n\nClarified setup docs.",
        "author_association": "CONTRIBUTOR",
        "head": {"sha": "c" * 40},
        "labels": [
            {"name": "size: XL"},
            {"name": "area: backend"},
            {"name": "maintainer"},
        ],
    }
    # Maintainer label must skip all automation.
    calls = []
    monkeypatch.setattr(triage, "get_pr", lambda repo, n: pr)
    monkeypatch.setattr(
        triage,
        "add_labels",
        lambda repo, n, labels: calls.append(("add", sorted(labels))),
    )
    monkeypatch.setattr(
        triage, "remove_label", lambda repo, n, label: calls.append(("remove", label))
    )
    outputs = _capture_outputs(monkeypatch, triage)
    assert triage.triage_pr("Xero-Team/AstrBot", 12, rules) == 0
    assert calls == []
    assert outputs[-1]["skipped"] == "true"

    pr["labels"] = [
        {"name": "size: XL"},
        {"name": "area: backend"},
        {"name": "ai-reviewed"},
    ]
    monkeypatch.setattr(
        triage,
        "get_pr_files",
        lambda repo, n: [
            {"filename": "docs/zh/dev/linux.md", "additions": 2, "deletions": 1}
        ],
    )
    monkeypatch.setattr(triage, "gh_api_list", lambda endpoint: [])
    monkeypatch.setattr(
        triage,
        "stale_ai_review_head",
        lambda repo, n, head: True,
    )
    assert triage.triage_pr("Xero-Team/AstrBot", 12, rules) == 0
    assert ("remove", "size: XL") in calls
    assert ("remove", "area: backend") in calls
    assert ("remove", "ai-reviewed") in calls
    added = [labels for kind, labels in calls if kind == "add"][0]
    assert "docs" in added or "documentation" in added
    assert "size: XS" in added
    assert "area: docs" in added
    assert outputs[-1]["skipped"] == "false"


def test_triage_issue_maps_form_fields_and_skips_maintainers(monkeypatch):
    triage = _load("triage_apply")
    rules = triage.load_rules(REPO_ROOT / ".github/label-rules.yml")
    issue = {
        "number": 5,
        "title": "[bug] dashboard login fails",
        "body": (
            "### Affected area\n\nDashboard / OpenAPI\n\n"
            "### Author\n\nAgent\n\n### Agent note\n\nFound by an agent.\n"
        ),
        "author_association": "CONTRIBUTOR",
        "labels": [],
    }
    added = []
    monkeypatch.setattr("common.get_issue", lambda repo, n: issue)
    monkeypatch.setattr(
        triage, "add_labels", lambda repo, n, labels: added.extend(sorted(labels))
    )
    outputs = _capture_outputs(monkeypatch, triage)
    assert triage.triage_issue("Xero-Team/AstrBot", 5, rules) == 0
    assert set(added) == {"area: dashboard", "ai-authored", "bug", "needs: triage"}
    assert outputs[-1]["skipped"] == "false"

    issue["author_association"] = "MEMBER"
    added.clear()
    assert triage.triage_issue("Xero-Team/AstrBot", 5, rules) == 0
    assert added == []
    assert outputs[-1]["skipped"] == "true"


def test_sync_labels_uses_gh_with_force(monkeypatch):
    triage = _load("triage_apply")
    calls = []
    monkeypatch.setattr(triage, "run_gh", lambda *args: calls.append(args) and "")
    count = triage.sync_labels("Xero-Team/AstrBot", REPO_ROOT / ".github/labels.yml")
    assert count > 0
    assert calls
    assert all("--force" in args for args in calls)
    assert any(args[2] == "maintainer" for args in calls)


# ---------------------------------------------------------------------------
# PR policy
# ---------------------------------------------------------------------------


def test_policy_title_and_note_checks():
    policy = _load("check_pr_policy")
    report = policy.Report()
    policy.check_title("fix(auth)!: drop legacy path", "## Summary\n\nx", [], report)
    assert report.count("error") == 1  # missing BREAKING CHANGE footer
    report = policy.Report()
    policy.check_title(
        "fix(auth)!: drop legacy path.",
        "## Summary\n\nBREAKING CHANGE: removed",
        [],
        report,
    )
    assert report.count("error") == 1  # trailing period
    report = policy.Report()
    policy.check_title("ci: add workflow", "body", [], report)
    assert report.count("error") == 1
    report = policy.Report()
    policy.check_title("not conventional", "body", [], report)
    assert report.count("error") == 1

    report = policy.Report()
    policy.check_note("## Human note\n\n## Agent note\n\nSomething real here.", report)
    assert report.count("error") == 1
    report = policy.Report()
    policy.check_note(
        "## Human note\n\nFirst note text.\n\n## Human note\n\nSecond note text.",
        report,
    )
    assert report.count("error") == 1
    report = policy.Report()
    policy.check_note("## Human note\n\n<!-- placeholder only -->", report)
    assert report.count("error") == 1
    report = policy.Report()
    policy.check_note("## Agent note\n\nExplains the change and checks run.", report)
    assert report.count("error") == 0


def test_policy_docs_openapi_and_dependency_coupling():
    policy = _load("check_pr_policy")
    report = policy.Report()
    policy.check_docs_pairing(["docs/zh/use/a.md"], report)
    assert report.count("error") == 1
    report = policy.Report()
    policy.check_docs_pairing(["docs/zh/use/a.md", "docs/en/use/a.md"], report)
    assert report.count("error") == 0

    report = policy.Report()
    policy.check_openapi(["openspec/openapi-v1.yaml"], report)
    assert report.count("error") == 2
    report = policy.Report()
    policy.check_openapi(
        [
            "openspec/openapi-v1.yaml",
            "dashboard/src/api/generated/openapi-v1/types.gen.ts",
            "docs/public/openapi.json",
            "tests/unit/test_openapi_contract.py",
        ],
        report,
    )
    assert report.count("error") == 0
    assert report.count("warning") == 0
    report = policy.Report()
    policy.check_openapi(["docs/public/openapi.json"], report)
    assert report.count("error") == 1

    runtime_patch = (
        "@@ -10,3 +10,4 @@\n"
        " [project]\n"
        '-dependencies = ["a"]\n'
        '+dependencies = ["a", "b"]\n'
    )
    dev_patch = (
        '@@ -90,3 +90,4 @@\n [dependency-groups]\n-dev = ["a"]\n+dev = ["a", "b"]\n'
    )
    rubric_patch = '@@ -150,3 +150,4 @@\n [tool.ruff.lint]\n-select = ["E"]\n+select = ["E", "S"]\n'
    assert policy.pyproject_runtime_deps_changed(runtime_patch)
    assert not policy.pyproject_runtime_deps_changed(dev_patch)
    assert policy.pyproject_dependencies_changed(runtime_patch)
    assert policy.pyproject_dependencies_changed(dev_patch)
    assert not policy.pyproject_dependencies_changed(rubric_patch)

    report = policy.Report()
    files = [
        {"filename": "pyproject.toml", "patch": runtime_patch},
        {"filename": "uv.lock"},
        {"filename": "requirements.txt"},
    ]
    policy.check_dependencies(files, report)
    assert report.count("error") == 0
    report = policy.Report()
    policy.check_dependencies(
        [
            {"filename": "pyproject.toml", "patch": dev_patch},
            {"filename": "uv.lock"},
        ],
        report,
    )
    assert report.count("error") == 0
    report = policy.Report()
    policy.check_dependencies(
        [
            {"filename": "pyproject.toml", "patch": dev_patch},
        ],
        report,
    )
    assert report.count("error") == 1
    report = policy.Report()
    policy.check_dependencies(
        [{"filename": "pyproject.toml", "patch": runtime_patch}],
        report,
    )
    assert report.count("error") == 2
    report = policy.Report()
    policy.check_dependencies(
        [{"filename": "pyproject.toml", "patch": rubric_patch}],
        report,
    )
    assert report.count("error") == 0


def test_policy_ai_review_requires_current_head():
    policy = _load("check_pr_policy")
    head = "a" * 40
    old = "b" * 40
    bot_comment = {
        "user": {"login": "github-actions[bot]"},
        "body": f"<!-- astrbot-ai-review:v1 -->\nReviewed head: {old}\n",
    }
    report = policy.Report()
    policy.check_ai_review("Xero-Team/AstrBot", head, [bot_comment], report)
    assert report.count("error") == 1
    assert "stale" in report.render()

    current_comment = {
        "user": {"login": "github-actions[bot]"},
        "body": f"<!-- astrbot-ai-review:v1 -->\nReviewed head: {head}\n",
    }
    report = policy.Report()
    policy.check_ai_review("Xero-Team/AstrBot", head, [current_comment], report)
    assert report.count("error") == 0

    user_comment = {
        "user": {"login": "contributor"},
        "body": f"<!-- astrbot-ai-review:v1 -->\nReviewed head: {head}\n",
    }
    report = policy.Report()
    policy.check_ai_review("Xero-Team/AstrBot", head, [user_comment], report)
    assert report.count("error") == 1


def test_policy_evaluate_and_resolve_pr_number(monkeypatch):
    policy = _load("check_pr_policy")
    head = "d" * 40
    pr = {
        "title": "fix: keep policy check current",
        "body": "## Human note\n\nAdjusted checks.",
        "head": {"sha": head},
    }
    monkeypatch.setattr(policy, "get_pr", lambda repo, n: pr)
    monkeypatch.setattr(
        policy,
        "get_pr_files",
        lambda repo, n: [
            {"filename": "scripts/github/check_pr_policy.py", "patch": ""}
        ],
    )
    monkeypatch.setattr(policy, "gh_api_list", lambda endpoint: [])
    monkeypatch.setattr(
        policy,
        "get_issue_comments",
        lambda repo, n: [
            {
                "user": {"login": "github-actions[bot]"},
                "body": f"<!-- astrbot-ai-review:v1 -->\nReviewed head: {head}\n",
            }
        ],
    )
    report, meta = policy.evaluate(
        "Xero-Team/AstrBot", 9, REPO_ROOT / ".github/label-rules.yml"
    )
    assert meta["head"] == head
    assert report.count("error") == 0
    assert policy.resolve_pr_number("workflow_call", {}, 9) == 9
    assert (
        policy.resolve_pr_number("workflow_dispatch", {"inputs": {"pr": "9"}}, None)
        == 9
    )
    assert (
        policy.resolve_pr_number(
            "pull_request",
            {"pull_request": {"number": 9}},
            None,
        )
        == 9
    )


# ---------------------------------------------------------------------------
# Publish review
# ---------------------------------------------------------------------------


def _review_result(**overrides):
    result = {
        "kind": "review",
        "verdict": "findings",
        "summary": "A finding on the auth path.",
        "findings": [
            {
                "severity": "high",
                "path": "astrbot/core/auth/service.py",
                "line": 12,
                "title": "Allows fallback",
                "detail": "The error branch returns allow. See @maintainer <script>.",
            }
        ],
        "labels": ["needs: tests", "maintainer"],
        "ignored_labels": ["maintainer"],
        "related_issues": ["#42"],
        "notes": "",
    }
    result.update(overrides)
    return result


def test_publish_review_is_idempotent_and_uses_whitelist(monkeypatch, tmp_path):
    publish = _load("publish_pr_review")
    head = "e" * 40
    meta = {"pr_number": 7, "head_sha": head, "model": "vendor/model"}
    result = _review_result()
    pr = {
        "state": "open",
        "merged": False,
        "head": {"sha": head},
        "labels": [{"name": "bug"}],
    }
    calls = []
    monkeypatch.setattr(publish, "get_pr", lambda repo, n: pr)
    monkeypatch.setattr(
        publish,
        "get_issue_comments",
        lambda repo, n: [
            {
                "id": 55,
                "user": {"login": "github-actions[bot]"},
                "body": "<!-- astrbot-ai-review:v1 -->\nReviewed head: old",
            }
        ],
    )
    monkeypatch.setattr(
        publish,
        "update_issue_comment",
        lambda repo, cid, body: calls.append(("update", cid, body)) or {},
    )
    monkeypatch.setattr(
        publish,
        "create_issue_comment",
        lambda repo, n, body: calls.append(("create", body)) or {"id": 99},
    )
    monkeypatch.setattr(
        publish,
        "add_labels",
        lambda repo, n, labels: calls.append(("labels", sorted(labels))),
    )
    outputs = _capture_outputs(monkeypatch, publish)
    assert (
        publish.publish(
            "Xero-Team/AstrBot", result, meta, "https://github.com/x/X/actions/runs/1"
        )
        == 0
    )
    update = calls[0]
    assert update[0] == "update" and update[1] == 55
    body = update[2]
    assert f"Reviewed head: {head}" in body
    assert "@maintainer" not in body
    assert "<script>" not in body
    assert "advisory" in body.lower()
    label_call = [call for call in calls if call[0] == "labels"][0]
    assert label_call[1] == ["ai-reviewed", "needs: tests"]
    assert outputs[-1]["published"] == "true"
    # No approve, merge, close, or request-changes API call is ever made.
    assert all(call[0] in {"update", "create", "labels"} for call in calls)


def test_publish_review_skips_stale_head_and_closed_pr(monkeypatch):
    publish = _load("publish_pr_review")
    head = "e" * 40
    meta = {"pr_number": 7, "head_sha": head}
    result = _review_result()
    called = []
    monkeypatch.setattr(publish, "update_issue_comment", lambda *a: called.append(a))
    monkeypatch.setattr(publish, "create_issue_comment", lambda *a: called.append(a))
    monkeypatch.setattr(publish, "add_labels", lambda *a: called.append(a))
    outputs = _capture_outputs(monkeypatch, publish)
    monkeypatch.setattr(
        publish,
        "get_pr",
        lambda repo, n: {"state": "open", "merged": False, "head": {"sha": "f" * 40}},
    )
    assert publish.publish("Xero-Team/AstrBot", result, meta, None) == 0
    assert outputs[-1]["reason"] == "stale-head"
    assert called == []
    monkeypatch.setattr(
        publish,
        "get_pr",
        lambda repo, n: {"state": "closed", "merged": True, "head": {"sha": head}},
    )
    assert publish.publish("Xero-Team/AstrBot", result, meta, None) == 0
    assert outputs[-1]["reason"] == "not-open"
    assert called == []


def test_publish_review_redacts_secrets(monkeypatch):
    publish = _load("publish_pr_review")
    monkeypatch.setenv("ASTRBOT_REVIEW_API_KEY", "sk-publish-secret-abcdef")
    result = _review_result(summary="secret sk-publish-secret-abcdef leaked")
    body = publish.render_comment(result, {"head_sha": "a" * 40}, None)
    assert "sk-publish-secret-abcdef" not in body
    assert "[redacted]" in body


# ---------------------------------------------------------------------------
# AI review gating
# ---------------------------------------------------------------------------


def test_prepare_gate_rules(monkeypatch, tmp_path):
    prepare = _load("prepare_ai_review")
    label_event = {
        "action": "labeled",
        "label": {"name": "ai-review"},
        "pull_request": {"number": 3},
    }
    assert prepare.decide_from_pull_request(label_event) == (3, None, True)
    other_label = {
        "action": "labeled",
        "label": {"name": "bug"},
        "pull_request": {"number": 3},
    }
    assert prepare.decide_from_pull_request(other_label)[1] == "label-not-ai-review"
    opened = {"action": "opened", "pull_request": {"number": 4}}
    assert prepare.decide_from_pull_request(opened) == (4, None, False)

    comment_event = {
        "issue": {"number": 8, "pull_request": {"url": "x"}},
        "comment": {
            "body": "/ai-review",
            "author_association": "MEMBER",
            "user": {"login": "maintainer"},
        },
    }
    assert prepare.decide_from_issue_comment(comment_event) == (8, None, True)
    comment_event["comment"]["author_association"] = "CONTRIBUTOR"
    assert (
        prepare.decide_from_issue_comment(comment_event)[1]
        == "command-not-from-maintainer"
    )
    comment_event["comment"]["author_association"] = "MEMBER"
    comment_event["comment"]["body"] = "please review /ai-review inline"
    assert prepare.decide_from_issue_comment(comment_event)[1] == "no-ai-review-command"
    no_pr = {"issue": {"number": 8}, "comment": comment_event["comment"]}
    assert prepare.decide_from_issue_comment(no_pr)[1] == "comment-not-on-pr"

    pr = {
        "state": "open",
        "merged": False,
        "draft": False,
        "head": {"repo": {"full_name": "someone/AstrBot"}},
        "labels": [],
    }
    assert (
        prepare.check_auto_gate(pr, "Xero-Team/AstrBot", manual=False)
        == "external-fork-gated"
    )
    assert prepare.check_auto_gate(pr, "Xero-Team/AstrBot", manual=True) is None
    pr["head"]["repo"]["full_name"] = "Xero-Team/AstrBot"
    pr["draft"] = True
    assert prepare.check_auto_gate(pr, "Xero-Team/AstrBot", manual=False) == "draft-pr"

    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(opened), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_target")
    outputs = _capture_outputs(monkeypatch, prepare)
    pr["draft"] = False
    monkeypatch.setattr(
        prepare,
        "get_pr",
        lambda repo, n: {
            "state": "open",
            "merged": False,
            "draft": False,
            "head": {
                "sha": "a" * 40,
                "repo": {"full_name": "Xero-Team/AstrBot"},
            },
            "base": {"sha": "b" * 40},
            "labels": [],
        },
    )
    monkeypatch.setattr(prepare, "get_issue_comments", lambda repo, n: [])
    assert (
        prepare.main(["--repo", "Xero-Team/AstrBot", "--event-file", str(event_file)])
        == 0
    )
    assert outputs[-1]["should_run"] == "true"
    assert outputs[-1]["pr_number"] == 4


def test_prepare_gate_skips_already_reviewed_unless_forced(monkeypatch, tmp_path):
    prepare = _load("prepare_ai_review")
    head = "a" * 40
    event = {"action": "synchronize", "pull_request": {"number": 4}}
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(event), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_target")
    monkeypatch.setattr(
        prepare,
        "get_pr",
        lambda repo, n: {
            "state": "open",
            "merged": False,
            "draft": False,
            "head": {"sha": head, "repo": {"full_name": "Xero-Team/AstrBot"}},
            "base": {"sha": "b" * 40},
            "labels": [],
        },
    )
    monkeypatch.setattr(
        prepare,
        "get_issue_comments",
        lambda repo, n: [
            {
                "user": {"login": "github-actions[bot]"},
                "body": f"<!-- astrbot-ai-review:v1 -->\nReviewed head: {head}",
            }
        ],
    )
    outputs = _capture_outputs(monkeypatch, prepare)
    assert (
        prepare.main(["--repo", "Xero-Team/AstrBot", "--event-file", str(event_file)])
        == 0
    )
    assert outputs[-1] == {
        "should_run": "false",
        "reason": "already-reviewed",
        "pr_number": 4,
    }
    assert (
        prepare.main(
            ["--repo", "Xero-Team/AstrBot", "--event-file", str(event_file), "--force"]
        )
        == 0
    )
    assert outputs[-1]["should_run"] == "true"


# ---------------------------------------------------------------------------
# Upstream status, issue publishing
# ---------------------------------------------------------------------------


def _inspect(commits, head="2" * 40, marker="1" * 40):
    return {
        "marker": marker,
        "upstream_ref": "upstream/master",
        "upstream_head": head,
        "pending_count": len(commits),
        "commits": commits,
    }


def _undecided(sha="a" * 40):
    return {
        "commit": sha,
        "date": "2026-12-01",
        "subject": "feat: new thing",
        "paths": ["a.py"],
        "decision": None,
    }


def _decided(sha="b" * 40):
    return {
        "commit": sha,
        "date": "2026-12-01",
        "subject": "fix: decided thing",
        "paths": ["b.py"],
        "decision": {"disposition": "adapt", "status": "active", "summary": "kept"},
    }


def test_upstream_status_classification():
    status = _load("upstream_status")
    no_pending = status.build_report(
        _inspect([]),
        prior_head=None,
        force_analysis=False,
        existing_issue=False,
        issue_number=None,
    )
    assert no_pending["status"] == "no_pending"
    assert no_pending["run_analysis"] is False

    undecided = status.build_report(
        _inspect([_decided(), _undecided()]),
        prior_head=None,
        force_analysis=False,
        existing_issue=False,
        issue_number=None,
    )
    assert undecided["status"] == "pending_undecided"
    assert undecided["pending_count"] == 2
    assert undecided["undecided_count"] == 1
    assert undecided["decided_pending_count"] == 1
    assert undecided["run_analysis"] is True

    decided_only = status.build_report(
        _inspect([_decided()]),
        prior_head=None,
        force_analysis=False,
        existing_issue=True,
        issue_number=3,
    )
    assert decided_only["status"] == "pending_decided_only"
    assert decided_only["run_analysis"] is False

    already = status.build_report(
        _inspect([_undecided()]),
        prior_head="2" * 40,
        force_analysis=False,
        existing_issue=True,
        issue_number=3,
    )
    assert already["already_analyzed"] is True
    assert already["run_analysis"] is False
    forced = status.build_report(
        _inspect([_undecided()]),
        prior_head="2" * 40,
        force_analysis=True,
        existing_issue=True,
        issue_number=3,
    )
    assert forced["run_analysis"] is True


def test_upstream_status_against_temporary_repositories(tmp_path):
    upstream = tmp_path / "upstream.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "master", str(upstream)],
        check=True,
        capture_output=True,
    )
    work = tmp_path / "upstream-work"
    subprocess.run(
        ["git", "clone", str(upstream), str(work)], check=True, capture_output=True
    )
    for key, value in (("user.email", "t@example.com"), ("user.name", "Test")):
        subprocess.run(["git", "-C", str(work), "config", key, value], check=True)
    (work / "file.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(work), "commit", "-m", "one"], check=True, capture_output=True
    )
    first = subprocess.run(
        ["git", "-C", str(work), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (work / "file.txt").write_text("two\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(work), "commit", "-am", "two"],
        check=True,
        capture_output=True,
    )
    second = subprocess.run(
        ["git", "-C", str(work), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(work), "push", "origin", "master"],
        check=True,
        capture_output=True,
    )

    fork = tmp_path / "fork"
    subprocess.run(
        ["git", "clone", str(upstream), str(fork)], check=True, capture_output=True
    )
    for key, value in (("user.email", "t@example.com"), ("user.name", "Test")):
        subprocess.run(["git", "-C", str(fork), "config", key, value], check=True)
    subprocess.run(
        ["git", "-C", str(fork), "remote", "add", "upstream", str(upstream)],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(fork), "fetch", "upstream", "master"],
        check=True,
        capture_output=True,
    )
    sync = fork / "upstream-sync.yaml"
    sync.write_text(
        f"schema_version: 1\n\nupstream:\n  repo: x\n  branch: master\n\nlast_synced:\n  commit: {first}\n",
        encoding="utf-8",
    )
    decisions = fork / "upstream-decisions.jsonl"
    decisions.write_text("", encoding="utf-8")
    out = tmp_path / "status.json"
    script = REPO_ROOT / ".agents/skills/sync-upstream/scripts/inspect_upstream.py"
    status_script = SCRIPTS / "upstream_status.py"
    completed = subprocess.run(
        [
            sys.executable,
            str(status_script),
            "--repo-path",
            str(fork),
            "--inspect-script",
            str(script),
            "--output",
            str(out),
        ],
        capture_output=True,
        text=True,
        cwd=str(fork),
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["status"] == "pending_undecided"
    assert [item["commit"] for item in report["undecided"]] == [second]

    # A marker that is not an ancestor of upstream/master must fail loudly.
    other = fork / "other.txt"
    other.write_text("other\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(fork), "add", "other.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(fork), "commit", "-m", "fork only"],
        check=True,
        capture_output=True,
    )
    fork_only = subprocess.run(
        ["git", "-C", str(fork), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    sync.write_text(
        f"schema_version: 1\n\nupstream:\n  repo: x\n  branch: master\n\nlast_synced:\n  commit: {fork_only}\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(status_script),
            "--repo-path",
            str(fork),
            "--inspect-script",
            str(script),
            "--output",
            str(out),
        ],
        capture_output=True,
        text=True,
        cwd=str(fork),
    )
    assert completed.returncode == 1
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["status"] == "marker_not_ancestor"


def test_publish_upstream_issue_is_idempotent(monkeypatch):
    publish = _load("publish_upstream_issue")
    status = {
        "status": "pending_undecided",
        "marker": "1" * 40,
        "upstream_head": "2" * 40,
        "upstream_ref": "upstream/master",
        "pending_count": 1,
        "undecided_count": 1,
        "decided_pending_count": 0,
        "undecided": [
            {
                "commit": "a" * 40,
                "date": "2026-12-01",
                "subject": "feat: x",
                "paths": ["x.py"],
            }
        ],
        "decided_pending": [],
    }
    triage = {
        "kind": "upstream",
        "summary": "One commit should be adapted.",
        "commits": [
            {
                "commit": "a" * 40,
                "suggested_disposition": "adapt",
                "confidence": "medium",
                "conflict_risk": "low",
                "reason_codes": ["fork-architecture"],
                "affected_paths": ["x.py"],
                "related_issues": [],
                "rationale": "Fits the current architecture.",
                "questions": ["Is the dependency bump desired?"],
            }
        ],
        "dropped_commits": [],
        "overall_notes": "",
    }
    calls = []
    monkeypatch.setattr(publish, "find_upstream_tracking_issue", lambda repo: None)
    monkeypatch.setattr(
        publish,
        "gh_api_json",
        lambda endpoint, method="GET", payload=None: (
            calls.append((method, endpoint, payload)) or {"number": 44}
        ),
    )
    monkeypatch.setattr(
        publish,
        "add_labels",
        lambda repo, n, labels: calls.append(("add-labels", n, sorted(labels))),
    )
    monkeypatch.setattr(
        publish,
        "remove_label",
        lambda repo, n, label: calls.append(("remove-label", n, label)),
    )
    monkeypatch.setattr(publish, "get_issue_comments", lambda repo, n: [])
    monkeypatch.setattr(
        publish,
        "create_issue_comment",
        lambda repo, n, body: calls.append(("comment", n, body)) or {"id": 90},
    )
    number, created, updated = publish.publish_issue("Xero-Team/AstrBot", status)
    assert number == 44 and created and not updated
    assert calls[0][0] == "POST" and calls[0][1] == "repos/Xero-Team/AstrBot/issues"
    comment_id, comment_updated = publish.publish_comment(
        "Xero-Team/AstrBot",
        44,
        status,
        triage,
        force_comment=False,
    )
    assert comment_id == 90 and comment_updated
    comment_body = [call[2] for call in calls if call[0] == "comment"][0]
    assert "Analyzed upstream head: " + "2" * 40 in comment_body
    assert "<!-- astrbot-upstream-triage:v1 -->" in comment_body
    assert "Advisory only" in comment_body

    # Existing issue with same head: body update happens, comment skipped.
    existing_issue = {
        "number": 44,
        "title": "Upstream sync tracking",
        "body": "old",
        "labels": [{"name": "area: upstream-sync"}, {"name": "upstream: pending"}],
    }
    monkeypatch.setattr(
        publish, "find_upstream_tracking_issue", lambda repo: existing_issue
    )
    calls.clear()
    monkeypatch.setattr(
        publish,
        "get_issue_comments",
        lambda repo, n: [
            {
                "id": 90,
                "user": {"login": "github-actions[bot]"},
                "body": "<!-- astrbot-upstream-triage:v1 -->\nAnalyzed upstream head: "
                + "2" * 40,
            }
        ],
    )
    number, created, updated = publish.publish_issue("Xero-Team/AstrBot", status)
    assert number == 44 and not created and updated
    assert calls[0][0] == "PATCH" and calls[0][1] == "repos/Xero-Team/AstrBot/issues/44"
    comment_id, comment_updated = publish.publish_comment(
        "Xero-Team/AstrBot",
        44,
        status,
        triage,
        force_comment=False,
    )
    assert comment_id == 90 and not comment_updated
    assert not any(call[0] == "comment" for call in calls)

    # No pending and no existing issue is a clean no-op.
    monkeypatch.setattr(publish, "find_upstream_tracking_issue", lambda repo: None)
    calls.clear()
    no_pending = dict(status, pending_count=0, undecided_count=0, undecided=[])
    assert publish.publish_issue("Xero-Team/AstrBot", no_pending) == (
        None,
        False,
        False,
    )
    assert calls == []


def test_publish_upstream_issue_removes_pending_label_when_in_sync(monkeypatch):
    publish = _load("publish_upstream_issue")
    existing_issue = {
        "number": 44,
        "title": "Upstream sync tracking",
        "body": publish.render_issue_body(
            {
                "status": "no_pending",
                "marker": "1" * 40,
                "upstream_head": "2" * 40,
                "upstream_ref": "upstream/master",
                "pending_count": 0,
                "undecided_count": 0,
                "decided_pending_count": 0,
                "undecided": [],
                "decided_pending": [],
            }
        ),
        "labels": [{"name": "area: upstream-sync"}, {"name": "upstream: pending"}],
    }
    removed = []
    monkeypatch.setattr(
        publish, "find_upstream_tracking_issue", lambda repo: existing_issue
    )
    monkeypatch.setattr(
        publish, "remove_label", lambda repo, n, label: removed.append(label)
    )
    status = {
        "status": "no_pending",
        "marker": "1" * 40,
        "upstream_head": "2" * 40,
        "upstream_ref": "upstream/master",
        "pending_count": 0,
        "undecided_count": 0,
        "decided_pending_count": 0,
        "undecided": [],
        "decided_pending": [],
    }
    number, created, updated = publish.publish_issue("Xero-Team/AstrBot", status)
    assert number == 44 and not created and updated
    assert removed == ["upstream: pending"]
