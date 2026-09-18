"""Test session policy once, then verify both MCP adapters preserve its contract."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import httpx2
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


def mock_http(latest: str | None, mode: str = "valid") -> httpx2.AsyncClient:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/v1/stocks":
            return httpx2.Response(
                200, json={"result": [{"symbol": "0101N0", "currency": "KRW"}]}
            )
        if request.url.path == "/api/v1/market-calendar/US":
            if mode == "http-error":
                return httpx2.Response(503, json={"error": {"message": "unavailable"}})
            data = calendar() if mode == "valid" else {}
            if mode == "malformed":
                data = {
                    "today": {
                        "afterMarket": {"startTime": "invalid", "endTime": "invalid"}
                    }
                }
            return httpx2.Response(200, json={"result": data})
        assert request.url.path == "/api/v1/candles"
        return httpx2.Response(
            200,
            json={
                "result": {
                    "candles": [raw(candle(latest))] if latest is not None else [],
                    "nextBefore": None,
                }
            },
        )

    return httpx2.AsyncClient(
        base_url="https://api.test", transport=httpx2.MockTransport(handler)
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


@pytest.mark.parametrize("bad_end", [None, "invalid", "partial-today"])
async def test_mcp_refreshes_unusable_cached_calendar_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_end: str | None,
) -> None:
    from contextlib import closing

    now = datetime.fromisoformat("2026-09-16T12:00:00-04:00").timestamp()
    monkeypatch.setattr(a.time, "time", lambda: now)
    stored = {"today": {}}
    if bad_end == "partial-today":
        # Yesterday remains usable, but must not hide a corrupt present session.
        stored = calendar()
        stored["today"]["regularMarket"]["endTime"] = None
    elif bad_end is not None:
        stored = {
            "today": {
                "regularMarket": {
                    "startTime": "2026-09-16T09:30:00-04:00",
                    "endTime": bad_end,
                }
            }
        }
    calls: list[str] = []
    latest = [raw(candle(f"2026-09-16T{at}:00-04:00")) for at in ("11:59", "12:00")]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/v1/market-calendar/US":
            calls.append(request.url.path)
            return httpx2.Response(200, json={"result": calendar()})
        assert request.url.path == "/api/v1/candles"
        return httpx2.Response(
            200, json={"result": {"candles": latest, "nextBefore": None}}
        )

    with closing(CandleCache(db_path=str(tmp_path / "calendar.db"))) as cache:
        await cache.set_calendar("US", stored, now=now)
        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handler)
        ) as http:
            mcp = FastMCP("calendar-recovery")
            a.register_analytics(mcp, http, cache=cache)
            async with Client(mcp) as client:
                for _ in range(2):
                    result = await client.call_tool(
                        "intraday_vwap", {"symbol": "AAPL", "session": "regular"}
                    )
                    assert not result.is_error
                    assert result.data["name"] == "regularMarket"
                    assert result.data["session_resolution"] == "calendar"
                    assert result.data["bars_in_session"] == 2
                    assert result.data["in_progress"] is True
        assert len(calls) == 1
        assert await cache.get_calendar("US", now=now) == calendar()
        assert cache._store is not None
        assert cache._store.load_calendar("US") == (calendar(), now)


async def test_failed_calendar_refresh_is_bounded_and_preserves_session_policy() -> (
    None
):
    from contextlib import closing

    now = datetime.fromisoformat("2026-09-16T12:00:00-04:00").timestamp()
    calls = 0
    healthy = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        assert request.url.path == "/api/v1/market-calendar/US"
        return (
            httpx2.Response(200, json={"result": calendar()})
            if healthy
            else httpx2.Response(503)
        )

    with closing(CandleCache()) as cache:
        partial = calendar()
        del partial["today"]["regularMarket"]["endTime"]
        await cache.set_calendar("US", partial, now=now)
        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handler)
        ) as http:
            bars = [candle("2026-09-16T12:00:00-04:00")]
            with pytest.raises(ToolError, match="세션"):
                await a._session_anchor(http, "AAPL", bars, "regular", cache, now=now)
            assert calls == 1
            assert await a._session_anchor(
                http, "AAPL", bars, "auto", cache, now=now
            ) == (None, None, None, None)
            assert calls == 2
            healthy = True
            resolved = await a._session_anchor(
                http, "AAPL", bars, "regular", cache, now=now
            )
            assert resolved[2] == "regularMarket"
            assert calls == 3
