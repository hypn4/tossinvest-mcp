"""Behavioral tests for market signals."""

from __future__ import annotations

from tossinvest_mcp.indicators import _trade_flow, summarize_microstructure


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
