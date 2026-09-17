"""Regression coverage for stale candles and wall-clock session identity."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from tossinvest_mcp import analytics as a


def bar(timestamp: str, price: float = 10.0) -> dict[str, Any]:
    return {
        "timestamp": timestamp,
        "open": price,
        "high": price,
        "low": price,
        "close": price,
        "volume": 1.0,
    }


def calendar() -> dict[str, Any]:
    result = {}
    for key, day in [
        ("previousBusinessDay", "15"),
        ("today", "16"),
        ("nextBusinessDay", "17"),
    ]:
        prefix = f"2026-09-{day}T"
        result[key] = {
            name: {
                "startTime": prefix + start + ":00-04:00",
                "endTime": prefix + end + ":00-04:00",
            }
            for name, start, end in [
                ("preMarket", "04:00", "09:30"),
                ("regularMarket", "09:30", "16:00"),
                ("afterMarket", "16:00", "20:00"),
            ]
        }
    return result


@pytest.mark.parametrize("tool_name", ["analyze_indicators", "intraday_vwap"])
@pytest.mark.parametrize(
    ("now", "latest", "requested", "selected", "active", "progress", "count"),
    [
        (
            "2026-09-16T12:00:00-04:00",
            "2026-09-16T09:29:00-04:00",
            "auto",
            "preMarket",
            "regularMarket",
            False,
            1,
        ),
        (
            "2026-09-16T15:59:30-04:00",
            "2026-09-16T16:00:00-04:00",
            "auto",
            "regularMarket",
            "regularMarket",
            True,
            1,
        ),
        (
            "2026-09-16T16:00:01-04:00",
            "2026-09-16T16:00:00-04:00",
            "auto",
            "regularMarket",
            "afterMarket",
            False,
            1,
        ),
        (
            "2026-09-16T20:10:00-04:00",
            "2026-09-16T19:30:00-04:00",
            "auto",
            "afterMarket",
            None,
            False,
            1,
        ),
        (
            "2026-09-16T17:00:00-04:00",
            "2026-09-15T19:59:00-04:00",
            "auto",
            "afterMarket",
            "afterMarket",
            False,
            1,
        ),
        (
            "2026-09-16T16:00:01-04:00",
            "2026-09-15T19:59:00-04:00",
            "after",
            "afterMarket",
            "afterMarket",
            True,
            0,
        ),
        (
            "2026-09-16T12:00:00-04:00",
            "2026-09-16T09:29:00-04:00",
            "regular",
            "regularMarket",
            "regularMarket",
            True,
            0,
        ),
    ],
)
async def test_session_clock_through_mcp(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    now: str,
    latest: str,
    requested: str,
    selected: str,
    active: str | None,
    progress: bool,
    count: int,
) -> None:
    epoch = datetime.fromisoformat(now).timestamp()
    monkeypatch.setattr(a.time, "time", lambda: epoch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/market-calendar/US":
            return httpx.Response(200, json={"result": calendar()})
        assert request.url.path == "/api/v1/candles"
        return httpx.Response(
            200,
            json={
                "result": {
                    "candles": [
                        {
                            "timestamp": latest,
                            "openPrice": "10",
                            "highPrice": "10",
                            "lowPrice": "10",
                            "closePrice": "10",
                            "volume": "1",
                        }
                    ],
                    "nextBefore": None,
                }
            },
        )

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handler)
    ) as http:
        mcp = FastMCP("session-regressions")
        a.register_analytics(mcp, http)
        arguments: dict[str, Any] = {"symbol": "AAPL", "session": requested}
        if tool_name == "analyze_indicators":
            arguments["interval"] = "1m"
        async with Client(mcp) as client:
            response = await client.call_tool(tool_name, arguments)
    result = response.data
    summary = result["session"] if tool_name == "analyze_indicators" else result
    assert result["active_session"] == active
    assert summary["name"] == selected
    assert summary["in_progress"] is progress
    assert summary["bars_in_session"] == count
    if count == 0:
        assert summary["session_start"] is None


@pytest.mark.parametrize("minutes", [20, 30, 31, 600, 1051])
def test_sparse_minute_gaps_do_not_use_overnight_as_sampling_interval(
    minutes: int,
) -> None:
    first = datetime.fromisoformat("2026-09-15T15:30:00+09:00")
    candles = [
        bar(first.isoformat(), 100.0),
        bar((first + timedelta(minutes=minutes)).isoformat()),
    ]
    context = a.session_context(candles)
    assert context is not None
    assert context["bars_in_session"] == (1 if minutes > 30 else 2)
    assert context["session_high"] == (10.0 if minutes > 30 else 100.0)


@pytest.mark.parametrize("count", [0, 1])
def test_sparse_zero_or_one_bar_unchanged(count: int) -> None:
    candles = [bar("2026-09-16T09:01:00+09:00")][:count]
    assert a._session_bars(candles) == candles


@pytest.mark.parametrize("tool_name", ["analyze_indicators", "intraday_vwap"])
@pytest.mark.parametrize(
    "mode", ["http-error", "missing-window", "malformed", "kr", "ambiguous"]
)
@pytest.mark.parametrize("requested", ["after", "auto"])
async def test_unresolved_sessions_never_silently_replace_explicit_selection(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    mode: str,
    requested: str,
) -> None:
    now = datetime.fromisoformat("2026-09-16T17:00:00-04:00").timestamp()
    monkeypatch.setattr(a.time, "time", lambda: now)
    symbol = "005930" if mode == "kr" else "0101N0" if mode == "ambiguous" else "AAPL"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/stocks":
            return httpx.Response(
                200, json={"result": [{"symbol": symbol, "currency": "KRW"}]}
            )
        if request.url.path == "/api/v1/market-calendar/US":
            if mode == "http-error":
                return httpx.Response(503, json={"error": {"message": "unavailable"}})
            data: dict[str, Any] = {}
            if mode == "malformed":
                data = {
                    "today": {
                        "afterMarket": {"startTime": "invalid", "endTime": "invalid"}
                    }
                }
            return httpx.Response(200, json={"result": data})
        assert request.url.path == "/api/v1/candles"
        # These are premarket bars, never an acceptable replacement for 'after'.
        return httpx.Response(
            200,
            json={
                "result": {
                    "candles": [
                        {
                            "timestamp": "2026-09-16T09:21:00-04:00",
                            "openPrice": "10",
                            "highPrice": "10",
                            "lowPrice": "10",
                            "closePrice": "10",
                            "volume": "1",
                        }
                    ],
                    "nextBefore": None,
                }
            },
        )

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handler)
    ) as http:
        mcp = FastMCP("session-resolution")
        a.register_analytics(mcp, http)
        arguments: dict[str, Any] = {"symbol": symbol, "session": requested}
        if tool_name == "analyze_indicators":
            arguments["interval"] = "1m"
        async with Client(mcp) as client:
            if requested != "auto":
                with pytest.raises(ToolError, match="세션"):
                    await client.call_tool(tool_name, arguments)
            else:
                response = await client.call_tool(tool_name, arguments)
                result = response.data
                summary = (
                    result["session"] if tool_name == "analyze_indicators" else result
                )
                assert result["session_resolution"] == "gap_heuristic"
                assert summary["name"] is None
                assert summary["in_progress"] is None
                assert summary["bars_in_session"] == 1


@pytest.mark.parametrize("tool_name", ["analyze_indicators", "intraday_vwap"])
@pytest.mark.parametrize("requested", ["after", "auto"])
async def test_empty_candles_distinguish_known_session_from_no_data(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    requested: str,
) -> None:
    now = datetime.fromisoformat("2026-09-16T17:00:00-04:00").timestamp()
    monkeypatch.setattr(a.time, "time", lambda: now)

    def handler(request: httpx.Request) -> httpx.Response:
        result = (
            calendar()
            if "market-calendar" in request.url.path
            else {"candles": [], "nextBefore": None}
        )
        return httpx.Response(200, json={"result": result})

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handler)
    ) as http:
        mcp = FastMCP("empty-session")
        a.register_analytics(mcp, http)
        arguments: dict[str, Any] = {"symbol": "AAPL", "session": requested}
        if tool_name == "analyze_indicators":
            arguments["interval"] = "1m"
        async with Client(mcp) as client:
            response = await client.call_tool(tool_name, arguments)
    result = response.data
    summary = result["session"] if tool_name == "analyze_indicators" else result
    assert summary["bars_in_session"] == 0
    assert result["session_resolution"] == (
        "calendar" if requested == "after" else "no_data"
    )
    assert summary["name"] == ("afterMarket" if requested == "after" else None)
