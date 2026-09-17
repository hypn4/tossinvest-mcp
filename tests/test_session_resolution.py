"""Test session policy once, then verify both MCP adapters preserve its contract."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from tests.factories import candle, raw
from tossinvest_mcp import analytics as a
from tossinvest_mcp.candle_cache import CandleCache
from tossinvest_mcp.sessions import session_context


def calendar() -> dict[str, Any]:
    return {
        key: {
            name: {
                "startTime": f"2026-09-{day}T{start}:00-04:00",
                "endTime": f"2026-09-{day}T{end}:00-04:00",
            }
            for name, start, end in [
                ("preMarket", "04:00", "09:30"),
                ("regularMarket", "09:30", "16:00"),
                ("afterMarket", "16:00", "20:00"),
            ]
        }
        for key, day in [
            ("previousBusinessDay", "15"),
            ("today", "16"),
            ("nextBusinessDay", "17"),
        ]
    }


def mock_http(latest: str | None, mode: str = "valid") -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/stocks":
            return httpx.Response(
                200, json={"result": [{"symbol": "0101N0", "currency": "KRW"}]}
            )
        if request.url.path == "/api/v1/market-calendar/US":
            if mode == "http-error":
                return httpx.Response(503, json={"error": {"message": "unavailable"}})
            data = calendar() if mode == "valid" else {}
            if mode == "malformed":
                data = {
                    "today": {
                        "afterMarket": {"startTime": "invalid", "endTime": "invalid"}
                    }
                }
            return httpx.Response(200, json={"result": data})
        assert request.url.path == "/api/v1/candles"
        return httpx.Response(
            200,
            json={
                "result": {
                    "candles": [raw(candle(latest))] if latest is not None else [],
                    "nextBefore": None,
                }
            },
        )

    return httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handler)
    )


@pytest.mark.parametrize(
    ("now", "latest", "requested", "name", "active", "progress", "count"),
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
async def test_shared_session_clock_policy(
    monkeypatch: pytest.MonkeyPatch,
    now: str,
    latest: str,
    requested: str,
    name: str,
    active: str | None,
    progress: bool,
    count: int,
) -> None:
    epoch = datetime.fromisoformat(now).timestamp()
    monkeypatch.setattr(a.time, "time", lambda: epoch)
    async with mock_http(latest) as http:
        candles, selected = await a._intraday_context(
            http, "AAPL", requested, CandleCache()
        )
    assert selected.name == name
    assert selected.active == active
    assert selected.in_progress is progress
    assert selected.metadata(bool(candles))["session_resolution"] == "calendar"
    summary = session_context(candles, selected.start, selected.end)
    assert (summary["bars_in_session"] if summary else 0) == count


@pytest.mark.parametrize(
    "mode", ["http-error", "missing-window", "malformed", "kr", "ambiguous"]
)
@pytest.mark.parametrize("requested", ["after", "auto"])
async def test_unresolved_policy_never_replaces_explicit_selection(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    requested: str,
) -> None:
    now = datetime.fromisoformat("2026-09-16T17:00:00-04:00").timestamp()
    monkeypatch.setattr(a.time, "time", lambda: now)
    symbol = "005930" if mode == "kr" else "0101N0" if mode == "ambiguous" else "AAPL"
    async with mock_http("2026-09-16T09:21:00-04:00", mode) as http:
        if requested != "auto":
            with pytest.raises(ToolError, match="세션"):
                await a._intraday_context(http, symbol, requested, CandleCache())
        else:
            candles, selected = await a._intraday_context(
                http, symbol, requested, CandleCache()
            )
            assert selected.name is None
            assert selected.in_progress is None
            assert (
                selected.metadata(bool(candles))["session_resolution"]
                == "gap_heuristic"
            )
            assert len(candles) == 1


@pytest.mark.parametrize("tool_name", ["analyze_indicators", "intraday_vwap"])
@pytest.mark.parametrize(
    ("requested", "mode", "latest", "resolution", "name", "progress", "count"),
    [
        (
            "auto",
            "valid",
            "2026-09-16T16:00:00-04:00",
            "calendar",
            "regularMarket",
            False,
            1,
        ),
        ("after", "valid", None, "calendar", "afterMarket", True, 0),
        ("auto", "valid", None, "no_data", None, None, 0),
        ("after", "http-error", "2026-09-16T09:21:00-04:00", None, None, None, None),
        (
            "auto",
            "http-error",
            "2026-09-16T09:21:00-04:00",
            "gap_heuristic",
            None,
            None,
            1,
        ),
    ],
)
async def test_both_mcp_adapters_preserve_shared_policy(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    requested: str,
    mode: str,
    latest: str | None,
    resolution: str | None,
    name: str | None,
    progress: bool | None,
    count: int | None,
) -> None:
    now = datetime.fromisoformat("2026-09-16T17:00:00-04:00").timestamp()
    monkeypatch.setattr(a.time, "time", lambda: now)
    async with mock_http(latest, mode) as http:
        mcp = FastMCP("session-contract")
        a.register_analytics(mcp, http)
        arguments = {"symbol": "AAPL", "session": requested}
        if tool_name == "analyze_indicators":
            arguments["interval"] = "1m"
        async with Client(mcp) as client:
            if count is None:
                with pytest.raises(ToolError, match="세션"):
                    await client.call_tool(tool_name, arguments)
                return
            response = await client.call_tool(tool_name, arguments)
    result = response.data
    summary = result["session"] if tool_name == "analyze_indicators" else result
    assert result["requested_session"] == requested
    assert result["session_resolution"] == resolution
    assert summary["name"] == name
    assert summary["in_progress"] is progress
    assert summary["bars_in_session"] == count
    if count == 0:
        assert summary["session_start"] is None
