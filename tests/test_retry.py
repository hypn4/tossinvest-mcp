"""Behavioral tests for retry."""

from __future__ import annotations

import asyncio
import gzip
from collections.abc import AsyncIterator

import httpx2
import pytest

from tossinvest_mcp.retry import RetryTransport


class Body(httpx2.AsyncByteStream):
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
    "error", [httpx2.ReadTimeout, httpx2.ReadError, httpx2.RemoteProtocolError]
)
async def test_body_failure_obeys_safe_method_retry_policy(
    method: str, error: type[httpx2.TransportError]
) -> None:
    streams: list[Body] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        if streams:
            assert streams[-1].closed
        stream = Body(error if not streams else None)
        streams.append(stream)
        return httpx2.Response(200, stream=stream)

    transport = RetryTransport(httpx2.MockTransport(handle), backoff_base=0)
    async with httpx2.AsyncClient(transport=transport) as client:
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

    def handle(request: httpx2.Request) -> httpx2.Response:
        stream = Body(httpx2.ReadTimeout)
        streams.append(stream)
        return httpx2.Response(200, stream=stream)

    transport = RetryTransport(
        httpx2.MockTransport(handle), max_retries=2, backoff_base=0
    )
    async with httpx2.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx2.ReadTimeout):
            await client.get("https://api.test/data")
    assert len(streams) == 3
    assert all(stream.closed for stream in streams)


async def test_body_cancellation_is_not_retried_and_closes_response() -> None:
    streams: list[Body] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        stream = Body(asyncio.CancelledError)
        streams.append(stream)
        return httpx2.Response(200, stream=stream)

    transport = RetryTransport(httpx2.MockTransport(handle))
    async with httpx2.AsyncClient(transport=transport) as client:
        with pytest.raises(asyncio.CancelledError):
            await client.get("https://api.test/data")
    assert len(streams) == 1
    assert streams[0].closed


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "-inf", "invalid"])
def test_invalid_retry_after_uses_bounded_backoff(value: str) -> None:
    transport = RetryTransport(
        httpx2.MockTransport(lambda request: httpx2.Response(200))
    )
    actual = transport._wait_for(
        httpx2.Response(429, headers={"Retry-After": value}), 0
    )
    assert actual == 0.5


async def test_retry_after_delay_is_actually_used_before_next_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[float | str] = []

    async def sleep(delay: float) -> None:
        events.append(delay)

    def handle(request: httpx2.Request) -> httpx2.Response:
        events.append("request")
        if len(events) == 1:
            return httpx2.Response(429, headers={"Retry-After": "120"})
        return httpx2.Response(200)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    transport = RetryTransport(httpx2.MockTransport(handle))
    async with httpx2.AsyncClient(transport=transport) as client:
        assert (await client.get("https://api.test/data")).status_code == 200
    assert events == ["request", 120.0, "request"]


async def test_buffered_compressed_body_is_decoded_exactly_once() -> None:
    class Compressed(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield gzip.compress(b'{"ok":true}')

    def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=Compressed()
        )

    transport = RetryTransport(httpx2.MockTransport(handle))
    async with httpx2.AsyncClient(transport=transport) as client:
        assert (await client.get("https://api.test/data")).json() == {"ok": True}


class _ScriptedTransport(httpx2.AsyncBaseTransport):
    """호출마다 미리 정한 status 또는 예외를 반환/발생시키는 내부 트랜스포트."""

    def __init__(self, steps: list[int | Exception]) -> None:
        self._steps = steps
        self.calls = 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        step = self._steps[min(self.calls, len(self._steps) - 1)]
        self.calls += 1
        if isinstance(step, Exception):
            raise step
        return httpx2.Response(step, json={"ok": True})


def _client(
    steps: list[int | Exception],
) -> tuple[httpx2.AsyncClient, _ScriptedTransport]:
    inner = _ScriptedTransport(steps)
    transport = RetryTransport(inner, max_retries=3, backoff_base=0.0, max_backoff=0.0)
    return httpx2.AsyncClient(base_url="https://api.test", transport=transport), inner


async def test_429_retried_for_get() -> None:
    client, inner = _client([429, 429, 200])
    async with client:
        resp = await client.get("/api/v1/prices")
    assert resp.status_code == 200
    assert inner.calls == 3


async def test_429_retried_even_for_post() -> None:
    """429 는 거절(미실행)이므로 POST(주문)도 재시도 안전."""
    client, inner = _client([429, 200])
    async with client:
        resp = await client.post("/api/v1/orders", json={})
    assert resp.status_code == 200
    assert inner.calls == 2


async def test_5xx_retried_for_get() -> None:
    client, inner = _client([503, 503, 200])
    async with client:
        resp = await client.get("/api/v1/prices")
    assert resp.status_code == 200
    assert inner.calls == 3


async def test_5xx_NOT_retried_for_post() -> None:
    """주문 POST 의 5xx 는 재시도 금지(서버측 체결 후 응답 유실 시 이중 주문)."""
    client, inner = _client([503, 200])
    async with client:
        resp = await client.post("/api/v1/orders", json={})
    assert resp.status_code == 503  # 재시도 없이 즉시 5xx 반환
    assert inner.calls == 1


async def test_network_error_retried_for_get() -> None:
    client, inner = _client([httpx2.ConnectError("boom"), 200])
    async with client:
        resp = await client.get("/api/v1/prices")
    assert resp.status_code == 200
    assert inner.calls == 2


async def test_network_error_NOT_retried_for_post() -> None:
    """주문 POST 의 네트워크 오류/타임아웃은 재시도 금지(이중 주문 방지)."""
    client, inner = _client([httpx2.ReadTimeout("timeout"), 200])
    async with client:
        with pytest.raises(httpx2.ReadTimeout):
            await client.post("/api/v1/orders", json={})
    assert inner.calls == 1


async def test_max_retries_exhausted_returns_last_response() -> None:
    client, inner = _client([429, 429, 429, 429, 429])
    async with client:
        resp = await client.get("/api/v1/prices")
    assert resp.status_code == 429
    assert inner.calls == 4  # 최초 1 + 재시도 3


async def test_retry_after_header_respected() -> None:
    captured: list[float] = []

    class _T(RetryTransport):
        def _wait_for(self, response: httpx2.Response, attempt: int) -> float:
            wait = super()._wait_for(response, attempt)
            captured.append(wait)
            return wait

    calls = {"n": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx2.Response(429, headers={"Retry-After": "0"})
        return httpx2.Response(200, json={"ok": True})

    transport = _T(httpx2.MockTransport(handler), max_retries=3, backoff_base=99.0)
    async with httpx2.AsyncClient(
        base_url="https://api.test", transport=transport
    ) as c:
        resp = await c.get("/api/v1/prices")
    assert resp.status_code == 200
    assert captured == [0.0]  # backoff(99s) 대신 Retry-After(0s) 사용
