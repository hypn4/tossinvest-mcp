"""Behavioral tests for market signals."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastmcp import Client

from tossinvest_mcp.indicators import _trade_flow, summarize_microstructure
from tossinvest_mcp.server import build_server


def _signal_payloads() -> dict[str, Any]:
    return {
        "stocks/005930/warnings": [{"warningType": "INVESTMENT_RISK"}],
        "stocks": [
            {"symbol": "005930", "koreanMarketDetail": {"krxTradingSuspended": True}}
        ],
        "prices": [{"symbol": "005930", "lastPrice": "10"}],
        "price-limits": {"upperLimitPrice": "13", "lowerLimitPrice": "7"},
        "orderbook": {"asks": [{"volume": "2"}], "bids": [{"volume": "3"}]},
        "trades": [],
        "candles": {"candles": [], "nextBefore": None},
    }


@pytest.mark.parametrize("quote", [None, "0", "-1", "NaN"])
def test_price_limits_survive_an_unusable_quote(quote: Any) -> None:
    facts = summarize_microstructure(
        warnings=[],
        kr_detail=None,
        last_price=quote,
        limits={"upperLimitPrice": "13", "lowerLimitPrice": "7"},
        orderbook={"asks": [], "bids": []},
        trades=[],
        volume_ctx={},
    )["limit"]
    assert facts["upper_limit_price"] == 13
    assert facts["lower_limit_price"] == 7
    assert all(
        facts[key] is None
        for key in ("pct_to_upper", "pct_to_lower", "near_upper", "near_lower")
    )
    assert "현재가" in facts["note"] and "가격제한 없음" not in facts["note"]


def test_unknown_absent_and_one_sided_limits_are_distinguished() -> None:
    def result(limits: dict[str, Any]) -> dict[str, Any]:
        return summarize_microstructure(
            warnings=[],
            kr_detail=None,
            last_price="10",
            limits=limits,
            orderbook={"asks": [], "bids": []},
            trades=[],
            volume_ctx={},
        )["limit"]

    assert "가격제한 없음" not in result({})["note"]
    assert (
        "가격제한 없음"
        in result({"upperLimitPrice": None, "lowerLimitPrice": None})["note"]
    )
    partial = result({"upperLimitPrice": "13", "lowerLimitPrice": None})
    assert partial["upper_limit_price"] == 13 and partial["lower_limit_price"] is None
    assert partial["pct_to_upper"] == 30 and partial["pct_to_lower"] is None
    assert partial["near_upper"] is False and partial["near_lower"] is None


async def test_missing_quote_preserves_limit_evidence_and_recovers() -> None:
    payloads = _signal_payloads()
    quote_status = 200

    def handle(request: httpx.Request) -> httpx.Response:
        key = request.url.path.removeprefix("/api/v1/")
        return httpx.Response(
            quote_status if key == "prices" else 200, json={"result": payloads[key]}
        )

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handle)
    ) as http:
        async with Client(build_server(client=http)) as client:
            for quote in (
                [],
                [{"symbol": "OTHER", "lastPrice": "10"}],
                [{"symbol": "005930", "lastPrice": None}],
                [{"symbol": "005930", "lastPrice": "NaN"}],
                [{"symbol": "005930", "lastPrice": "0"}],
            ):
                payloads["prices"] = quote
                data = (
                    await client.call_tool("get_market_signals", {"symbol": "005930"})
                ).data
                assert data["unavailable"] == ["prices"]
                assert data["limit"]["upper_limit_price"] == 13
                assert data["limit"]["pct_to_upper"] is None
                assert data["warnings"][0]["type"] == "INVESTMENT_RISK"
                assert data["orderbook"]["bid_ask_ratio"] == 1.5
                json.dumps(data, allow_nan=False)
            quote_status = 503
            data = (
                await client.call_tool("get_market_signals", {"symbol": "005930"})
            ).data
            assert data["unavailable"] == ["prices"]
            assert data["limit"]["upper_limit_price"] == 13
            quote_status = 200
            payloads["prices"] = [{"symbol": "005930", "lastPrice": "10"}]
            data = (
                await client.call_tool("get_market_signals", {"symbol": "005930"})
            ).data
            assert "unavailable" not in data
            assert data["limit"]["pct_to_upper"] == 30
            assert data["limit"]["near_upper"] is False


def test_microstructure_orderbook_and_flow() -> None:
    facts = summarize_microstructure(
        warnings=[
            {
                "warningType": "INVESTMENT_RISK",
                "startDate": "2026-01-01",
                "endDate": None,
            }
        ],
        kr_detail={"liquidationTrading": False, "krxTradingSuspended": True},
        last_price="129",
        limits={"upperLimitPrice": "130", "lowerLimitPrice": "70"},
        orderbook={
            "asks": [{"price": "10", "volume": "100"}, {"price": "11", "volume": "50"}],
            "bids": [{"price": "9", "volume": "300"}, {"price": "8", "volume": "100"}],
        },
        trades=[
            {"price": "10", "volume": "100", "timestamp": "2026-09-16T13:31:00Z"},
            {"price": "11", "volume": "200", "timestamp": "2026-09-16T13:32:00Z"},
            {"price": "10", "volume": "50", "timestamp": "2026-09-16T13:33:00Z"},
        ],
        volume_ctx={"latest": 200.0, "avg": 100.0, "spike_ratio": 2.0},
    )
    assert facts["warnings"][0]["type"] == "INVESTMENT_RISK"
    assert facts["kr_flags"]["krx_trading_suspended"] is True
    assert facts["orderbook"]["bid_ask_ratio"] == round(400 / 150, 3)
    assert facts["limit"]["near_upper"] is True  # 129/130 >= 0.97
    assert facts["trade_flow"]["up_ratio"] == round(200 / 250, 3)
    assert "뉴스가 아님" in facts["note"]  # 데이터 파생 신호임을 명시


def test_trade_flow_orders_instants_without_deduplicating_distinct_trades() -> None:
    rows = [
        {"timestamp": "2026-09-16T13:31:00Z", "price": "10", "volume": "1"},
        {"timestamp": "2026-09-16T09:32:00-04:00", "price": "20", "volume": "2"},
        {"timestamp": "2026-09-16T13:32:00Z", "price": "21", "volume": "3"},
    ]
    result = _trade_flow(rows)
    assert result["up_volume"] == 5
    assert result["down_volume"] == 0
    assert result["sample"] == 3


def test_invalid_optional_trades_do_not_change_the_valid_flow() -> None:
    valid = [
        {"timestamp": "2026-09-16T13:31:00Z", "price": "10", "volume": "1"},
        {"timestamp": "2026-09-16T13:32:00Z", "price": "20", "volume": "2"},
    ]
    invalid = [
        {"timestamp": "not-a-date", "price": "999", "volume": "1000"},
        {"timestamp": "2026-09-16T13:31:30Z", "price": "999", "volume": "-1000"},
        {"timestamp": "2026-09-16T13:31:30Z", "price": "NaN", "volume": "1000"},
    ]
    assert _trade_flow([valid[0], *invalid, valid[1]]) == _trade_flow(valid)


@pytest.mark.parametrize(
    ("endpoint", "name", "bad", "section"),
    [
        ("orderbook", "orderbook", None, "orderbook"),
        ("orderbook", "orderbook", {"asks": None, "bids": []}, "orderbook"),
        ("orderbook", "orderbook", {"asks": [None], "bids": []}, "orderbook"),
        (
            "orderbook",
            "orderbook",
            {"asks": [{"volume": "NaN"}], "bids": []},
            "orderbook",
        ),
        (
            "orderbook",
            "orderbook",
            {"asks": [], "bids": [{"volume": "-1"}]},
            "orderbook",
        ),
        ("stocks", "stocks", [{"koreanMarketDetail": 1}], "kr_flags"),
        ("stocks/005930/warnings", "warnings", [None], "warnings"),
        ("prices", "prices", {}, "limit"),
        ("price-limits", "price_limits", [], "limit"),
        ("trades", "trades", [True], "trade_flow"),
    ],
)
async def test_malformed_component_preserves_other_signals_and_recovers(
    endpoint: str,
    name: str,
    bad: Any,
    section: str,
) -> None:
    healthy = _signal_payloads()
    broken = True

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.url.path.removeprefix("/api/v1/")
        assert key in healthy
        return httpx.Response(
            200, json={"result": bad if broken and key == endpoint else healthy[key]}
        )

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handler)
    ) as http:
        async with Client(build_server(client=http)) as client:
            result = await client.call_tool("get_market_signals", {"symbol": "005930"})
            assert not result.is_error
            assert result.data["unavailable"] == [name]
            if name == "prices":
                # Losing the quote must not discard separately observed limits.
                assert result.data["limit"]["upper_limit_price"] == 13
                assert result.data["limit"]["pct_to_upper"] is None
            else:
                assert result.data[section] is None
            if name != "warnings":
                assert result.data["warnings"][0]["type"] == "INVESTMENT_RISK"
            if name != "orderbook":
                assert result.data["orderbook"]["bid_ask_ratio"] == 1.5
            json.dumps(result.data, allow_nan=False)
            broken = False
            result = await client.call_tool("get_market_signals", {"symbol": "005930"})
            assert not result.is_error
            assert "unavailable" not in result.data
            assert result.data["orderbook"]["bid_ask_ratio"] == 1.5
