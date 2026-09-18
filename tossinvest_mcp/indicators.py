"""Pure indicator and market-microstructure calculations."""

from __future__ import annotations

import math
from typing import Any

from talipp.indicators import (
    ADX,
    ATR,
    BB,
    EMA,
    MACD,
    OBV,
    RSI,
    SMA,
    VWAP,
    Stoch,
    SuperTrend,
)
from talipp.ohlcv import OHLCVFactory

from tossinvest_mcp.candles import CandleInput, _f, _normalize_candles, _r
from tossinvest_mcp.sessions import _minute_start, _select_session
from tossinvest_mcp.timestamps import utc_key


def _percentage_change(
    latest: float, reference: float | None
) -> tuple[float | None, str | None]:
    if reference is None:
        return None, "비교할 봉 부족"
    if reference == 0:
        return None, "기준 가격이 0이므로 등락률을 정의할 수 없음"
    value = _r((latest / reference - 1) * 100, 2)
    return value, None if value is not None else "계산 범위를 벗어난 등락률"


def _last(seq: list[Any]) -> Any | None:
    """talipp 출력의 마지막 유효(non-None) 값. warmup 구간은 None 이므로 건너뛴다."""
    for v in reversed(seq):
        if v is not None:
            return v
    return None


def _last_if(cond: bool, build: Any) -> Any | None:
    return _last(list(build())) if cond else None


def money_flow_index(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    volumes: list[float],
    period: int = 14,
) -> list[tuple[float, bool]] | None:
    """Return (value, interpretable) for each window using one shared calculation."""
    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise ValueError("MFI period must be a positive integer")
    if len({len(highs), len(lows), len(closes), len(volumes)}) != 1:
        raise ValueError("MFI arrays must have the same length")
    for series in (highs, lows, closes, volumes):
        if any(
            not isinstance(value, (int, float)) or _f(value) is None for value in series
        ):
            raise ValueError("MFI inputs must be finite numbers")
    if any(value < 0 for value in volumes):
        raise ValueError("MFI volume must be nonnegative")
    if len(closes) <= period:
        return None
    tp = [(h + low + c) / 3 for h, low, c in zip(highs, lows, closes)]
    if any(not math.isfinite(value) for value in tp):
        raise ValueError("MFI typical price must remain finite")
    pos = [tp[i] * volumes[i] if tp[i] > tp[i - 1] else 0.0 for i in range(1, len(tp))]
    neg = [tp[i] * volumes[i] if tp[i] < tp[i - 1] else 0.0 for i in range(1, len(tp))]
    out: list[tuple[float, bool]] = []
    for i in range(period - 1, len(pos)):
        positive = sum(pos[i - period + 1 : i + 1])
        negative = sum(neg[i - period + 1 : i + 1])
        total = positive + negative
        if not math.isfinite(total):
            raise ValueError("MFI money flow must remain finite")
        # TA-Lib v0.6.4, ta_MFI.c: total directional money flow below 1 yields 0.
        interpretable = total >= 1.0
        out.append(
            (100.0 * (positive / total) if interpretable else 0.0, interpretable)
        )
    return out


def _ohlcv(candles: CandleInput) -> Any:
    return OHLCVFactory.from_matrix(
        [[c["open"], c["high"], c["low"], c["close"], c["volume"]] for c in candles]
    )


def _volume_context(candles: CandleInput) -> dict[str, Any]:
    vols = [c["volume"] for c in candles]
    if not vols:
        return {"latest": None, "avg": None, "spike_ratio": None}
    latest = vols[-1]
    prev = vols[:-1] or vols
    avg = sum(prev) / len(prev)
    return {
        "latest": _r(latest, 2),
        "avg": _r(avg, 2),
        "spike_ratio": _r(latest / avg, 2) if avg else None,
    }


