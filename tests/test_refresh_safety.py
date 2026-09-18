"""Spec refresh must never replace a valid bundle with a partial download."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx2
import pytest

_SPEC = importlib.util.spec_from_file_location(
    "refresh_spec", Path(__file__).resolve().parents[1] / "scripts" / "refresh_spec.py"
)
assert _SPEC is not None and _SPEC.loader is not None
r = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(r)


def document() -> dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {"title": "test", "version": "1.2.17"},
        "paths": {
            "/api/v1/prices": {
                "get": {
                    "operationId": "getPrices",
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
        "components": {"schemas": {}},
    }


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    destination = tmp_path / "spec"
    destination.mkdir()
    (destination / "openapi.json").write_bytes(b'{"original":true}\n')
    (destination / "overview.md").write_bytes(b"# previous overview\n")
    monkeypatch.setattr(r, "SPEC_DIR", destination)
    monkeypatch.setattr(sys, "argv", ["refresh_spec.py"])
    return destination


def responses(
    monkeypatch: pytest.MonkeyPatch,
    *,
    spec: bytes | None = None,
    overview: bytes = b"# new overview\n",
    overview_status: int = 200,
) -> dict[str, bytes]:
    content = json.dumps(document()).encode() if spec is None else spec
    original_client = httpx2.Client

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("openapi.json"):
            return httpx2.Response(200, content=content)
        assert request.url.path.endswith("overview.md")
        return httpx2.Response(overview_status, content=overview)

    monkeypatch.setattr(
        r.httpx2,
        "Client",
        lambda **kwargs: original_client(
            transport=httpx2.MockTransport(handler), **kwargs
        ),
    )
    return {"openapi.json": content, "overview.md": overview}


def contents(target: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in target.iterdir() if p.is_file()}


def test_failed_second_download_keeps_original_bundle(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
) -> None:
    old = contents(target)
    responses(monkeypatch, overview_status=503)
    with pytest.raises(httpx2.HTTPStatusError):
        r.main()
    assert contents(target) == old


@pytest.mark.parametrize("invalid", [b"<html>down</html>", b"[]", b"{}"])
def test_invalid_spec_does_not_replace_files(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
    invalid: bytes,
) -> None:
    old = contents(target)
    responses(monkeypatch, spec=invalid)
    with pytest.raises(ValueError):
        r.main()
    assert contents(target) == old


@pytest.mark.parametrize(
    "malformation",
    [
        "info",
        "version",
        "paths",
        "operation",
        "duplicate",
        "reference",
        "external_ref",
    ],
)
def test_invalid_contract_is_rejected_before_writing(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
    malformation: str,
) -> None:
    old = contents(target)
    spec = document()
    if malformation == "info":
        spec["info"] = None
    elif malformation == "version":
        spec["info"]["version"] = ""
    elif malformation == "paths":
        spec["paths"] = []
    elif malformation == "operation":
        del spec["paths"]["/api/v1/prices"]["get"]["operationId"]
    elif malformation == "duplicate":
        spec["paths"]["/api/v1/other"] = copy.deepcopy(spec["paths"]["/api/v1/prices"])
    else:
        ref = (
            "#/components/schemas/Missing"
            if malformation == "reference"
            else "other.json#/X"
        )
        spec["components"]["schemas"]["Broken"] = {"$ref": ref}
    responses(monkeypatch, spec=json.dumps(spec).encode())
    with pytest.raises(ValueError):
        r.main()
    assert contents(target) == old


@pytest.mark.parametrize("overview", [b"", b" \n", b"<!DOCTYPE html><html>down</html>"])
def test_invalid_overview_keeps_original_bundle(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
    overview: bytes,
) -> None:
    old = contents(target)
    responses(monkeypatch, overview=overview)
    with pytest.raises(ValueError):
        r.main()
    assert contents(target) == old


def test_check_reports_drift_without_writing(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
) -> None:
    old = contents(target)
    responses(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["refresh_spec.py", "--check"])
    result = r.main()
    assert contents(target) == old
    assert result == 1


def test_check_unchanged_and_successful_install(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
) -> None:
    expected = responses(monkeypatch)
    assert r.main() == 0
    assert contents(target) == expected
    monkeypatch.setattr(sys, "argv", ["refresh_spec.py", "--check"])
    assert r.main() == 0
    assert contents(target) == expected


def test_second_replace_failure_restores_both_files(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
) -> None:
    old = contents(target)
    responses(monkeypatch)
    replace = os.replace
    calls = 0

    def fail_once(source: Any, destination: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated disk failure")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_once)
    with pytest.raises(OSError, match="simulated disk failure"):
        r.main()
    assert contents(target) == old
    assert not list(target.parent.glob(".spec-refresh-*"))


def test_symlink_target_is_not_replaced(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
) -> None:
    old = (target / "overview.md").read_bytes()
    (target / "overview.md").unlink()
    external = target.parent / "external.md"
    external.write_bytes(old)
    try:
        (target / "overview.md").symlink_to(external)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows runner has no symlink creation privilege")
        raise
    before = contents(target)
    responses(monkeypatch)
    with pytest.raises(ValueError, match="symlink"):
        r.main()
    assert (target / "overview.md").is_symlink()
    assert external.read_bytes() == old
    assert contents(target) == before


def test_rollback_failure_retains_recoverable_originals(
    monkeypatch: pytest.MonkeyPatch, target: Path
) -> None:
    old = contents(target)
    responses(monkeypatch)
    replace = os.replace

    def fail_install_and_restore(source: Any, destination: Any) -> None:
        if Path(source).name in ("overview.md.new", "openapi.json.bak"):
            raise OSError("simulated install/rollback failure")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_install_and_restore)
    with pytest.raises(RuntimeError, match="manual recovery files retained") as error:
        r.main()
    recovery = list(target.parent.glob(".spec-refresh-*"))
    assert len(recovery) == 1
    assert str(recovery[0]) in str(error.value)
    assert (recovery[0] / "openapi.json.bak").read_bytes() == old["openapi.json"]
    assert (target / "overview.md").read_bytes() == old["overview.md"]


def test_interrupt_immediately_after_rename_restores_originals(
    monkeypatch: pytest.MonkeyPatch, target: Path
) -> None:
    old = contents(target)
    responses(monkeypatch)
    replace = os.replace
    interrupted = False

    def interrupt_after_rename(source: Any, destination: Any) -> None:
        nonlocal interrupted
        replace(source, destination)
        if not interrupted:
            interrupted = True
            raise KeyboardInterrupt("interrupted after rename")

    monkeypatch.setattr(os, "replace", interrupt_after_rename)
    with pytest.raises(KeyboardInterrupt):
        r.main()
    assert contents(target) == old
    assert not list(target.parent.glob(".spec-refresh-*"))


def test_failed_first_install_removes_new_files(
    monkeypatch: pytest.MonkeyPatch, target: Path
) -> None:
    for path in target.iterdir():
        path.unlink()
    responses(monkeypatch)
    replace = os.replace

    def fail_second_file(source: Any, destination: Any) -> None:
        if Path(source).name == "overview.md.new":
            raise OSError("second replacement failed")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_second_file)
    with pytest.raises(OSError, match="second replacement failed"):
        r.main()
    assert contents(target) == {}
    assert not list(target.parent.glob(".spec-refresh-*"))


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_interrupted_rollback_preserves_recovery_files(
    monkeypatch: pytest.MonkeyPatch, target: Path, interruption: type[BaseException]
) -> None:
    old = contents(target)
    responses(monkeypatch)
    replace = os.replace

    def fail_install_and_interrupt_restore(source: Any, destination: Any) -> None:
        if Path(source).name == "overview.md.new":
            raise OSError("simulated install failure")
        if Path(source).name == "openapi.json.bak":
            raise interruption("interrupted during rollback")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_install_and_interrupt_restore)
    with pytest.raises((RuntimeError, interruption)):
        r.main()
    recovery = list(target.parent.glob(".spec-refresh-*"))
    assert len(recovery) == 1
    assert (recovery[0] / "openapi.json.bak").read_bytes() == old["openapi.json"]
    assert (target / "overview.md").read_bytes() == old["overview.md"]
