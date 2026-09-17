"""Regressions at real HTTP body and FastMCP lifecycle boundaries; no network."""

from __future__ import annotations

import asyncio
import gzip
import time
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Any

import httpx
import pytest
from fastmcp import Client

from tossinvest_mcp import server
from tossinvest_mcp.config import Settings
from tossinvest_mcp.retry import RetryTransport


class Body(httpx.AsyncByteStream):
    def __init__(self, error: type[BaseException] | None = None) -> None:
        self.error = error
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"ok":'
        if self.error is not None:
            raise self.error("body interrupted")
        yield b"true}"

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize(
    "error", [httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError]
)
async def test_body_failure_obeys_safe_method_retry_policy(
    method: str, error: type[httpx.TransportError]
) -> None:
    streams: list[Body] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if streams:
            assert streams[-1].closed
        stream = Body(error if not streams else None)
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    transport = RetryTransport(httpx.MockTransport(handle), backoff_base=0)
    async with httpx.AsyncClient(transport=transport) as client:
        if method == "GET":
            response = await client.request(method, "https://api.test/data")
            assert response.json() == {"ok": True}
        else:
            with pytest.raises(error):
                await client.request(
                    method, "https://api.test/orders", json={"quantity": 1}
                )
    assert len(streams) == (2 if method == "GET" else 1)
    assert all(stream.closed for stream in streams)


async def test_body_retry_exhaustion_closes_every_failed_response() -> None:
    streams: list[Body] = []

    def handle(request: httpx.Request) -> httpx.Response:
        stream = Body(httpx.ReadTimeout)
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    transport = RetryTransport(
        httpx.MockTransport(handle), max_retries=2, backoff_base=0
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.get("https://api.test/data")
    assert len(streams) == 3
    assert all(stream.closed for stream in streams)


async def test_body_cancellation_is_not_retried_and_closes_response() -> None:
    streams: list[Body] = []

    def handle(request: httpx.Request) -> httpx.Response:
        stream = Body(asyncio.CancelledError)
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    transport = RetryTransport(httpx.MockTransport(handle))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(asyncio.CancelledError):
            await client.get("https://api.test/data")
    assert len(streams) == 1
    assert streams[0].closed


@pytest.mark.parametrize("value", ["120", "31.5", "0"])
def test_server_retry_after_is_not_capped_by_local_backoff(value: str) -> None:
    transport = RetryTransport(httpx.MockTransport(lambda request: httpx.Response(200)))
    actual = transport._wait_for(httpx.Response(429, headers={"Retry-After": value}), 0)
    assert actual == float(value)


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "-inf", "invalid"])
def test_invalid_retry_after_uses_bounded_backoff(value: str) -> None:
    transport = RetryTransport(httpx.MockTransport(lambda request: httpx.Response(200)))
    actual = transport._wait_for(httpx.Response(429, headers={"Retry-After": value}), 0)
    assert actual == 0.5


def test_http_date_retry_after_uses_server_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 9, 17, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    value = format_datetime(
        datetime.fromtimestamp(now + 120, timezone.utc), usegmt=True
    )
    transport = RetryTransport(httpx.MockTransport(lambda request: httpx.Response(200)))
    actual = transport._wait_for(httpx.Response(429, headers={"Retry-After": value}), 0)
    assert actual == 120


@pytest.mark.parametrize("termination", ["normal", "exception", "cancel"])
async def test_owned_server_can_restart_and_call_http_tools(
    monkeypatch: pytest.MonkeyPatch, termination: str
) -> None:
    clients: list[httpx.AsyncClient] = []
    headers: list[str | None] = []

    def build(config: Settings) -> httpx.AsyncClient:
        def handle(request: httpx.Request) -> httpx.Response:
            headers.append(request.headers.get("X-Tossinvest-Account"))
            return httpx.Response(200, json={"result": []})

        client = httpx.AsyncClient(
            base_url="https://api.test",
            headers={"X-Tossinvest-Account": str(7 + len(clients))},
            transport=httpx.MockTransport(handle),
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
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200))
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


async def test_retry_after_delay_is_actually_used_before_next_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[float | str] = []

    async def sleep(delay: float) -> None:
        events.append(delay)

    def handle(request: httpx.Request) -> httpx.Response:
        events.append("request")
        if len(events) == 1:
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(200)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    transport = RetryTransport(httpx.MockTransport(handle))
    async with httpx.AsyncClient(transport=transport) as client:
        assert (await client.get("https://api.test/data")).status_code == 200
    assert events == ["request", 120.0, "request"]


async def test_buffered_compressed_body_is_decoded_exactly_once() -> None:
    class Compressed(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield gzip.compress(b'{"ok":true}')

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=Compressed()
        )

    transport = RetryTransport(httpx.MockTransport(handle))
    async with httpx.AsyncClient(transport=transport) as client:
        assert (await client.get("https://api.test/data")).json() == {"ok": True}