def compute_indicators(candles: CandleInput) -> dict[str, Any]:
    """파싱된 캔들에서 표준 지표 + 서술 플래그 대시보드를 만든다(점수화 없음).

    봉 부족/warmup 구간 지표는 null. 장기 지표 신뢰를 위해 최장 기간은 60 으로 제한한다.
    """
    candles = _normalize_candles(candles)
    n = len(candles)
    if n == 0:
        return {"bars": 0, "note": "데이터 없음"}
    closes = [c["close"] for c in candles]
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]
    ohlcv = _ohlcv(candles)

    ema12 = _last_if(n >= 12, lambda: EMA(period=12, input_values=closes))
    ema26 = _last_if(n >= 26, lambda: EMA(period=26, input_values=closes))
    ema50 = _last_if(n >= 50, lambda: EMA(period=50, input_values=closes))
    sma20 = _last_if(n >= 20, lambda: SMA(period=20, input_values=closes))
    sma60 = _last_if(n >= 60, lambda: SMA(period=60, input_values=closes))
    # Composite outputs may exist before all their fields are ready. Inspect the
    # current result, without duplicating the library's warmup rules or backfilling.
    adx_v = ADX(di_period=14, adx_period=14, input_values=ohlcv)[-1]
    if adx_v is not None and any(
        value is None for value in (adx_v.adx, adx_v.plus_di, adx_v.minus_di)
    ):
        adx_v = None
    st_v = _last_if(
        n > 10, lambda: SuperTrend(atr_period=10, mult=3, input_values=ohlcv)
    )
    rsi = _last_if(n > 14, lambda: RSI(period=14, input_values=closes))
    stoch_v = Stoch(period=14, smoothing_period=3, input_values=ohlcv)[-1]
    if stoch_v is not None and any(value is None for value in (stoch_v.k, stoch_v.d)):
        stoch_v = None
    # The line becomes available before its signal/histogram. Read the current
    # library result instead of a second, potentially inconsistent warmup formula.
    macd_v = MACD(fast_period=12, slow_period=26, signal_period=9, input_values=closes)[
        -1
    ]
    if macd_v is not None and any(
        value is None for value in (macd_v.macd, macd_v.signal, macd_v.histogram)
    ):
        macd_v = None
    bb_v = _last_if(
        n >= 20, lambda: BB(period=20, std_dev_mult=2.0, input_values=closes)
    )
    atr = _last_if(n > 14, lambda: ATR(period=14, input_values=ohlcv))
    obv = _last_if(n >= 2, lambda: OBV(input_values=ohlcv))
    mfi_series = money_flow_index(
        highs, lows, closes, [c["volume"] for c in candles], 14
    )
    mfi, mfi_interpretable = mfi_series[-1] if mfi_series else (None, False)

    close = closes[-1]
    pct_b = None
    price_vs_bb = None
    if bb_v is not None:
        span = bb_v.ub - bb_v.lb
        pct_b = _r((close - bb_v.lb) / span) if span else None
        price_vs_bb = (
            "상단 돌파"
            if close > bb_v.ub
            else "하단 이탈"
            if close < bb_v.lb
            else "밴드 내"
        )

    trend_state = None
    if sma20 is not None and sma60 is not None:
        trend_state = (
            "상승"
            if close > sma20 > sma60
            else "하락"
            if close < sma20 < sma60
            else "혼조"
        )

    pct_1bar, pct_1bar_note = _percentage_change(close, closes[-2] if n >= 2 else None)
    pct_period, pct_period_note = _percentage_change(
        close, closes[0] if n >= 2 else None
    )
    return {
        "bars": n,
        "latest": {"close": _r(close), "timestamp": candles[-1]["timestamp"]},
        "change": {
            "pct_1bar": pct_1bar,
            "pct_period": pct_period,
            "pct_1bar_note": pct_1bar_note,
            "pct_period_note": pct_period_note,
        },
        "trend": {
            "ema12": _r(ema12),
            "ema26": _r(ema26),
            "ema50": _r(ema50),
            "sma20": _r(sma20),
            "sma60": _r(sma60),
            "adx": (
                {
                    "adx": _r(adx_v.adx, 2),
                    "plus_di": _r(adx_v.plus_di, 2),
                    "minus_di": _r(adx_v.minus_di, 2),
                }
                if adx_v
                else None
            ),
            "adx_state": _adx_state(adx_v.adx if adx_v else None),
            "supertrend": (
                {"value": _r(st_v.value), "trend": st_v.trend.name} if st_v else None
            ),
            "macd": (
                {
                    "macd": _r(macd_v.macd),
                    "signal": _r(macd_v.signal),
                    "histogram": _r(macd_v.histogram),
                    "state": "강세" if macd_v.histogram > 0 else "약세",
                }
                if macd_v
                else None
            ),
            "state": trend_state,
        },
        "momentum": {
            "rsi": _r(rsi, 2),
            "rsi_state": _rsi_state(rsi),
            "stoch": (
                {"k": _r(stoch_v.k, 2), "d": _r(stoch_v.d, 2)} if stoch_v else None
            ),
            "stoch_state": _stoch_state(stoch_v.k if stoch_v else None),
        },
        "volatility": {
            "bollinger": (
                {
                    "lower": _r(bb_v.lb),
                    "mid": _r(bb_v.cb),
                    "upper": _r(bb_v.ub),
                    "pct_b": pct_b,
                }
                if bb_v
                else None
            ),
            "price_vs_bb": price_vs_bb,
            "atr": _r(atr),
        },
        "volume": {
            **_volume_context(candles),
            "obv": _r(obv, 2),
            "mfi": _r(mfi, 2),
            "mfi_state": _rsi_state(mfi) if mfi_interpretable else None,
            "mfi_note": "방향성 자금흐름 부족으로 상태 판정 생략"
            if mfi is not None and not mfi_interpretable
            else None,
        },
        "range": {
            "period_high": _r(max(highs)),
            "period_low": _r(min(lows)),
        },
        "note": "지표 값 대시보드. 추세/매매 판단(호재/악재 포함)은 해석 단계(LLM)에서. 부족 지표는 null.",
    }


