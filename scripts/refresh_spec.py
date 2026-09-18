"""공식 스펙 다운로드 → 사전 검증 → 파일별 원자 교체(실패 시 복원).

사용:
    uv run python scripts/refresh_spec.py
    uv run python scripts/refresh_spec.py --check

--check 는 파일을 변경하지 않고, 차이가 있으면 종료 코드 1을 반환한다.
다중 파일의 전원 장애/SIGKILL 원자성은 보장하지 않는다. 동시 갱신은 피할 것.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx2

BASE = "https://openapi.tossinvest.com/openapi-docs"
SPEC_DIR = Path(__file__).resolve().parent.parent / "tossinvest_mcp" / "spec"
SOURCES = {
    "openapi.json": f"{BASE}/latest/openapi.json",
    "overview.md": f"{BASE}/overview.md",
}
_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}


def _validate(documents: dict[str, bytes]) -> dict[str, Any]:
    """기본 구조와 내부 참조 검증. 완전한 OpenAPI 의미 검증을 대체하지 않는다."""
    spec = json.loads(documents["openapi.json"])
    if not isinstance(spec, dict):
        # ruff: ignore[TRY004] -- Invalid downloaded document content is a ValueError contract.
        raise ValueError("Expected an OpenAPI object")
    version = spec.get("openapi")
    if (
        not isinstance(version, str)
        or re.fullmatch(r"3\.[01]\.[0-9]+", version) is None
    ):
        raise ValueError("Expected an OpenAPI 3.0/3.1 version string")
    info = spec.get("info")
    if not isinstance(info, dict) or not all(
        isinstance(info.get(key), str) and info[key].strip()
        for key in ("title", "version")
    ):
        raise ValueError("OpenAPI info.title and info.version must be nonempty strings")
    paths = spec.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise ValueError("OpenAPI paths must be a nonempty object")
    ids: set[str] = set()
    for path, item in paths.items():
        if not path.startswith("/") or not isinstance(item, dict):
            raise ValueError("Invalid OpenAPI path item")
        for method, operation in item.items():
            if method not in _METHODS:
                continue
            if not isinstance(operation, dict):
                # ruff: ignore[TRY004] -- Invalid downloaded document content is a ValueError contract.
                raise ValueError("Invalid OpenAPI operation")
            operation_id = operation.get("operationId")
            if (
                not isinstance(operation_id, str)
                or not operation_id.strip()
                or operation_id in ids
            ):
                raise ValueError("Missing or duplicate OpenAPI operationId")
            ids.add(operation_id)
    if not ids:
        raise ValueError("OpenAPI document contains no operations")
    components = spec.get("components", {})
    if not isinstance(components, dict) or not isinstance(
        components.get("schemas", {}), dict
    ):
        # ruff: ignore[TRY004] -- Invalid downloaded document content is a ValueError contract.
        raise ValueError("Invalid OpenAPI components.schemas")

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, dict):
            if "$ref" in node:
                ref = node["$ref"]
                if not isinstance(ref, str) or not ref.startswith("#/"):
                    raise ValueError(
                        f"External/non-pointer reference needs manual review: {ref!r}"
                    )
                current: Any = spec
                try:
                    for part in ref[2:].split("/"):
                        key = part.replace("~1", "/").replace("~0", "~")
                        if isinstance(current, list):
                            if not key.isdecimal() or (
                                len(key) > 1 and key.startswith("0")
                            ):
                                raise ValueError("Invalid array index")
                            current = current[int(key)]
                        else:
                            current = current[key]
                except (KeyError, IndexError, TypeError, ValueError) as exc:
                    raise ValueError(f"Unresolved OpenAPI reference: {ref}") from exc
            for value in node.values():
                walk(value)

    walk(spec)
    overview = documents["overview.md"].decode("utf-8").lstrip("\ufeff \t\r\n")
    if not overview or overview.lower().startswith(("<html", "<!doctype html")):
        raise ValueError(
            "Expected a nonempty Markdown overview, not an HTML error page"
        )
    return spec


def _install(documents: dict[str, bytes], destination: Path) -> None:
    """Stage the entire bundle before replacement; preserve backups on rollback failure."""
    destination.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".spec-refresh-", dir=destination.parent))
    applied: list[str] = []
    originals: dict[str, Path | None] = {}
    preserve_recovery = False
    try:
        for name, content in documents.items():
            target = destination / name
            if target.is_symlink():
                raise ValueError(f"Refusing to replace a symlink: {target}")
            backup = staging / f"{name}.bak" if target.exists() else None
            if backup is not None:
                shutil.copy2(target, backup)
            originals[name] = backup
            staged = staging / f"{name}.new"
            staged.write_bytes(content)
            if backup is not None:
                shutil.copymode(backup, staged)
        # From the first replacement until commit/rollback completes, retain recovery
        # files by default: rollback itself can also be interrupted.
        preserve_recovery = True
        try:
            for name in documents:
                # Track first so an interrupt immediately after rename also rolls back.
                applied.append(name)
                os.replace(staging / f"{name}.new", destination / name)
        except BaseException as failure:
            rollback_errors: list[str] = []
            for name in reversed(applied):
                try:
                    backup = originals[name]
                    if backup is None:
                        (destination / name).unlink(missing_ok=True)
                    else:
                        os.replace(backup, destination / name)
                # ruff: ignore[BLE001] -- Rollback must retain recovery copies even when rollback is interrupted.
                except BaseException as exc:
                    rollback_errors.append(f"{name}: {type(exc).__name__}: {exc}")
            if rollback_errors:
                raise RuntimeError(
                    f"Spec refresh failed; manual recovery files retained in {staging}: "
                    + "; ".join(rollback_errors)
                ) from failure
            preserve_recovery = False
            raise
        else:
            preserve_recovery = False
    finally:
        if not preserve_recovery:
            shutil.rmtree(staging)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="Detect drift without writing files"
    )
    args = parser.parse_args()
    documents: dict[str, bytes] = {}
    with httpx2.Client(timeout=30.0) as client:
        for name, url in SOURCES.items():
            response = client.get(url)
            response.raise_for_status()
            documents[name] = response.content
    spec = _validate(documents)
    different = [
        name
        for name, content in documents.items()
        if not (SPEC_DIR / name).is_file() or (SPEC_DIR / name).read_bytes() != content
    ]
    info = spec["info"]
    print(f"upstream: {info['title']} v{info['version']} (paths {len(spec['paths'])})")
    if args.check:
        print(
            "different: " + ", ".join(different)
            if different
            else "pinned files are unchanged"
        )
        return int(bool(different))
    _install(documents, SPEC_DIR)
    for name, content in documents.items():
        print(f"saved {name}  ({len(content):,} bytes)")
    print(
        "git diff 로 변경을 확인하고, spec/SOURCE.md 버전·검증일·해시를 함께 갱신하세요."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
