"""Contracts for static-analysis and duplication quality gates."""

import json
import tomllib
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_python_duplication_gate_is_configured_and_wired() -> None:
    """The Python clone budget must fail on regressions and empty scans."""
    config = _load_json(REPO_ROOT / ".jscpd.json")
    assert config["format"] == ["python"]
    assert config["failOnEmpty"] is True
    assert config["threshold"] <= 0.5

    package = _load_json(REPO_ROOT / "package.json")
    assert "jscpd" in package["devDependencies"]

    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    assert "check-py-dup" in makefile
    assert "quality-report-dup" in makefile
    assert "QUALITY_SECURITY_TARGETS := astrbot scripts" in makefile


def test_dashboard_duplication_gate_is_configured() -> None:
    """The Dashboard clone budget must reject empty scan results."""
    config = _load_json(REPO_ROOT / "dashboard" / ".jscpd.json")
    assert config["failOnEmpty"] is True
    assert config["threshold"] <= 0.15

    package = _load_json(REPO_ROOT / "dashboard" / "package.json")
    assert "dup:report" in package["scripts"]


def test_promoted_ruff_rules_document_backlog_exceptions() -> None:
    """Promoted low-backlog rules stay individually selected."""
    with (REPO_ROOT / "pyproject.toml").open("rb") as file:
        config = tomllib.load(file)
    lint = config["tool"]["ruff"]["lint"]
    for rule in ("B006", "B007", "B023", "B024", "B905", "PERF403", "SIM115"):
        assert rule in lint["select"]
    assert "SIM112" in lint["ignore"]


def test_python_format_ci_installs_root_toolchain_for_duplication() -> None:
    """The Python CI job must install root jscpd before make check-py."""
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "code-format.yml").read_text(
            encoding="utf-8"
        )
    )
    steps = workflow["jobs"]["python"]["steps"]
    uses = [step.get("uses", "") for step in steps]
    runs = [step.get("run", "") for step in steps]
    assert any(action.startswith("actions/setup-node@") for action in uses)
    assert "npm ci" in runs
    assert "make check-py" in runs
    assert runs.index("npm ci") < runs.index("make check-py")
