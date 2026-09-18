"""Behavioral tests for intraday tools."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx2
import pytest

from tests.factories import candle as make_candle
from tossinvest_mcp.candle_cache import CandleCache

_CAL4 = {
    "previousBusinessDay": {
        "dayMarket": {
            "startTime": "2026-06-02T09:00:00+09:00",
            "endTime": "2026-06-02T17:00:00+09:00",
        },
        "preMarket": {
            "startTime": "2026-06-02T17:00:00+09:00",
            "endTime": "2026-06-02T22:30:00+09:00",
        },
        "regularMarket": {
            "startTime": "2026-06-02T22:30:00+09:00",
            "endTime": "2026-06-03T05:00:00+09:00",
        },
        "afterMarket": {
            "startTime": "2026-06-03T05:00:00+09:00",
            "endTime": "2026-06-03T08:50:00+09:00",
        },
    },
    "today": {
        "dayMarket": {
            "startTime": "2026-06-03T09:00:00+09:00",
            "endTime": "2026-06-03T17:00:00+09:00",
        },
        "preMarket": {
            "startTime": "2026-06-03T17:00:00+09:00",
            "endTime": "2026-06-03T22:30:00+09:00",
        },
        "regularMarket": {
            "startTime": "2026-06-03T22:30:00+09:00",
            "endTime": "2026-06-04T05:00:00+09:00",
        },
        "afterMarket": None,
    },
    "nextBusinessDay": {},
}


def _bar(ts: str, high: float = 1.0, low: float = 1.0) -> dict[str, Any]:
    return make_candle(ts, 1.0, 1.0, high=high, low=low)


@pytest.fixture
def session_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Calendar fixtures describe June 3, not the machine's current date."""
    epoch = datetime.fromisoformat("2026-06-03T10:04:00+09:00").timestamp()
    monkeypatch.setattr("tossinvest_mcp.analytics.time.time", lambda: epoch)


async def test_analyze_indicators_1m_session_fields(session_clock: None) -> None:
    from fastmcp import Client

    from tossinvest_mcp.server import build_server

    def handler(req: httpx2.Request) -> httpx2.Response:
        if "market-calendar" in req.url.path:
            return httpx2.Response(200, json={"result": _CAL4})
        bars = [
            # 전일 정규장 [22:30,05:00) 안의 봉 5개 (06-02 23:0x)
            {
                "timestamp": f"2026-06-02T23:0{i}:00+09:00",
                "openPrice": "10",
                "highPrice": "11",
                "lowPrice": "9",
                "closePrice": "10",
                "volume": "100",
            }
            for i in range(5)
        ] + [
            # 당일 데이마켓 [09:00,17:00) 안의 봉 5개 (06-03 10:0x) → ref(최신)=10:04 → 데이마켓 활성
            {
                "timestamp": f"2026-06-03T10:0{i}:00+09:00",
                "openPrice": "10",
                "highPrice": "12",
                "lowPrice": "9",
                "closePrice": "10",
                "volume": "100",
            }
            for i in range(5)
        ]
        return httpx2.Response(
            200, json={"result": {"candles": bars, "nextBefore": None}}
        )

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    mcp = build_server(client=client)
    try:
        async with Client(mcp) as c:
            r = await c.call_tool(
                "analyze_indicators",
                {"symbol": "AAPL", "interval": "1m", "session": "regular"},
            )
            d = r.data
    finally:
        await client.aclose()
    assert d["requested_session"] == "regular"
    assert d["active_session"] == "dayMarket"  # 고정한 현재 시각 10:04 → 데이마켓
    assert d["session"]["name"] == "regularMarket"  # 선택 regular → 전일 정규장
    assert d["session"]["bars_in_session"] == 5  # 23:0x 정규장 봉 5개
    assert d["session"]["in_progress"] is False  # 선택(regular) != 활성(day)
    assert "trend" in d and "momentum" in d  # 지표부는 롤링 그대로


async def test_intraday_vwap_session_param_anchors(session_clock: None) -> None:
    from fastmcp import Client

    from tossinvest_mcp.server import build_server

    def handler(req: httpx2.Request) -> httpx2.Response:
        if "market-calendar" in req.url.path:
            return httpx2.Response(200, json={"result": _CAL4})
        bars = [
            {
                "timestamp": f"2026-06-03T10:{i:02d}:00+09:00",
                "openPrice": "10",
                "highPrice": "11",
                "lowPrice": "9",
                "closePrice": "10",
                "volume": "100",
            }
            for i in range(5)
        ]
        return httpx2.Response(
            200, json={"result": {"candles": bars, "nextBefore": None}}
        )

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    mcp = build_server(client=client)
    try:
        async with Client(mcp) as c:
            r = await c.call_tool("intraday_vwap", {"symbol": "AAPL", "session": "day"})
            d = r.data
    finally:
        await client.aclose()
    assert d["requested_session"] == "day"
    assert d["active_session"] == "dayMarket"
    assert d["name"] == "dayMarket"
    assert d["in_progress"] is True  # day 선택 = 현재 활성
    assert d["bars_in_session"] == 5  # 10:00~10:04 5봉 모두 데이마켓 [09:00,17:00)


