"""Behavioral tests for indicators."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from typing import Any

import pytest
from talipp.indicators import ADX, MACD, Stoch
from talipp.ohlcv import OHLCVFactory

from tests.factories import bar_series
from tests.factories import bar_series as bars
from tossinvest_mcp import indicators
from tossinvest_mcp.candles import parse_candles
from tossinvest_mcp.indicators import compute_indicators, compute_vwap, money_flow_index

N = 60


def _series() -> list[dict[str, Any]]:
    out = []
    for i in range(N):
        close = 100 + 10 * math.sin(i / 3.0) + 0.5 * i
        out.append(
            {
                "timestamp": (
                    datetime.fromisoformat("2026-04-01T00:00:00+09:00")
                    + timedelta(days=i)
                ).isoformat(),
                "open": close,
                "high": close + 2,
                "low": close - 2,
                "close": close,
                "volume": float(1000 + 10 * i + 100 * (i % 5)),
            }
        )
    return out


ORACLE_RSI14 = 73.44633


ORACLE_ATR14 = 4.721327


ORACLE_MACD = (3.711828, 2.582479, 1.12935)  # macd, signal, histogram


ORACLE_MFI14 = 59.862705


def test_rsi_matches_talib_oracle() -> None:
    d = compute_indicators(_series())
    # 정확 일치(Wilder 평활): 타이트한 허용오차
    assert abs(d["momentum"]["rsi"] - ORACLE_RSI14) <= 0.05


def test_atr_matches_talib_oracle() -> None:
    d = compute_indicators(_series())
    assert abs(d["volatility"]["atr"] - ORACLE_ATR14) <= 0.01  # ~0.02% 시딩 차이


def test_macd_matches_talib_oracle() -> None:
    macd = compute_indicators(_series())["trend"]["macd"]
    # 동일 EMA 계열이나 시딩 관례 차이로 약간 느슨(잘못된 관례면 이보다 훨씬 크게 벌어짐)
    assert abs(macd["macd"] - ORACLE_MACD[0]) <= 0.05
    assert abs(macd["signal"] - ORACLE_MACD[1]) <= 0.08
    assert abs(macd["histogram"] - ORACLE_MACD[2]) <= 0.05


def test_mfi_matches_talib_oracle() -> None:
    s = _series()
    raw = money_flow_index(
        [c["high"] for c in s],
        [c["low"] for c in s],
        [c["close"] for c in s],
        [c["volume"] for c in s],
        14,
    )
    assert raw is not None
    assert abs(raw[-1][0] - ORACLE_MFI14) <= 1e-4  # 자체 구현이 TA-Lib 와 정확 일치


def test_mfi_hand_computed() -> None:
    # period=2, 4봉: tp 10->12(up)->11(down)->13(up), 거래량 100 고정
    highs = lows = closes = [10.0, 12.0, 11.0, 13.0]
    vols = [100.0, 100.0, 100.0, 100.0]
    out = money_flow_index(highs, lows, closes, vols, period=2)
    assert out is not None and len(out) == 2
    assert abs(out[-1][0] - 54.16667) <= 1e-3  # 수기 계산값


def test_mfi_insufficient_returns_none() -> None:
    assert (
        money_flow_index([1.0, 2.0], [1.0, 2.0], [1.0, 2.0], [1.0, 1.0], period=2)
        is None
    )


def test_compute_indicators_empty() -> None:
    assert compute_indicators([])["bars"] == 0


def test_dashboard_basics() -> None:
    d = compute_indicators(_series())
    assert d["bars"] == N
    assert d["range"]["period_high"] >= d["range"]["period_low"]
    assert d["volume"]["spike_ratio"] is not None
    # 충분한 봉이면 장기 지표도 채워짐
    assert d["trend"]["sma60"] is not None
    assert d["trend"]["supertrend"]["trend"] in {"UP", "DOWN"}


def test_change_and_range_exact() -> None:
    # 단순 증가 시리즈로 등락률/기간 고저를 정확 검증
    candles = [
        {
            "timestamp": f"2026-01-{i + 1:02d}T00:00:00+09:00",
            "open": 10.0 + i,
            "high": 12.0 + i,
            "low": 8.0 + i,
            "close": 10.0 + i,
            "volume": 100.0,
        }
        for i in range(5)
    ]
    d = compute_indicators(candles)
    assert d["change"]["pct_1bar"] == round((14 / 13 - 1) * 100, 2)
    assert d["change"]["pct_period"] == round((14 / 10 - 1) * 100, 2)
    assert d["range"]["period_high"] == 16.0  # 12 + 4
    assert d["range"]["period_low"] == 8.0


def test_parse_candles_sorts_and_drops_bad() -> None:
    raw = [
        {
            "timestamp": "2026-01-02T00:00:00Z",
            "openPrice": "11",
            "highPrice": "12",
            "lowPrice": "10",
            "closePrice": "11",
            "volume": "100",
        },
        {
            "timestamp": "2026-01-01T00:00:00Z",
            "openPrice": "10",
            "highPrice": "11",
            "lowPrice": "9",
            "closePrice": "10",
            "volume": "90",
        },
        {
            "timestamp": "2026-01-03T00:00:00Z",
            "openPrice": None,
            "highPrice": "12",
            "lowPrice": "10",
            "closePrice": "11",
            "volume": "100",
        },  # 결측 -> 제외
    ]
    parsed = parse_candles(raw)
    assert [c["timestamp"] for c in parsed] == [
        "2026-01-01T00:00:00Z",
        "2026-01-02T00:00:00Z",
    ]
    assert parsed[0]["close"] == 10.0


def _vwap_bars() -> list[dict[str, Any]]:
    return [
        {
            "timestamp": f"2026-06-02T09:0{i}:00+09:00",
            "open": 9 + 2 * i,
            "high": 11 + 2 * i,
            "low": 9 + 2 * i,
            "close": 10 + 2 * i,
            "volume": float(100 * (i + 1)),
        }
        for i in range(3)
    ]


def test_vwap_typical_price() -> None:
    # tp=(h+l+c)/3 가중평균 = (10*100 + 12*200 + 14*300)/600 = 12.6667
    res = compute_vwap(_vwap_bars())
    assert res is not None
    assert abs(res["vwap"] - 12.6667) <= 1e-3
    assert res["bars_in_session"] == 3


def test_compute_vwap_calendar_anchor_uses_regular_only() -> None:
    pre = [
        {
            "timestamp": "2026-06-02T21:00:00+09:00",
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 1000.0,
        }
    ]
    reg = [
        {
            "timestamp": f"2026-06-02T22:3{i + 1}:00+09:00",
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0 + i,
            "volume": 100.0,
        }
        for i in range(2)
    ]
    res = compute_vwap(pre + reg, session_start="2026-06-02T22:30:00+09:00")
    assert res is not None
    assert res["bars_in_session"] == 2  # 프리장(vol 1000) 제외
    # tp0=(11+9+10)/3=10, tp1=(11+9+11)/3=10.333; vwap=(10*100+10.333*100)/200
    assert abs(res["vwap"] - 10.1667) <= 1e-2


@pytest.mark.parametrize("mode", ["no_trades", "flat", "zero_volume_moving"])
def test_no_directional_flow_is_zero_without_overbought_or_oversold(mode: str) -> None:
    prices = (
        [10.0] * 30
        if mode != "zero_volume_moving"
        else [float(i + 1) for i in range(30)]
    )
    volumes = [100.0 if mode == "flat" else 0.0] * 30
    # TA-Lib v0.6.4 ta_MFI.c returns zero when total directional flow is < 1.
    values = indicators.money_flow_index(prices, prices, prices, volumes)
    assert values == [(0.0, False)] * 16
    output = indicators.compute_indicators(bars(prices, volumes))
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
    result = indicators.compute_indicators(bars(prices))["volume"]
    assert result["mfi"] == expected
    assert result["mfi_state"] == state
    assert result["mfi_note"] is None


def test_mfi_uses_current_window_not_historical_activity() -> None:
    candles = bars([10.0, 11.0, 12.0] + [12.0] * 14)
    assert (
        indicators.compute_indicators(candles[:-1])["volume"]["mfi_state"] == "과매수"
    )
    latest = indicators.compute_indicators(candles)["volume"]
    assert latest["mfi"] == 0.0
    assert latest["mfi_state"] is None
    candles = bars([10.0, 11.0, 12.0] + [12.0] * 14 + [13.0])
    recovered = indicators.compute_indicators(candles)["volume"]
    assert recovered["mfi"] == 100.0
    assert recovered["mfi_state"] == "과매수"


def test_subunit_flow_matches_talib_zero_convention_without_a_trade_signal() -> None:
    prices = [float(i + 1) for i in range(15)]
    volume = [0.00001] * 15
    assert indicators.money_flow_index(prices, prices, prices, volume) == [(0.0, False)]
    assert (
        indicators.compute_indicators(bars(prices, volume))["volume"]["mfi_state"]
        is None
    )


@pytest.mark.parametrize("period", [0, -1, 1.5, True])
def test_mfi_rejects_invalid_period(period: Any) -> None:
    with pytest.raises(ValueError, match="period"):
        indicators.money_flow_index(
            [1.0] * 15, [1.0] * 15, [1.0] * 15, [1.0] * 15, period
        )


def test_mfi_rejects_mismatched_arrays_instead_of_truncating() -> None:
    with pytest.raises(ValueError, match="length"):
        indicators.money_flow_index([1.0] * 15, [1.0] * 14, [1.0] * 15, [1.0] * 15)


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), True])
def test_mfi_rejects_invalid_input_even_during_warmup(invalid: Any) -> None:
    with pytest.raises(ValueError, match="finite"):
        indicators.money_flow_index([10.0], [10.0], [invalid], [0.0])


def test_mfi_rejects_overflowing_money_flow() -> None:
    prices = [float(i + 1) for i in range(15)]
    with pytest.raises(ValueError, match="finite"):
        indicators.money_flow_index(prices, prices, prices, [1e308] * 15)


def zero_price_series(prices: list[float]):
    return bar_series(
        prices, start="2026-09-01T00:00:00+00:00", step=timedelta(days=1), volume=1.0
    )


@pytest.mark.parametrize(
    "prices", [[0.0, 10.0], [0.0, 0.0], [0.0] * 60, [0.0, 10.0, 20.0]]
)
def test_zero_reference_returns_null_and_reason_not_exception(
    prices: list[float],
) -> None:
    result = indicators.compute_indicators(zero_price_series(prices))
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
    change = indicators.compute_indicators(zero_price_series([10.0, 0.0]))["change"]
    assert change["pct_1bar"] == change["pct_period"] == -100.0
    assert change["pct_1bar_note"] is None
    assert change["pct_period_note"] is None


@pytest.mark.parametrize("length", [25, 26, 33, 34, 35, 36])
def test_macd_readiness_follows_complete_library_output(length: int) -> None:
    prices = [10.0 + i * 0.2 + (i % 4) * 0.1 for i in range(length)]
    expected = list(
        MACD(fast_period=12, slow_period=26, signal_period=9, input_values=prices)
    )[-1]
    actual = compute_indicators(bar_series(prices))["trend"]["macd"]
    if expected is None or expected.histogram is None:
        assert actual is None
    else:
        assert actual is not None
        assert actual["macd"] == round(expected.macd, 4)
        assert actual["signal"] == round(expected.signal, 4)
        assert actual["histogram"] == round(expected.histogram, 4)


@pytest.mark.parametrize("name", ["stoch", "adx"])
def test_composite_readiness_uses_current_complete_output(name: str) -> None:
    candles = _series()
    ohlcv = OHLCVFactory.from_matrix(
        [
            [c[key] for key in ("open", "high", "low", "close", "volume")]
            for c in candles
        ]
    )
    if name == "stoch":
        expected = Stoch(period=14, smoothing_period=3, input_values=ohlcv)
        lengths = (1, 13, 14, 15, 16, 17, 18, N)
        section, fields = "momentum", ("k", "d")
    else:
        expected = ADX(di_period=14, adx_period=14, input_values=ohlcv)
        lengths = (1, 14, 15, 27, 28, 29, N)
        section, fields = "trend", ("adx", "plus_di", "minus_di")
    for length in lengths:
        current = expected[length - 1]
        actual = compute_indicators(candles[:length])[section]
        if current is None or any(getattr(current, field) is None for field in fields):
            assert actual[name] is None, (name, length)
            assert actual[f"{name}_state"] is None, (name, length)
        else:
            assert actual[name] == {
                field: round(getattr(current, field), 2) for field in fields
            }, (name, length)
            assert actual[f"{name}_state"] is not None, (name, length)

    # A complete zero is data, not a missing output or a reason to delay readiness.
    flat = bar_series([10.0] * 28)
    for candle in flat:
        candle.update(open=10.0, high=12.0, low=10.0)
    zero = compute_indicators(flat[:16] if name == "stoch" else flat)[section]
    assert zero[name] == dict.fromkeys(fields, 0.0)
    assert zero[f"{name}_state"] == ("과매도" if name == "stoch" else "횡보")
