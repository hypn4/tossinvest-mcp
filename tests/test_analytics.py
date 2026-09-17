"""Behavioral tests for analytics."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from tests.factories import bar_series, raw
from tossinvest_mcp import analytics as a
from tossinvest_mcp import candle_cache
from tossinvest_mcp.analytics import _error_detail, _result


def test_error_detail_parses_envelope() -> None:
    resp = httpx.Response(
        404,
        json={
            "error": {
                "code": "INVALID_SYMBOL",
                "message": "유효하지 않은 종목",
                "requestId": "req-1",
            }
        },
    )
    detail = _error_detail(resp)
    assert "INVALID_SYMBOL" in detail
    assert "유효하지 않은 종목" in detail
    assert "req-1" in detail


def test_error_detail_falls_back_to_reference_id_header() -> None:
    resp = httpx.Response(
        400,
        json={"error": {"code": "invalid-request", "message": "잘못된 요청"}},
        headers={"referenceId": "ref-9"},
    )
    assert "ref-9" in _error_detail(resp)


def test_error_detail_fallback_plain_body() -> None:
    detail = _error_detail(httpx.Response(500, text="oops"))
    assert "500" in detail and "oops" in detail


async def test_result_raises_toolerror_with_message() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"code": "BAD", "message": "잘못된 요청", "requestId": "x"}},
        )

    client = httpx.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(ToolError) as ei:
            await _result(client, "/api/v1/prices", {"symbols": "X"})
        assert "BAD" in str(ei.value) and "잘못된 요청" in str(ei.value)
    finally:
        await client.aclose()


def zero_price_series(prices: list[float]):
    return bar_series(
        prices, start="2026-09-01T00:00:00+00:00", step=timedelta(days=1), volume=1.0
    )


async def test_zero_price_survives_mcp_and_sqlite_round_trip(tmp_path: Path) -> None:
    data = zero_price_series([0.0, 10.0])
    payload = [raw(c) for c in data]
    path = str(tmp_path / "zero.db")
    with closing(candle_cache.CandleCache(db_path=path)) as cache:
        async with httpx.AsyncClient(
            base_url="https://api.test",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"result": {"candles": payload, "nextBefore": None}}
                )
            ),
        ) as http:
            mcp = FastMCP("zero-price-contract")
            a.register_analytics(mcp, http, cache=cache)
            async with Client(mcp) as client:
                result = await client.call_tool(
                    "analyze_indicators", {"symbol": "005930"}, raise_on_error=False
                )
                assert not result.is_error
                assert result.data["change"]["pct_period"] is None
                json.dumps(result.data, allow_nan=False)
    with closing(candle_cache.CandleCache(db_path=path)) as restored:
        assert (await restored.snapshot("005930", "1d")) == [data[0]]
