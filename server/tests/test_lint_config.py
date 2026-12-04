"""Tests for the repository's ruff lint configuration and CI/docs version parity."""

from pathlib import Path
import re
import tomllib


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def test_pyproject_has_ruff_lint_select():
    pyproject = tomllib.loads((_repo_root() / "pyproject.toml").read_text(encoding="utf-8"))
    select = pyproject.get("tool", {}).get("ruff", {}).get("lint", {}).get("select")
    assert isinstance(select, list) and select, "pyproject.toml must define [tool.ruff.lint] select"


def test_ci_and_contributing_pin_same_ruff_version():
    pattern = re.compile(r"uvx\s+ruff@([0-9]+(?:\.[0-9]+)+)\s+check\b")

    ci_text = (_repo_root() / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    contributing_text = (_repo_root() / ".github" / "CONTRIBUTING.md").read_text(encoding="utf-8")

    ci_matches = pattern.findall(ci_text)
    contributing_matches = pattern.findall(contributing_text)

    assert ci_matches, "ci.yml must run uvx ruff@<version> check"
    assert contributing_matches, ".github/CONTRIBUTING.md must document uvx ruff@<version> check"
    assert set(ci_matches) == set(contributing_matches), (
        f"ruff version mismatch: ci.yml has {ci_matches}, CONTRIBUTING.md has {contributing_matches}"
    )
