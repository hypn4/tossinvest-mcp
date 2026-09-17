"""Numeric boundary regressions: real calculations, SQLite and MCP; mock HTTP only."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP

from tossinvest_mcp import analytics as a


def bars(
    prices: list[float], volumes: list[float] | None = None
) -> list[dict[str, Any]]:
    start = datetime.fromisoformat("2026-09-16T09:01:00+09:00")
    return [
        {
            "timestamp": (start + timedelta(minutes=i)).isoformat(),
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "volume": volumes[i] if volumes is not None else 100.0,
        }
        for i, price in enumerate(prices)
    ]


def raw(candle: dict[str, Any]) -> dict[str, Any]:
    return {
        "timestamp": candle["timestamp"],
        "volume": str(candle["volume"]),
        **{f"{key}Price": str(candle[key]) for key in ("open", "high", "low", "close")},
    }


@pytest.mark.parametrize("mode", ["no_trades", "flat", "zero_volume_moving"])
def test_no_directional_flow_is_zero_without_overbought_or_oversold(mode: str) -> None:
    prices = (
        [10.0] * 30
        if mode != "zero_volume_moving"
        else [float(i + 1) for i in range(30)]
    )
    volumes = [100.0 if mode == "flat" else 0.0] * 30
    # TA-Lib v0.6.4 ta_MFI.c returns zero when total directional flow is < 1.
    values = a.money_flow_index(prices, prices, prices, volumes)
    assert values == [0.0] * 16
    output = a.compute_indicators(bars(prices, volumes))
    assert output["volume"]["mfi"] == 0.0
    assert output["volume"]["mfi_state"] is None
    assert output["volume"]["mfi_note"]
    json.dumps(output, allow_nan=False)


@pytest.mark.parametrize(
    ("prices", "expected", "state"),
    [
        ([float(i + 1) for i in range(30)], 100.0, "과매수"),
        ([float(30 - i) for i in range(30)], 0.0, "과매도"),
    ],
)
def test_one_sided_flow_keeps_numeric_value_and_interpretation(
    prices: list[float],
    expected: float,
    state: str,
) -> None:
    result = a.compute_indicators(bars(prices))["volume"]
    assert result["mfi"] == expected
    assert result["mfi_state"] == state
    assert result["mfi_note"] is None


def test_mfi_uses_current_window_not_historical_activity() -> None:
    candles = bars([10.0, 11.0, 12.0] + [12.0] * 14)
    assert a.compute_indicators(candles[:-1])["volume"]["mfi_state"] == "과매수"
    latest = a.compute_indicators(candles)["volume"]
    assert latest["mfi"] == 0.0
    assert latest["mfi_state"] is None
    candles = bars([10.0, 11.0, 12.0] + [12.0] * 14 + [13.0])
    recovered = a.compute_indicators(candles)["volume"]
    assert recovered["mfi"] == 100.0
    assert recovered["mfi_state"] == "과매수"


def test_subunit_flow_matches_talib_zero_convention_without_a_trade_signal() -> None:
    prices = [float(i + 1) for i in range(15)]
    volume = [0.00001] * 15
    assert a.money_flow_index(prices, prices, prices, volume) == [0.0]
    assert a.compute_indicators(bars(prices, volume))["volume"]["mfi_state"] is None


@pytest.mark.parametrize("period", [0, -1, 1.5, True])
def test_mfi_rejects_invalid_period(period: Any) -> None:
    with pytest.raises(ValueError, match="period"):
        a.money_flow_index([1.0] * 15, [1.0] * 15, [1.0] * 15, [1.0] * 15, period)


def test_mfi_rejects_mismatched_arrays_instead_of_truncating() -> None:
    with pytest.raises(ValueError, match="length"):
        a.money_flow_index([1.0] * 15, [1.0] * 14, [1.0] * 15, [1.0] * 15)


@pytest.mark.parametrize(
    "invalid", [float("nan"), float("inf"), float("-inf"), True, 10**400]
)
def test_numeric_helpers_never_return_nonfinite_values(invalid: Any) -> None:
    assert a._f(invalid) is None
    assert a._r(invalid) is None


@pytest.mark.parametrize(
    "field", ["openPrice", "highPrice", "lowPrice", "closePrice", "volume"]
)
@pytest.mark.parametrize("invalid", ["NaN", "Infinity", "-inf", "1e309", True])
def test_raw_nonfinite_or_boolean_values_reject_entire_page(
    field: str, invalid: Any
) -> None:
    good = raw(bars([10.0])[0])
    bad = {**good, field: invalid}
    with pytest.raises(ValueError, match="finite"):
        a.parse_candles([good, bad])


@pytest.mark.parametrize(
    "compute", [a.compute_indicators, a.compute_vwap, a.session_context]
)
def test_direct_calculations_reject_nonfinite_normalized_input(compute: Any) -> None:
    data = bars([10.0] * 30)
    data[0]["volume"] = float("inf")
    with pytest.raises(ValueError, match="finite"):
        compute(data)


@pytest.mark.parametrize("writer", ["extend", "publish", "upsert", "replace"])
def test_invalid_cache_write_never_mutates_memory_or_sqlite(
    tmp_path: Path, writer: str
) -> None:
    with closing(a.CandleCache(db_path=str(tmp_path / "numeric.db"))) as cache:
        baseline = bars([10.0, 11.0])
        cache.extend_candles("AAPL", "1m", baseline)
        bad = [{**baseline[0], "close": float("inf")}]
        store = cache._store
        assert store is not None
        with pytest.raises(ValueError, match="finite"):
            if writer == "extend":
                cache.extend_candles("AAPL", "1m", bad)
            elif writer == "publish":
                cache.publish("AAPL", "1m", baseline, bad)
            elif writer == "upsert":
                store.upsert_candles("AAPL", "1m", bad, 1.0)
            else:
                store.replace_snapshot("AAPL", "1m", baseline, bad, 1.0)
        assert cache.get_candles("AAPL", "1m") == baseline
        assert store.load_candles("AAPL", "1m") == baseline


@pytest.mark.parametrize("invalid", [float("inf"), float("nan")])
async def test_legacy_invalid_sqlite_is_not_used_for_analysis(
    tmp_path: Path, invalid: float
) -> None:
    path = str(tmp_path / "legacy.db")
    baseline = bars([10.0, 11.0])
    with closing(a.CandleCache(db_path=path)) as old:
        old.extend_candles("AAPL", "1m", baseline)
    # Simulate an entry written by the old parser. SQLite stores float NaN as NULL.
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE candles SET close=?", (invalid,))
        connection.commit()
    fresh = bars([10.0, 11.0, 12.0])
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={
                "result": {"candles": [raw(c) for c in fresh], "nextBefore": None},
            },
        )
    )
    with closing(a.CandleCache(db_path=path)) as cache:
        async with httpx.AsyncClient(
            base_url="https://api.test", transport=transport
        ) as http:
            result = await a._fetch_candles_cached(http, "AAPL", "1m", 3, cache)
        assert result == fresh
        assert cache._store is None  # corrupt persistence is disabled, never trusted
        json.dumps(a.compute_indicators(result), allow_nan=False)


@pytest.mark.parametrize("tool_name", ["analyze_indicators", "intraday_vwap"])
async def test_mcp_rejects_bad_page_preserves_cache_then_recovers(
    tmp_path: Path, tool_name: str
) -> None:
    payload = [raw(c) for c in bars([10.0] * 30, [0.0] * 30)]
    good_latest = dict(payload[-1])
    payload[-1]["closePrice"] = "NaN"

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/candles"
        return httpx.Response(
            200, json={"result": {"candles": payload, "nextBefore": None}}
        )

    with closing(a.CandleCache(db_path=str(tmp_path / "mcp.db"))) as cache:
        baseline = bars([20.0, 21.0])
        cache.extend_candles(
            "005930", "1m" if tool_name == "intraday_vwap" else "1d", baseline
        )
        async with httpx.AsyncClient(
            base_url="https://api.test", transport=httpx.MockTransport(handle)
        ) as http:
            mcp = FastMCP("numeric-regressions")
            a.register_analytics(mcp, http, cache=cache)
            async with Client(mcp) as client:
                bad = await client.call_tool(
                    tool_name, {"symbol": "005930"}, raise_on_error=False
                )
                assert bad.is_error
                interval = "1m" if tool_name == "intraday_vwap" else "1d"
                assert cache.get_candles("005930", interval) == baseline
                assert cache._store is not None
                assert cache._store.load_candles("005930", interval) == baseline
                payload[-1] = good_latest
                recovered = await client.call_tool(tool_name, {"symbol": "005930"})
                assert not recovered.is_error
                json.dumps(recovered.data, allow_nan=False)
                if tool_name == "analyze_indicators":
                    assert recovered.data["volume"]["mfi"] == 0.0
                    assert recovered.data["volume"]["mfi_state"] is None


def test_missing_field_cannot_hide_a_nonfinite_value() -> None:
    candle = raw(bars([10.0])[0])
    candle.update({"openPrice": None, "closePrice": "NaN"})
    with pytest.raises(ValueError, match="finite"):
        a.parse_candles([candle])


@pytest.mark.parametrize("missing_open", [False, True])
def test_negative_volume_is_rejected_before_calculation_or_publication(
    tmp_path: Path,
    missing_open: bool,
) -> None:
    candle = bars([10.0], [-1.0])[0]
    row = raw(candle)
    if missing_open:
        row["openPrice"] = None
    with pytest.raises(ValueError, match="nonnegative"):
        a.parse_candles([row])
    with closing(a.CandleCache(db_path=str(tmp_path / "negative.db"))) as cache:
        with pytest.raises(ValueError, match="nonnegative"):
            cache.publish("AAPL", "1m", [], [candle])
        assert cache.get_candles("AAPL", "1m") == []
        assert cache._store is not None
        assert cache._store.load_candles("AAPL", "1m") == []


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), True])
def test_mfi_rejects_invalid_input_even_during_warmup(invalid: Any) -> None:
    with pytest.raises(ValueError, match="finite"):
        a.money_flow_index([10.0], [10.0], [invalid], [0.0])


def test_mfi_rejects_overflowing_money_flow() -> None:
    prices = [float(i + 1) for i in range(15)]
    with pytest.raises(ValueError, match="finite"):
        a.money_flow_index(prices, prices, prices, [1e308] * 15)


async def test_invalid_older_page_never_publishes_partial_snapshot(
    tmp_path: Path,
) -> None:
    data = bars([10.0] * 5)
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if "before" not in request.url.params:
            return httpx.Response(
                200,
                json={
                    "result": {
                        "candles": [raw(c) for c in data[2:]],
                        "nextBefore": "older",
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "result": {
                    "candles": [{**raw(data[0]), "volume": "Infinity"}],
                    "nextBefore": None,
                }
            },
        )

    with closing(a.CandleCache(db_path=str(tmp_path / "older.db"))) as cache:
        baseline = bars([20.0])
        cache.extend_candles("AAPL", "1m", baseline)
        async with httpx.AsyncClient(
            base_url="https://api.test", transport=httpx.MockTransport(handle)
        ) as http:
            with pytest.raises(a.ToolError, match="finite"):
                await a._fetch_candles_cached(http, "AAPL", "1m", 5, cache)
        assert calls == 2
        assert cache.get_candles("AAPL", "1m") == baseline
        assert cache._store is not None
        assert cache._store.load_candles("AAPL", "1m") == baseline


def test_microstructure_does_not_interpret_invalid_prices() -> None:
    result = a.summarize_microstructure(
        warnings=[],
        kr_detail=None,
        last_price="NaN",
        limits={"upperLimitPrice": "inf", "lowerLimitPrice": "1"},
        orderbook={"asks": [{"volume": "NaN"}], "bids": [{"volume": "Infinity"}]},
        trades=[{"price": "inf", "volume": "1", "timestamp": "t1"}],
        volume_ctx={"latest": None, "avg": None, "spike_ratio": None},
    )
    assert "near_upper" not in result["limit"]
    assert "near_lower" not in result["limit"]
    assert result["trade_flow"]["sample"] == 0
    json.dumps(result, allow_nan=False)