async def test_intraday_vwap_kr_falls_back() -> None:
    from fastmcp import Client

    from tossinvest_mcp.server import build_server

    def handler(req: httpx2.Request) -> httpx2.Response:
        if "market-calendar" in req.url.path:
            raise AssertionError("KR 은 캘린더 호출 안 함")
        bars = [
            {
                "timestamp": f"2026-06-03T10:{i:02d}:00+09:00",
                "openPrice": "10",
                "highPrice": "11",
                "lowPrice": "9",
                "closePrice": "10",
                "volume": "100",
            }
            for i in range(5)
        ]
        return httpx2.Response(
            200, json={"result": {"candles": bars, "nextBefore": None}}
        )

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    mcp = build_server(client=client)
    try:
        async with Client(mcp) as c:
            r = await c.call_tool(
                "intraday_vwap", {"symbol": "005930", "session": "auto"}
            )
            d = r.data
    finally:
        await client.aclose()
    assert d["active_session"] is None
    assert d["name"] is None
    assert d["in_progress"] is None


async def test_analyze_indicators_1m_empty_selected_session_consistent_shape(
    session_clock: None,
) -> None:
    from fastmcp import Client

    from tossinvest_mcp.server import build_server

    def handler(req: httpx2.Request) -> httpx2.Response:
        if "market-calendar" in req.url.path:
            return httpx2.Response(200, json={"result": _CAL4})
        # 데이마켓 봉만 → session="regular" 윈도엔 봉 0개
        bars = [
            {
                "timestamp": f"2026-06-03T10:{i:02d}:00+09:00",
                "openPrice": "10",
                "highPrice": "11",
                "lowPrice": "9",
                "closePrice": "10",
                "volume": "100",
            }
            for i in range(5)
        ]
        return httpx2.Response(
            200, json={"result": {"candles": bars, "nextBefore": None}}
        )

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    mcp = build_server(client=client)
    try:
        async with Client(mcp) as c:
            r = await c.call_tool(
                "analyze_indicators",
                {"symbol": "AAPL", "interval": "1m", "session": "regular"},
            )
            d = r.data
    finally:
        await client.aclose()
    # 윈도에 봉이 없어도 session 블록 키가 일관되어야 한다(7키)
    assert d["session"] == {
        "name": "regularMarket",
        "session_start": None,
        "bars_in_session": 0,
        "session_high": None,
        "session_low": None,
        "session_complete": False,
        "in_progress": False,
    }


async def test_session_anchor_kr_returns_none() -> None:
    from tossinvest_mcp.analytics import _session_anchor

    def handler(req: httpx2.Request) -> httpx2.Response:
        raise AssertionError("KR 은 캘린더를 호출하지 않아야 한다")

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    try:
        out = await _session_anchor(
            client, "005930", [_bar("2026-06-03T10:00:00+09:00")], "auto"
        )
    finally:
        await client.aclose()
    assert out == (None, None, None, None)


async def test_session_anchor_us_resolves_and_caches() -> None:
    from tossinvest_mcp.analytics import _session_anchor

    cal_calls = {"n": 0}

    def handler(req: httpx2.Request) -> httpx2.Response:
        cal_calls["n"] += 1
        return httpx2.Response(200, json={"result": _CAL4})

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    cache = CandleCache()
    candles = [_bar("2026-06-03T03:50:00+09:00")]  # 전일 정규장(22:30~05:00) 안
    try:
        now = datetime.fromisoformat("2026-06-03T03:50:00+09:00").timestamp()
        a = await _session_anchor(client, "AAPL", candles, "regular", cache, now=now)
        b = await _session_anchor(client, "AAPL", candles, "regular", cache, now=now)
    finally:
        await client.aclose()
    assert a == b
    assert a == (
        "2026-06-02T22:30:00+09:00",  # start
        "2026-06-03T05:00:00+09:00",  # end
        "regularMarket",  # name
        "regularMarket",  # active(03:50 은 전일 정규장 안)
    )
    assert cal_calls["n"] == 1  # 2번째는 캐시


async def test_session_anchor_calendar_failure_falls_back() -> None:
    from tossinvest_mcp.analytics import _session_anchor

    def handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, json={"error": {"code": "X", "message": "down"}})

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    try:
        out = await _session_anchor(
            client, "AAPL", [_bar("2026-06-03T10:00:00+09:00")], "auto"
        )
    finally:
        await client.aclose()
    assert out == (None, None, None, None)


async def test_intraday_vwap_empty_selected_session_consistent_shape(
    session_clock: None,
) -> None:
    from fastmcp import Client

    from tossinvest_mcp.server import build_server

    def handler(req: httpx2.Request) -> httpx2.Response:
        if "market-calendar" in req.url.path:
            return httpx2.Response(200, json={"result": _CAL4})
        # 데이마켓 봉만 → session="regular" 윈도엔 봉 0개
        bars = [
            {
                "timestamp": f"2026-06-03T10:{i:02d}:00+09:00",
                "openPrice": "10",
                "highPrice": "11",
                "lowPrice": "9",
                "closePrice": "10",
                "volume": "100",
            }
            for i in range(5)
        ]
        return httpx2.Response(
            200, json={"result": {"candles": bars, "nextBefore": None}}
        )

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    mcp = build_server(client=client)
    try:
        async with Client(mcp) as c:
            r = await c.call_tool(
                "intraday_vwap", {"symbol": "AAPL", "session": "regular"}
            )
            d = r.data
    finally:
        await client.aclose()
    assert d["requested_session"] == "regular"
    assert d["active_session"] == "dayMarket"
    assert d["name"] == "regularMarket"
    assert d["vwap"] is None
    assert d["last_price"] is None
    assert d["deviation_pct"] is None
    assert d["bars_in_session"] == 0
    assert d["session_start"] is None
    assert d["session_complete"] is False
    assert d["in_progress"] is False
    assert d["note"] == "선택 세션에 봉 없음(윈도 밖)"
