"""OpenAPI 1.2.17: minute timestamps are bar ends; KR symbols may contain letters."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx2
import pytest

from tests.factories import candle as make_candle
from tossinvest_mcp.analytics import _session_anchor
from tossinvest_mcp.indicators import compute_vwap
from tossinvest_mcp.sessions import session_context

BASE = "https://openapi.tossinvest.com"
START = "2026-09-16T09:30:00-04:00"
END = "2026-09-16T16:00:00-04:00"


def _bar(timestamp: str, price: float) -> dict[str, Any]:
    return make_candle(timestamp, price, 100.0)


@pytest.mark.parametrize("end", [END, None])
def test_session_excludes_bar_ending_at_open(end: str | None) -> None:
    candles = [_bar(START, 999.0), _bar("2026-09-16T09:31:00-04:00", 10.0)]
    context = session_context(candles, START, end)
    vwap = compute_vwap(candles, START, end)
    assert context is not None and vwap is not None
    assert context["bars_in_session"] == 1
    assert context["session_high"] == 10.0
    assert context["session_start"] == START
    assert vwap["vwap"] == 10.0
    assert vwap["session_start"] == START


def test_session_includes_bar_ending_at_close_not_first_aftermarket_bar() -> None:
    candles = [
        _bar("2026-09-16T09:31:00-04:00", 10.0),
        _bar(END, 20.0),
        _bar("2026-09-16T16:01:00-04:00", 999.0),
    ]
    context = session_context(candles, START, END)
    vwap = compute_vwap(candles, START, END)
    assert context is not None and vwap is not None
    assert context["bars_in_session"] == 2
    assert context["session_high"] == 20.0
    assert context["session_complete"] is True
    assert vwap["vwap"] == 15.0
    assert vwap["last_price"] == 20.0


@pytest.mark.parametrize(
    ("first_end", "complete"),
    [("2026-09-16T09:31:00-04:00", True), ("2026-09-16T09:32:00-04:00", False)],
)
def test_session_completeness_uses_first_bar_start(
    first_end: str, complete: bool
) -> None:
    context = session_context([_bar(first_end, 10.0)], START, END)
    assert context is not None
    assert context["session_complete"] is complete


@pytest.mark.parametrize("symbol", ["0101N0", "0101n0"])
async def test_alphanumeric_kr_symbol_does_not_use_us_calendar(symbol: str) -> None:
    paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.path)
        assert request.url.path == "/api/v1/stocks"
        assert request.url.params["symbols"] == symbol
        return httpx2.Response(
            200, json={"result": [{"symbol": symbol, "currency": "KRW"}]}
        )

    async with httpx2.AsyncClient(
        base_url=BASE, transport=httpx2.MockTransport(handler)
    ) as client:
        result = await _session_anchor(client, symbol, [_bar(START, 10.0)], "auto")
    assert result == (None, None, None, None)
    assert paths == ["/api/v1/stocks"]


async def test_ambiguous_symbol_lookup_failure_falls_back_without_us_calendar() -> None:
    paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.path)
        return httpx2.Response(
            503, json={"error": {"code": "unavailable", "message": "retry later"}}
        )

    async with httpx2.AsyncClient(
        base_url=BASE, transport=httpx2.MockTransport(handler)
    ) as client:
        result = await _session_anchor(client, "0101N0", [_bar(START, 10.0)], "auto")
    assert result == (None, None, None, None)
    assert paths == ["/api/v1/stocks"]


@pytest.mark.parametrize("symbol", ["AAPL", "ABC123"])
async def test_auto_session_at_boundary_uses_session_of_latest_bar(symbol: str) -> None:
    paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.path)
        if request.url.path == "/api/v1/stocks":
            return httpx2.Response(
                200, json={"result": [{"symbol": symbol, "currency": "USD"}]}
            )
        assert request.url.path == "/api/v1/market-calendar/US"
        return httpx2.Response(
            200,
            json={
                "result": {
                    "today": {
                        "regularMarket": {"startTime": START, "endTime": END},
                        "afterMarket": {
                            "startTime": END,
                            "endTime": "2026-09-16T20:00:00-04:00",
                        },
                    }
                }
            },
        )

    async with httpx2.AsyncClient(
        base_url=BASE, transport=httpx2.MockTransport(handler)
    ) as client:
        result = await _session_anchor(
            client,
            symbol,
            [_bar(END, 20.0)],
            "auto",
            now=datetime.fromisoformat(END).timestamp(),
        )
    assert result[:3] == (START, END, "regularMarket")
    # The fixed wall clock is at close; afterMarket is open but has no bar yet.
    assert result[3] == "afterMarket"
    assert paths[-1] == "/api/v1/market-calendar/US"
    assert ("/api/v1/stocks" in paths) is (symbol == "ABC123")
