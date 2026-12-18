import importlib.util
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_SCRIPTS = REPO_ROOT / ".agents" / "skills" / "sync-upstream" / "scripts"


def _load(name: str):
    if str(SKILL_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SKILL_SCRIPTS))
    path = SKILL_SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise AssertionError(f"Failed to load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str, author: str = "Upstream Author") -> str:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            f"user.name={author}",
            "-c",
            "user.email=upstream@example.com",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _commit(repo: Path, message: str, files: dict[str, str], author: str) -> str:
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, author=author)
    return _git(repo, "rev-parse", "HEAD")


def _upstream_and_fork(tmp_path: Path) -> tuple[Path, str, str]:
    repo = _repo(tmp_path)
    _commit(
        repo,
        "chore: base",
        {"README.md": "base\n"},
        author="Maintainer",
    )
    upstream = _commit(
        repo,
        "fix(core): upstream change (#42)",
        {
            "astrbot/core/example.py": "value = load()\nreturn value\n",
            "openspec/openapi-v1.yaml": "paths: {}\n",
        },
        author="Upstream Author",
    )
    fork = _commit(
        repo,
        (
            "fix(core): upstream change (#42)\n\n"
            f"Upstream-Commit: {upstream}\n"
            "Sync-Disposition: adapt\n"
            "Fork-Adaptation: adapted to the fork boundary\n"
        ),
        {
            "astrbot/core/example.py": "value = load()\nreturn value or None\n",
            "openspec/openapi-v1.yaml": "paths:\n  /example: {}\n",
            "docs/en/use/example.md": "docs\n",
        },
        author="Upstream Author",
    )
    return repo, upstream, fork


def test_precheck_reports_fork_only_files_rules_and_gates(tmp_path: Path):
    module = _load("precheck_commit")
    repo, upstream, fork = _upstream_and_fork(tmp_path)
    result = module.run_precheck(repo, upstream, [fork], "adapt")
    assert result["upstream"]["sha"] == upstream
    assert result["upstream"]["source_pr"] == "42"
    assert result["fork_only_files"] == ["docs/en/use/example.md"]
    assert result["missing_upstream_files"] == []
    patterns = [
        pattern for rule in result["matched_rules"] for pattern in rule["patterns"]
    ]
    assert "openspec/openapi-v1.yaml" in patterns
    assert "astrbot/**/*.py" in patterns
    gates = {item["name"]: item for item in result["gates"]}
    assert gates["openapi-companions"]["status"] == "missing"
    assert gates["docs-bilingual"]["status"] == "missing"
    assert "dependency-lockstep" not in gates
    assert result["provenance_issues"] == []
    assert result["duplicate_commits"] == []


def test_precheck_flags_provenance_and_duplicate_integration(tmp_path: Path):
    module = _load("precheck_commit")
    repo, upstream, fork = _upstream_and_fork(tmp_path)
    duplicate = _commit(
        repo,
        f"fix(core): duplicate integration\n\nUpstream-Commit: {upstream}\n",
        {"astrbot/core/example.py": "value = load()\nreturn value or None\n# dup\n"},
        author="Upstream Author",
    )
    result = module.run_precheck(repo, upstream, [fork], "adapt")
    assert result["duplicate_commits"] == [duplicate]

    broken = _commit(
        repo,
        "fix(core): untraceable change\n",
        {"astrbot/core/example.py": "value = load()\nreturn value\n"},
        author="Someone Else",
    )
    broken_result = module.run_precheck(repo, upstream, [broken], "adapt")
    codes = {item["code"] for item in broken_result["provenance_issues"]}
    assert "missing-provenance" in codes
    assert "author-mismatch" in codes
    assert "missing-sync-disposition" in codes
    assert "missing-fork-adaptation" in codes


def test_precheck_skip_must_not_name_integration_commits(tmp_path: Path):
    module = _load("precheck_commit")
    repo, upstream, fork = _upstream_and_fork(tmp_path)
    unexpected = module.run_precheck(repo, upstream, [fork], "skip")
    codes = {item["code"] for item in unexpected["provenance_issues"]}
    assert codes == {"unexpected-integration"}

    clean = module.run_precheck(repo, upstream, [], "skip")
    assert clean["provenance_issues"] == []
    assert clean["gates_basis"] == "upstream"


def test_precheck_parses_review_rules_table():
    module = _load("precheck_commit")
    rules = module.parse_rules(module.DEFAULT_RULES)
    patterns = {pattern for rule in rules for pattern in rule["patterns"]}
    assert "astrbot/**/*.py" in patterns
    assert "openspec/openapi-v1.yaml" in patterns
    assert "astrbot/core/db/migrations/**" in patterns
    assert module.path_matches(
        "astrbot/core/db/migrations/main.py", "astrbot/core/db/migrations/**"
    )
    assert not module.path_matches(
        "astrbot/core/db/sqlite.py", "astrbot/core/db/migrations/**"
    )
    matched = module.match_rules(
        [{"patterns": ["astrbot/**/*.py"], "checks": "check"}],
        ["astrbot/core/example.py", "docs/en/x.md"],
    )
    assert matched[0]["files"] == ["astrbot/core/example.py"]
