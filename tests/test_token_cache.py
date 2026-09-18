"""Opt-in token sharing: mock OAuth, real SQLite locking, no live credentials."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import sqlite3
from pathlib import Path
from typing import Any

import httpx2
import pytest

from tossinvest_mcp.auth import ClientCredentialsAuth
from tossinvest_mcp.client import build_client
from tossinvest_mcp.config import Settings


class TokenServer:
    def __init__(self) -> None:
        self.issued = 0
        self.reject = False

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(0)
        if request.url.path == "/oauth2/token":
            self.issued += 1
            self.reject = False
            return httpx2.Response(
                200,
                json={
                    "access_token": f"T{self.issued}",
                    "expires_in": 3600,
                },
            )
        valid = (
            not self.reject
            and request.headers.get("Authorization") == f"Bearer T{self.issued}"
        )
        return httpx2.Response(200 if valid else 401, json={"ok": valid})


def auth(path: Path, server: TokenServer, **kwargs: Any) -> ClientCredentialsAuth:
    return ClientCredentialsAuth(
        token_url="https://api.test/oauth2/token",
        client_id="test-id",
        client_secret="test-secret",
        transport=httpx2.MockTransport(server.handle),
        token_cache_path=str(path),
        **kwargs,
    )


def client(path: Path, server: TokenServer) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        base_url="https://api.test",
        auth=auth(path, server),
        transport=httpx2.MockTransport(server.handle),
    )


async def test_separate_clients_share_token_and_401_single_flight(
    tmp_path: Path,
) -> None:
    server = TokenServer()
    path = tmp_path / "tokens.sqlite3"
    async with client(path, server) as first, client(path, server) as second:
        result = await asyncio.gather(first.get("/prices"), second.get("/prices"))
        assert [r.status_code for r in result] == [200, 200]
        assert server.issued == 1
        server.reject = True
        result = await asyncio.gather(first.get("/prices"), second.get("/prices"))
        assert [r.status_code for r in result] == [200, 200]
        assert server.issued == 2
    async with client(path, server) as restarted:
        assert (await restarted.get("/prices")).status_code == 200
    assert server.issued == 2
    data = path.read_bytes()
    assert b"test-secret" not in data and b"test-id" not in data
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600


async def test_build_client_wires_shared_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = TokenServer()
    monkeypatch.setattr(
        httpx2, "AsyncHTTPTransport", lambda: httpx2.MockTransport(server.handle)
    )
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue] -- BaseSettings runtime keyword
        client_id="test-id",
        client_secret="test-secret",
        base_url="https://api.test",
        token_cache_path=str(tmp_path / "shared.db"),
    )
    async with build_client(settings) as first, build_client(settings) as second:
        assert (await first.get("/prices")).status_code == 200
        assert (await second.get("/prices")).status_code == 200
    assert server.issued == 1


@pytest.mark.parametrize(
    "payload", [{}, {"access_token": ""}, {"access_token": None}, {"access_token": 123}]
)
async def test_invalid_access_token_response_is_rejected(
    payload: dict[str, Any],
) -> None:
    def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, json=payload if request.url.path == "/oauth2/token" else {"ok": True}
        )

    credentials = ClientCredentialsAuth(
        token_url="https://api.test/oauth2/token",
        client_id="id",
        client_secret="secret",
        transport=httpx2.MockTransport(handle),
    )
    async with httpx2.AsyncClient(
        auth=credentials, transport=httpx2.MockTransport(handle)
    ) as http:
        with pytest.raises(ValueError, match="access_token"):
            await http.get("https://api.test/prices")


async def test_cache_corruption_fails_closed(tmp_path: Path) -> None:
    server = TokenServer()
    path = tmp_path / "broken.db"
    path.write_bytes(b"not a sqlite database")
    path.chmod(0o600)
    async with client(path, server) as http:
        with pytest.raises(sqlite3.DatabaseError):
            await http.get("/prices")
    assert server.issued == 0
    assert path.read_bytes() == b"not a sqlite database"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
async def test_publicly_readable_token_cache_is_rejected(tmp_path: Path) -> None:
    server = TokenServer()
    path = tmp_path / "public.db"
    path.touch(mode=0o644)
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        async with client(path, server) as http:
            await http.get("/prices")
    assert server.issued == 0


@pytest.mark.skipif(os.name != "posix", reason="Symlinks require privileges on Windows")
async def test_symlink_cache_is_rejected(tmp_path: Path) -> None:
    server = TokenServer()
    external = tmp_path / "external.db"
    external.touch(mode=0o600)
    path = tmp_path / "link.db"
    path.symlink_to(external)
    with pytest.raises((ValueError, OSError)):
        async with client(path, server) as http:
            await http.get("/prices")
    assert server.issued == 0
    assert external.read_bytes() == b""


async def test_lock_wait_is_cancellable_and_never_mints_uncoordinated_token(
    tmp_path: Path,
) -> None:
    server = TokenServer()
    path = tmp_path / "locked.db"
    path.touch(mode=0o600)
    lock = sqlite3.connect(path, isolation_level=None)
    lock.execute("BEGIN IMMEDIATE")
    try:
        async with client(path, server) as http:
            pending = asyncio.create_task(http.get("/prices"))
            await asyncio.sleep(0.03)
            assert not pending.done()
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert server.issued == 0
    finally:
        lock.close()
    async with client(path, server) as http:
        assert (await http.get("/prices")).status_code == 200
    assert server.issued == 1


def _process_client(path: str, issued: Any, start: Any, output: Any) -> None:
    """Spawn-safe worker; shared counter simulates the vendor's one-live-token policy."""

    async def run() -> int:
        async def handle(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/oauth2/token":
                with issued.get_lock():
                    issued.value += 1
                    token = issued.value
                await asyncio.sleep(0.02)
                return httpx2.Response(
                    200, json={"access_token": f"T{token}", "expires_in": 3600}
                )
            with issued.get_lock():
                current = issued.value
            valid = request.headers.get("Authorization") == f"Bearer T{current}"
            return httpx2.Response(200 if valid else 401)

        credentials = ClientCredentialsAuth(
            token_url="https://api.test/oauth2/token",
            client_id="process-id",
            client_secret="process-secret",
            transport=httpx2.MockTransport(handle),
            token_cache_path=path,
        )
        async with httpx2.AsyncClient(
            base_url="https://api.test",
            auth=credentials,
            transport=httpx2.MockTransport(handle),
        ) as http:
            return (await http.get("/prices")).status_code

    try:
        if not start.wait(timeout=10):
            raise TimeoutError("Parent did not start workers")
        output.put(asyncio.run(run()))
    # ruff: ignore[BLE001] -- Child reports any unexpected exception type to the parent assertion.
    except Exception as exc:
        output.put(type(exc).__name__)


def test_processes_share_one_issued_token(tmp_path: Path) -> None:
    context = multiprocessing.get_context("spawn")
    issued = context.Value("i", 0)
    start = context.Event()
    output = context.Queue()
    processes = [
        context.Process(
            target=_process_client,
            args=(str(tmp_path / "processes.db"), issued, start, output),
        )
        for _ in range(2)
    ]
    try:
        for process in processes:
            process.start()
        start.set()
        results = [output.get(timeout=20) for _ in processes]
        for process in processes:
            process.join(timeout=5)
            assert process.exitcode == 0
        assert results == [200, 200]
        assert issued.value == 1
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            if process.pid is not None:
                process.join(timeout=5)
        output.close()
        output.join_thread()
