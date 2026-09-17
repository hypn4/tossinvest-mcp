"""A zero reference price is data, but cannot define a percentage return."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastmcp import Client, FastMCP

from tossinvest_mcp import analytics as a


def candles(prices: list[float]):
    start = datetime(2026, 9, 1, tzinfo=timezone.utc)
    return [
        {
            "timestamp": (start + timedelta(days=i)).isoformat(),
            "open": p,
            "high": p,
            "low": p,
            "close": p,
            "volume": 1.0,
        }
        for i, p in enumerate(prices)
    ]


@pytest.mark.parametrize(
    "prices", [[0.0, 10.0], [0.0, 0.0], [0.0] * 60, [0.0, 10.0, 20.0]]
)
def test_zero_reference_returns_null_and_reason_not_exception(
    prices: list[float],
) -> None:
    result = a.compute_indicators(candles(prices))
    change = result["change"]
    assert change["pct_period"] is None
    assert change["pct_period_note"]
    if prices[-2] == 0:
        assert change["pct_1bar"] is None
        assert change["pct_1bar_note"]
    else:
        assert change["pct_1bar"] == 100.0
        assert change["pct_1bar_note"] is None
    assert result["bars"] == len(prices)
    assert result["latest"]["close"] == prices[-1]
    json.dumps(result, allow_nan=False)


def test_zero_latest_with_positive_reference_is_minus_one_hundred_percent() -> None:
    change = a.compute_indicators(candles([10.0, 0.0]))["change"]
    assert change["pct_1bar"] == change["pct_period"] == -100.0
    assert change["pct_1bar_note"] is None
    assert change["pct_period_note"] is None


async def test_zero_price_survives_mcp_and_sqlite_round_trip(tmp_path: Path) -> None:
    data = candles([0.0, 10.0])
    payload = [
        {
            "timestamp": c["timestamp"],
            "volume": "1",
            **{f"{k}Price": str(c[k]) for k in ("open", "high", "low", "close")},
        }
        for c in data
    ]
    path = str(tmp_path / "zero.db")
    with closing(a.CandleCache(db_path=path)) as cache:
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
    with closing(a.CandleCache(db_path=path)) as restored:
        assert restored.get_candles("005930", "1d") == [data[0]]