def _rsi_state(v: float | None) -> str | None:
    if v is None:
        return None
    return "과매수" if v >= 70 else "과매도" if v <= 30 else "중립"


def _stoch_state(v: float | None) -> str | None:
    if v is None:
        return None
    return "과매수" if v >= 80 else "과매도" if v <= 20 else "중립"


def _adx_state(v: float | None) -> str | None:
    if v is None:
        return None
    return "추세 강함" if v >= 25 else "횡보" if v < 20 else "중간"


def compute_vwap(
    candles: CandleInput,
    session_start: str | None = None,
    session_end: str | None = None,
) -> dict[str, Any] | None:
    if not candles:
        return None
    session, complete = _select_session(candles, session_start, session_end)
    if not session:
        return None
    vwap = _last(list(VWAP(input_values=_ohlcv(session))))
    last_close = session[-1]["close"]
    return {
        "vwap": _r(vwap),
        "last_price": _r(last_close),
        "deviation_pct": _r((last_close / vwap - 1) * 100, 2) if vwap else None,
        "bars_in_session": len(session),
        "session_start": _minute_start(session[0]["timestamp"]).isoformat(),
        "session_complete": complete,
    }


def _trade_flow(trades: list[dict[str, Any]]) -> dict[str, Any]:
    rows = []
    for t in trades or []:
        p, v = _f(t.get("price")), _f(t.get("volume"))
        if p is None or v is None or v < 0:
            continue
        try:
            instant = utc_key(t.get("timestamp"))
        except ValueError:
            continue  # Invalid optional observations are not trading evidence.
        rows.append((instant, p, v))
    rows.sort(key=lambda x: x[0])
    up = down = 0.0
    for i in range(1, len(rows)):
        if rows[i][1] > rows[i - 1][1]:
            up += rows[i][2]
        elif rows[i][1] < rows[i - 1][1]:
            down += rows[i][2]
    total = up + down
    return {
        "up_volume": _r(up, 2),
        "down_volume": _r(down, 2),
        "up_ratio": _r(up / total, 3) if total else None,
        "sample": len(rows),
        "note": "최근 ≤50건 표본: 약한 프록시",
    }


def _price_limit_context(last_price: Any, limits: dict[str, Any]) -> dict[str, Any]:
    """Keep limit existence separate from quote-dependent proximity calculations."""
    up, lo, lp = (
        _f(limits.get("upperLimitPrice")),
        _f(limits.get("lowerLimitPrice")),
        _f(last_price),
    )
    result: dict[str, Any] = {
        "upper_limit_price": _r(up),
        "lower_limit_price": _r(lo),
        "pct_to_upper": None,
        "pct_to_lower": None,
        "near_upper": None,
        "near_lower": None,
    }
    if all(
        key in limits and limits[key] is None
        for key in ("upperLimitPrice", "lowerLimitPrice")
    ):
        result["note"] = "가격제한 없음(해외 등)"
    elif up is None and lo is None:
        result["note"] = "가격제한 정보 미제공 또는 유효하지 않음"
    elif lp is None or lp <= 0:
        result["note"] = "현재가 미제공 또는 유효하지 않아 가격제한 근접도 계산 불가"
    else:
        if up is not None and up > 0:
            result["pct_to_upper"] = _r((up / lp - 1) * 100, 2)
            result["near_upper"] = (lp / up) >= 0.97
        if lo is not None and lo > 0:
            result["pct_to_lower"] = _r((lp / lo - 1) * 100, 2)
            result["near_lower"] = (lp / lo) <= 1.03
    return result


def summarize_microstructure(
    *,
    warnings: list[dict[str, Any]] | None,
    kr_detail: dict[str, Any] | None,
    last_price: Any,
    limits: dict[str, Any],
    orderbook: dict[str, Any],
    trades: list[dict[str, Any]],
    volume_ctx: dict[str, Any],
) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "warnings": [
            {
                "type": w.get("warningType"),
                "start": w.get("startDate"),
                "end": w.get("endDate"),
            }
            for w in (warnings or [])
        ]
    }
    if kr_detail:
        facts["kr_flags"] = {
            "liquidation_trading": kr_detail.get("liquidationTrading"),
            "krx_trading_suspended": kr_detail.get("krxTradingSuspended"),
        }

    facts["limit"] = _price_limit_context(last_price, limits)

    asks = sum(_f(a.get("volume")) or 0 for a in orderbook.get("asks", []))
    bids = sum(_f(b.get("volume")) or 0 for b in orderbook.get("bids", []))
    facts["orderbook"] = {
        "bid_volume": _r(bids, 2),
        "ask_volume": _r(asks, 2),
        "bid_ask_ratio": _r(bids / asks, 3) if asks else None,
    }
    facts["trade_flow"] = _trade_flow(trades)
    facts["volume_surge"] = volume_ctx
    facts["note"] = (
        "데이터 파생 신호이며 뉴스가 아님. 호재/악재 분류는 해석 단계(LLM)에서."
    )
    return facts
