"""One quality pass, nine runtime environments, one artifact and gated publication."""

from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def workflow(name: str) -> dict[str, Any]:
    path = ROOT / ".github" / "workflows" / name
    if not path.exists():
        pytest.skip("Workflow files are not included in the source distribution")
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_quality_is_not_repeated_in_runtime_matrix_and_artifact_is_built_once() -> None:
    ci = workflow("ci.yml")
    assert "workflow_call" in ci["on"]
    check = ci["jobs"]["check"]
    assert set(check["strategy"]["matrix"]["os"]) == {
        "ubuntu-latest",
        "macos-latest",
        "windows-latest",
    }
    assert set(check["strategy"]["matrix"]["python-version"]) == {
        "3.12",
        "3.13",
        "3.14",
    }
    runtime_commands = "\n".join(step.get("run", "") for step in check["steps"])
    assert "uv sync --frozen" in runtime_commands
    assert "pytest" in runtime_commands and "--run-e2e" not in runtime_commands
    assert not any(tool in runtime_commands for tool in ("ruff", "pyright", "uv build"))
    quality = "\n".join(step.get("run", "") for step in ci["jobs"]["quality"]["steps"])
    assert quality.count("ruff check") == quality.count("ruff format --check") == 1
    assert "pyright" in quality
    for target in ("3.12", "3.13", "3.14", "Linux", "Darwin", "Windows"):
        assert target in quality
    distributions = ci["jobs"]["distributions"]
    assert set(distributions["needs"]) == {"quality", "check", "latest"}
    latest = "\n".join(step.get("run", "") for step in ci["jobs"]["latest"]["steps"])
    assert "uv lock --upgrade" in latest
    assert "uv sync --frozen" in latest and "uv run --frozen pytest" in latest
    assert "--run-e2e" not in latest
    commands = [
        step.get("run", "") for job in ci["jobs"].values() for step in job["steps"]
    ]
    assert sum("uv build" in command for command in commands) == 1
    assert any(
        step.get("uses", "").startswith("actions/upload-artifact@")
        and step["with"]["name"] == "dist"
        for step in distributions["steps"]
    )


def test_release_publishes_only_the_artifact_from_same_commit_validation() -> None:
    release = workflow("publish.yml")
    jobs = release["jobs"]
    assert jobs["validate"]["uses"] == "./.github/workflows/ci.yml"
    assert jobs["pypi"]["needs"] == "validate"
    assert jobs["release"]["needs"] == "pypi"
    assert "build" not in jobs
    for name, job in jobs.items():
        assert "always()" not in job.get("if", "")
        assert job.get("continue-on-error", "false") == "false"
        assert not any(
            "uv build" in step.get("run", "") for step in job.get("steps", [])
        )
    assert jobs["validate"].get("secrets") is None
    assert jobs["validate"]["permissions"] == {"contents": "read"}
    assert jobs["pypi"]["permissions"]["id-token"] == "write"
    for name in ("pypi", "release"):
        assert any(
            step.get("uses", "").startswith("actions/download-artifact@")
            and step["with"]["name"] == "dist"
            for step in jobs[name]["steps"]
        )
