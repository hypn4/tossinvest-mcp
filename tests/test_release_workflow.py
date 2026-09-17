"""Release must validate its own commit before building or requesting publish rights."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def workflow(name: str):
    path = ROOT / ".github" / "workflows" / name
    if not path.exists():
        pytest.skip("Workflow files are not included in the source distribution")
    # BaseLoader preserves GitHub's `on` key instead of treating it as YAML 1.1 bool.
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_ci_is_reusable_and_keeps_nine_validation_jobs() -> None:
    ci = workflow("ci.yml")
    assert "workflow_call" in ci["on"]
    check = ci["jobs"]["check"]
    matrix = check["strategy"]["matrix"]
    assert set(matrix["os"]) == {"ubuntu-latest", "macos-latest", "windows-latest"}
    assert set(matrix["python-version"]) == {"3.12", "3.13", "3.14"}
    commands = [step.get("run", "") for step in check["steps"]]
    assert any("uv sync --frozen" in cmd for cmd in commands)
    assert any("pytest" in cmd and "--run-e2e" not in cmd for cmd in commands)
    assert any("ruff check" in cmd for cmd in commands)
    assert any("ruff format --check" in cmd for cmd in commands)
    assert any("pyright" in cmd for cmd in commands)


def test_release_gates_all_artifacts_and_publishing_on_same_commit_validation() -> None:
    release = workflow("publish.yml")
    jobs = release["jobs"]
    assert jobs["validate"]["uses"] == "./.github/workflows/ci.yml"
    assert jobs["build"]["needs"] == "validate"
    assert jobs["pypi"]["needs"] == "build"
    assert jobs["release"]["needs"] == "pypi"
    for name in ("validate", "build", "pypi", "release"):
        assert "always()" not in jobs[name].get("if", "")
        assert jobs[name].get("continue-on-error", "false") == "false"
    assert jobs["validate"].get("secrets") is None
    assert jobs["validate"]["permissions"] == {"contents": "read"}
    for name in ("validate", "build"):
        assert (
            jobs[name]
            .get("permissions", release.get("permissions", {}))
            .get("id-token", "none")
            != "write"
        )
    assert jobs["pypi"]["permissions"]["id-token"] == "write"
