"""Behavioral tests for lifecycle."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from tossinvest_mcp import candle_cache, server
from tossinvest_mcp.config import Settings
from tossinvest_mcp.retry import RetryTransport


@pytest.mark.parametrize("value", ["120", "31.5", "0"])
def test_server_retry_after_is_not_capped_by_local_backoff(value: str) -> None:
    transport = RetryTransport(
        httpx2.MockTransport(lambda request: httpx2.Response(200))
    )
    actual = transport._wait_for(
        httpx2.Response(429, headers={"Retry-After": value}), 0
    )
    assert actual == float(value)


def test_http_date_retry_after_uses_server_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 9, 17, tzinfo=UTC).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    value = format_datetime(datetime.fromtimestamp(now + 120, UTC), usegmt=True)
    transport = RetryTransport(
        httpx2.MockTransport(lambda request: httpx2.Response(200))
    )
    actual = transport._wait_for(
        httpx2.Response(429, headers={"Retry-After": value}), 0
    )
    assert actual == 120


@pytest.mark.parametrize("termination", ["normal", "exception", "cancel"])
async def test_owned_server_can_restart_and_call_http_tools(
    monkeypatch: pytest.MonkeyPatch, termination: str
) -> None:
    clients: list[httpx2.AsyncClient] = []
    headers: list[str | None] = []

    def build(config: Settings) -> httpx2.AsyncClient:
        def handle(request: httpx2.Request) -> httpx2.Response:
            headers.append(request.headers.get("X-Test-Client-Revision"))
            return httpx2.Response(200, json={"result": []})

        client = httpx2.AsyncClient(
            base_url="https://api.test",
            headers={"X-Test-Client-Revision": str(7 + len(clients))},
            transport=httpx2.MockTransport(handle),
        )
        clients.append(client)
        return client

    monkeypatch.setattr(server, "build_client", build)
    config = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        client_id="test",
        client_secret="test",
        base_url="https://api.test",
    )
    mcp = server.build_server(config)
    called = asyncio.Event()

    async def session(first: bool) -> None:
        async with Client(mcp) as client:
            result = await client.call_tool("getPrices", {"symbols": "005930"})
            assert not result.is_error
            if first and termination == "exception":
                raise RuntimeError("consumer failed")
            if first and termination == "cancel":
                called.set()
                await asyncio.Event().wait()

    for index in range(3):
        if index == 0 and termination == "exception":
            with pytest.raises(RuntimeError, match="consumer failed"):
                await session(True)
        elif index == 0 and termination == "cancel":
            pending = asyncio.create_task(session(True))
            try:
                await asyncio.wait_for(called.wait(), 5)
            finally:
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
        else:
            await session(False)
        assert clients[-1].is_closed
    assert len(clients) == 3
    assert headers == ["7", "8", "9"]


def test_failed_server_assembly_does_not_allocate_http_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allocated: list[object] = []

    def build(config: Settings) -> Any:
        allocated.append(object())
        return httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda request: httpx2.Response(200))
        )

    def fail(mcp: Any) -> None:
        raise RuntimeError("registration failed")

    monkeypatch.setattr(server, "build_client", build)
    monkeypatch.setattr(server, "register_prompts", fail)
    config = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        client_id="test",
        client_secret="test",
    )
    with pytest.raises(RuntimeError, match="registration failed"):
        server.build_server(config)
    assert allocated == []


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
    stores: list[candle_cache._SqliteStore] = []
    original = candle_cache._SqliteStore

    class ObservedStore(original):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            stores.append(self)

    monkeypatch.setattr(candle_cache, "_SqliteStore", ObservedStore)
    http = httpx2.AsyncClient(
        base_url="https://api.test",
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(200, json={"result": []})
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
