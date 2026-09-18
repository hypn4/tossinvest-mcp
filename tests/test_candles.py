"""Behavioral tests for candles."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastmcp import Client, FastMCP

from tests.factories import bar_series as bars
from tests.factories import candle, raw, seed_cache
from tossinvest_mcp import analytics as a
from tossinvest_mcp import candle_cache, candles, indicators, sessions
from tossinvest_mcp.candle_cache import CandleCache
from tossinvest_mcp.candles import _normalize_candles


@pytest.mark.parametrize(
    "invalid", [float("nan"), float("inf"), float("-inf"), True, 10**400]
)
def test_numeric_helpers_never_return_nonfinite_values(invalid: Any) -> None:
    assert candles._f(invalid) is None
    assert candles._r(invalid) is None


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        *[
            (field, "NaN")
            for field in ("openPrice", "highPrice", "lowPrice", "closePrice", "volume")
        ],
        *[("closePrice", value) for value in ("Infinity", "-inf", "1e309", True)],
    ],
)
def test_raw_nonfinite_or_boolean_values_reject_entire_page(
    field: str, invalid: Any
) -> None:
    good = raw(bars([10.0])[0])
    bad = {**good, field: invalid}
    with pytest.raises(ValueError, match="finite"):
        candles.parse_candles([good, bad])


@pytest.mark.parametrize(
    "compute",
    [indicators.compute_indicators, indicators.compute_vwap, sessions.session_context],
)
def test_direct_calculations_reject_nonfinite_normalized_input(compute: Any) -> None:
    data = bars([10.0] * 30)
    data[0]["volume"] = float("inf")
    with pytest.raises(ValueError, match="finite"):
        compute(data)


@pytest.mark.parametrize("writer", ["publish", "replace"])
async def test_invalid_cache_write_never_mutates_memory_or_sqlite(
    tmp_path: Path, writer: str
) -> None:
    with closing(
        candle_cache.CandleCache(db_path=str(tmp_path / "numeric.db"))
    ) as cache:
        baseline = bars([10.0, 11.0])
        (await seed_cache(cache, "AAPL", "1m", baseline))
        bad = [{**baseline[0], "close": float("inf")}]
        store = cache._store
        assert store is not None
        with pytest.raises(ValueError, match="finite"):
            if writer == "publish":
                (await cache.publish("AAPL", "1m", baseline, bad))
            else:
                store.replace_snapshot("AAPL", "1m", baseline, bad, 1.0)
        assert (await cache.snapshot("AAPL", "1m")) == baseline
        assert store.load_candles("AAPL", "1m") == baseline


@pytest.mark.parametrize("invalid", [float("inf"), float("nan")])
async def test_legacy_invalid_sqlite_is_not_used_for_analysis(
    tmp_path: Path, invalid: float
) -> None:
    path = str(tmp_path / "legacy.db")
    baseline = bars([10.0, 11.0])
    with closing(candle_cache.CandleCache(db_path=path)) as old:
        (await seed_cache(old, "AAPL", "1m", baseline))
    # Simulate an entry written by the old parser. SQLite stores float NaN as NULL.
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE candles SET close=?", (invalid,))
        connection.commit()
    fresh = bars([10.0, 11.0, 12.0])
    transport = httpx2.MockTransport(
        lambda request: httpx2.Response(
            200,
            json={
                "result": {"candles": [raw(c) for c in fresh], "nextBefore": None},
            },
        )
    )
    with closing(candle_cache.CandleCache(db_path=path)) as cache:
        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=transport
        ) as http:
            result = await a._fetch_candles(http, "AAPL", "1m", 3, cache)
        assert result == fresh
        assert cache._store is None  # corrupt persistence is disabled, never trusted
        json.dumps(indicators.compute_indicators(result), allow_nan=False)


@pytest.mark.parametrize("tool_name", ["analyze_indicators", "intraday_vwap"])
async def test_mcp_rejects_bad_page_preserves_cache_then_recovers(
    tmp_path: Path, tool_name: str
) -> None:
    payload = [raw(c) for c in bars([10.0] * 30, [0.0] * 30)]
    good_latest = dict(payload[-1])
    payload[-1]["closePrice"] = "NaN"

    def handle(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/api/v1/candles"
        return httpx2.Response(
            200, json={"result": {"candles": payload, "nextBefore": None}}
        )

    with closing(candle_cache.CandleCache(db_path=str(tmp_path / "mcp.db"))) as cache:
        baseline = bars([20.0, 21.0])
        (
            await seed_cache(
                cache,
                "005930",
                "1m" if tool_name == "intraday_vwap" else "1d",
                baseline,
            )
        )
        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handle)
        ) as http:
            mcp = FastMCP("numeric-regressions")
            a.register_analytics(mcp, http, cache=cache)
            async with Client(mcp) as client:
                bad = await client.call_tool(
                    tool_name, {"symbol": "005930"}, raise_on_error=False
                )
                assert bad.is_error
                interval = "1m" if tool_name == "intraday_vwap" else "1d"
                assert (await cache.snapshot("005930", interval)) == baseline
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
        candles.parse_candles([candle])


@pytest.mark.parametrize("missing_open", [False, True])
async def test_negative_volume_is_rejected_before_calculation_or_publication(
    tmp_path: Path,
    missing_open: bool,
) -> None:
    candle = bars([10.0], [-1.0])[0]
    row = raw(candle)
    if missing_open:
        row["openPrice"] = None
    with pytest.raises(ValueError, match="nonnegative"):
        candles.parse_candles([row])
    with closing(
        candle_cache.CandleCache(db_path=str(tmp_path / "negative.db"))
    ) as cache:
        with pytest.raises(ValueError, match="nonnegative"):
            (await cache.publish("AAPL", "1m", [], [candle]))
        assert (await cache.snapshot("AAPL", "1m")) == []
        assert cache._store is not None
        assert cache._store.load_candles("AAPL", "1m") == []


async def test_invalid_older_page_never_publishes_partial_snapshot(
    tmp_path: Path,
) -> None:
    data = bars([10.0] * 5)
    calls = 0

    def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if "before" not in request.url.params:
            return httpx2.Response(
                200,
                json={
                    "result": {
                        "candles": [raw(c) for c in data[2:]],
                        "nextBefore": "older",
                    }
                },
            )
        return httpx2.Response(
            200,
            json={
                "result": {
                    "candles": [{**raw(data[0]), "volume": "Infinity"}],
                    "nextBefore": None,
                }
            },
        )

    with closing(candle_cache.CandleCache(db_path=str(tmp_path / "older.db"))) as cache:
        baseline = bars([20.0])
        (await seed_cache(cache, "AAPL", "1m", baseline))
        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handle)
        ) as http:
            with pytest.raises(a.ToolError, match="finite"):
                await a._fetch_candles(http, "AAPL", "1m", 5, cache)
        assert calls == 2
        assert (await cache.snapshot("AAPL", "1m")) == baseline
        assert cache._store is not None
        assert cache._store.load_candles("AAPL", "1m") == baseline


def test_microstructure_does_not_interpret_invalid_prices() -> None:
    result = indicators.summarize_microstructure(
        warnings=[],
        kr_detail=None,
        last_price="NaN",
        limits={"upperLimitPrice": "inf", "lowerLimitPrice": "1"},
        orderbook={"asks": [{"volume": "NaN"}], "bids": [{"volume": "Infinity"}]},
        trades=[{"price": "inf", "volume": "1", "timestamp": "t1"}],
        volume_ctx={"latest": None, "avg": None, "spike_ratio": None},
    )
    # Unusable proximity is explicit null; valid independent evidence survives.
    assert result["limit"]["near_upper"] is None
    assert result["limit"]["near_lower"] is None
    assert result["limit"]["upper_limit_price"] is None
    assert result["limit"]["lower_limit_price"] == 1.0
    assert result["trade_flow"]["sample"] == 0
    json.dumps(result, allow_nan=False)


async def test_validated_candles_are_immutable_and_cache_snapshots_are_isolated() -> (
    None
):
    original = [candle("2026-09-16T13:31:00Z")]
    with closing(CandleCache()) as cache:
        await cache.publish("AAPL", "1m", [], original)
        original[0]["close"] = 999.0
        snapshot = await cache.snapshot("AAPL", "1m")
        assert snapshot[0].close == 10.0
        assert _normalize_candles(snapshot)[0] is snapshot[0]
        assert snapshot[0].instant == "2026-09-16T13:31:00.000000Z"
        with pytest.raises(FrozenInstanceError):
            # ruff: ignore[B010] -- Exercise forbidden mutation at runtime without a static typing error.
            setattr(snapshot[0], "close", 999.0)
        assert dict(snapshot[0]) == candle("2026-09-16T13:31:00Z")
        with pytest.raises(KeyError):
            snapshot[0]["invalid"]
        snapshot.clear()
        assert len(await cache.snapshot("AAPL", "1m")) == 1
