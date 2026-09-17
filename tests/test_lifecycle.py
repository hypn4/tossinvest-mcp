"""Exercise shutdown through a real FastMCP lifespan with mock HTTP and real SQLite."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client

from tossinvest_mcp import analytics, server
from tossinvest_mcp.config import Settings


def settings(path: Path) -> Settings:
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        client_id="test-id",
        client_secret="test-secret",
        cache_db_path=str(path),
    )


@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize("termination", ["normal", "exception", "cancel"])
async def test_server_closes_sqlite_and_only_owned_http_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owned: bool,
    termination: str,
) -> None:
    stores: list[analytics._SqliteStore] = []
    original = analytics._SqliteStore

    class ObservedStore(original):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            stores.append(self)

    monkeypatch.setattr(analytics, "_SqliteStore", ObservedStore)
    http = httpx.AsyncClient(
        base_url="https://api.test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"result": []})
        ),
    )
    monkeypatch.setattr(server, "build_client", lambda config: http)
    config = settings(tmp_path / "candles.db")
    mcp = server.build_server(config, client=None if owned else http)
    entered = asyncio.Event()

    async def use_server() -> None:
        async with Client(mcp) as client:
            assert await client.list_tools()
            assert stores
            stores[-1].load_candles("AAPL", "1m")
            if termination == "exception":
                raise RuntimeError("consumer failed")
            if termination == "cancel":
                entered.set()
                await asyncio.Event().wait()

    try:
        if termination == "exception":
            with pytest.raises(RuntimeError, match="consumer failed"):
                await use_server()
        elif termination == "cancel":
            pending = asyncio.create_task(use_server())
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
            finally:
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
        else:
            await use_server()
            if not owned:
                await use_server()  # restart the same server with caller-owned HTTP
                assert len(stores) == 2
        assert stores
        for store in stores:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                store.load_candles("AAPL", "1m")
        assert http.is_closed is owned
        if not owned:
            assert (await http.get("/still-usable")).status_code == 200
    finally:
        # Also clean up on the red run before production shutdown is implemented.
        for store in stores:
            store.close()
        await http.aclose()
