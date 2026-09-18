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
from pydantic import TypeAdapter, ValidationError
from talipp.indicators import ADX, Stoch
from talipp.ohlcv import OHLCVFactory

from tests.factories import bar_series, raw
from tossinvest_mcp import analytics as a
from tossinvest_mcp import candle_cache
from tossinvest_mcp.analytics import _error_detail, _result
from tossinvest_mcp.server import build_server, load_spec


def test_analysis_symbol_contract_matches_pinned_single_symbol_rule() -> None:
    adapter = TypeAdapter(a._SYMBOL)
    expected = load_spec()["components"]["parameters"]["SymbolQuery"]["schema"]
    assert adapter.json_schema()["pattern"] == expected["pattern"]
    for symbol in ("005930", "0101N0", "aapl", "BRK.B", "BRK-B"):
        assert adapter.validate_python(symbol) == symbol
    for invalid in ("", "AAPL,MSFT", " AAPL", "AAPL\n", "AAPL/foo", "애플", 5930, True):
        with pytest.raises(ValidationError):
            adapter.validate_python(invalid)


@pytest.mark.parametrize(
    "name", ["analyze_indicators", "intraday_vwap", "get_market_signals"]
)
async def test_analysis_rejects_invalid_symbols_before_http(name: str) -> None:
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(400, json={"error": {"message": "should not be reached"}})

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handle)
    ) as http:
        async with Client(build_server(client=http)) as client:
            for symbol in ("AAPL,MSFT", "", "AAPL/foo", "AAPL\n"):
                result = await client.call_tool(
                    name, {"symbol": symbol}, raise_on_error=False
                )
                assert result.is_error
                assert calls == [], (
                    "Invalid symbols must be rejected before any request"
                )


async def test_multi_symbol_generated_rest_tool_remains_unchanged() -> None:
    calls: list[httpx.Request] = []
    payload = {
        "result": [
            {"symbol": "AAPL", "lastPrice": "10", "currency": "USD"},
            {"symbol": "MSFT", "lastPrice": "20", "currency": "USD"},
        ]
    }

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handle)
    ) as http:
        async with Client(build_server(client=http)) as client:
            result = await client.call_tool("getPrices", {"symbols": "AAPL,MSFT"})
    assert not result.is_error and result.data == payload
    assert len(calls) == 1
    assert calls[0].url.params["symbols"] == "AAPL,MSFT"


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


@pytest.mark.parametrize(
    ("length", "name"), [(16, "stoch"), (17, "stoch"), (28, "adx")]
)
async def test_short_history_keeps_ready_indicators_through_mcp(
    length: int, name: str
) -> None:
    prices = [100.0 + i * 0.1 + (i % 3) * 0.4 for i in range(length)]
    candles = bar_series(prices, step=timedelta(days=1))
    for candle in candles:
        candle.update(high=candle["close"] + 2, low=candle["close"] - 1)
    ohlcv = OHLCVFactory.from_matrix(
        [
            [c[key] for key in ("open", "high", "low", "close", "volume")]
            for c in candles
        ]
    )
    if name == "stoch":
        expected = Stoch(period=14, smoothing_period=3, input_values=ohlcv)[-1]
        section, fields = "momentum", ("k", "d")
    else:
        expected = ADX(di_period=14, adx_period=14, input_values=ohlcv)[-1]
        section, fields = "trend", ("adx", "plus_di", "minus_di")
    assert expected is not None and all(
        getattr(expected, field) is not None for field in fields
    )
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/api/v1/candles"
        assert "before" not in request.url.params
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "result": {
                    "candles": [raw(c) for c in candles],
                    "nextBefore": None,
                }
            },
        )

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handle)
    ) as http:
        async with Client(build_server(client=http)) as client:
            response = await client.call_tool(
                "analyze_indicators",
                {
                    "symbol": "005930",
                    "interval": "1d",
                    "lookback": 30,
                },
            )
    assert not response.is_error and len(requests) == 1
    assert response.data["bars"] == length < 30
    assert response.data[section][name] == {
        field: round(getattr(expected, field), 2) for field in fields
    }
    assert response.data[section][f"{name}_state"] is not None
    json.dumps(response.data, allow_nan=False)
