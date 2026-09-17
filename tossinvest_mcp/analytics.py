"""시세/종목 데이터 기반 기술적 지표/신호 분석 툴.

talipp(순수 파이썬, 의존성 0)로 표준 기술적 지표를 계산하고, talipp 에 없는 MFI 하나만
자체 구현한다. 계산(순수 함수)과 fetch(httpx) 를 분리해 순수 함수는 네트워크 없이 단위 테스트한다.
모든 툴은 읽기 전용(시세 조회 + 계산)이라 거래 활성화와 무관하게 항상 노출한다.

설계: 계산툴은 정확한 지표 값 **대시보드**만 반환하고, 호재/악재 같은 종합 판단은 LLM(프롬프트)이
한다. 다수 지표를 하드코딩 가중합한 종합 점수는 가짜 정밀이라 두지 않는다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from weakref import WeakValueDictionary
from typing import Annotated, Any, Literal

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from talipp.indicators import (
    ADX,
    ATR,
    BB,
    EMA,
    MACD,
    OBV,
    RSI,
    SMA,
    Stoch,
    SuperTrend,
    VWAP,
)
from talipp.ohlcv import OHLCVFactory

from tossinvest_mcp.timestamps import timestamp_datetime, utc_key

logger = logging.getLogger(__name__)

_READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
)

# 생성 툴(getPrices/getCandles 등)과 동일한 심볼 안내를 재사용해 LLM 에 일관된 가이드를 준다.
_SYMBOL = Annotated[
    str,
    Field(
        description="종목 심볼. KRX: 6자리 종목코드 "
        "(숫자 또는 영문·숫자 조합; 예: 005930, 0101N0), US: 영문 티커 (예: AAPL). "
        "영문 대/소문자, 숫자, '.', '-' 만 허용한다."
    ),
]

_CANDLE_KEYS = ("openPrice", "highPrice", "lowPrice", "closePrice", "volume")

# 1분봉 분석이 한 거래 세션 사이클 전체를 덮도록 가져올 봉 수. analyze_indicators(1m)/
# intraday_vwap 가 공유한다. 1500봉(≈25h)이면 US 한 사이클(데이 09:00→애프터 08:50≈1430분)을
# 덮어, 네 세션 중 무엇을 골라도 직전 인스턴스를 온전히 잡는다(닫힌 봉은 캐시로 상쇄).
_INTRADAY_BARS = 1500
_US_SESSIONS = ("dayMarket", "preMarket", "regularMarket", "afterMarket")
_SESSION_ALIAS = {
    "day": "dayMarket",
    "pre": "preMarket",
    "regular": "regularMarket",
    "after": "afterMarket",
}


# --- 작은 유틸 (순수) ---------------------------------------------------------
def _f(x: Any) -> float | None:
    """Optional finite number, never a boolean or an overflowing conversion."""
    if isinstance(x, bool):
        return None
    try:
        value = float(x)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _r(x: Any, n: int = 4) -> float | None:
    value = _f(x) if isinstance(x, (int, float)) else None
    return round(value, n) if value is not None else None


def _validate_candle_numbers(candles: list[dict[str, Any]]) -> None:
    """Validate normalized OHLCV at computation and persistence boundaries.

    Do not silently remove rows here: that would change both sampling and the
    optimistic-lock baseline. HTTP parsing alone may skip explicitly missing rows.
    """
    for candle in candles:
        for key in ("open", "high", "low", "close", "volume"):
            value = candle.get(key)
            if not isinstance(value, (int, float)) or _f(value) is None:
                raise ValueError(f"Candle {key} must be a finite number")
        if candle["volume"] < 0:
            raise ValueError("Candle volume must be nonnegative")


def _candle_key(candle: dict[str, Any]) -> str:
    return utc_key(candle.get("timestamp"))


def _normalize_candles(candles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate before mutation; last occurrence wins for one UTC instant.

    Preserve source timestamps so local-midnight daily bars retain their trading
    dates. Keys and order, never display strings, determine candle identity.
    """
    if not isinstance(candles, list) or any(not isinstance(c, dict) for c in candles):
        raise ValueError("Candles must be a list of objects")
    _validate_candle_numbers(candles)
    by_instant = {_candle_key(c): dict(c) for c in candles}
    return [by_instant[key] for key in sorted(by_instant)]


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


# --- MFI: talipp 에 없는 유일한 지표(자체 구현) -------------------------------
def money_flow_index(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    volumes: list[float],
    period: int = 14,
) -> list[float] | None:
    """MFI values; insufficient bars return None, subunit directional flow yields 0.

    Zero follows TA-Lib's numerical convention, not necessarily an oversold state.
    The dashboard separately checks whether the window has interpretable flow.
    """
    series = _money_flow_series(highs, lows, closes, volumes, period)
    return [value for value, _ in series] if series is not None else None


def _money_flow_series(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    volumes: list[float],
    period: int,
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


# --- 캔들 파싱/정렬 (순수) ----------------------------------------------------
def parse_candles(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Parse finite OHLCV. Missing rows are skipped; malformed numbers reject the page."""
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Candles must be a list of objects")
    parsed: list[dict[str, Any]] = []
    for row in rows:
        utc_key(row.get("timestamp"))  # validate even when OHLCV is explicitly missing
        values = [row.get(key) for key in _CANDLE_KEYS]
        converted = [_f(value) for value in values]
        if any(
            value is not None and number is None
            for value, number in zip(values, converted)
        ):
            raise ValueError("Candle OHLCV must contain finite numbers, not booleans")
        if converted[-1] is not None and converted[-1] < 0:
            raise ValueError("Candle volume must be nonnegative")
        if None in converted:
            continue  # Only genuine missing values retain the previous skip policy.
        o, h, low, c, v = converted
        parsed.append(
            {
                "timestamp": row.get("timestamp"),
                "open": o,
                "high": h,
                "low": low,
                "close": c,
                "volume": v,
            }
        )
    return _normalize_candles(parsed)


def _ohlcv(candles: list[dict[str, Any]]) -> Any:
    return OHLCVFactory.from_matrix(
        [[c["open"], c["high"], c["low"], c["close"], c["volume"]] for c in candles]
    )


def _volume_context(candles: list[dict[str, Any]]) -> dict[str, Any]:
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


# --- 지표 대시보드 (순수) -----------------------------------------------------
def compute_indicators(candles: list[dict[str, Any]]) -> dict[str, Any]:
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
    adx_v = _last_if(
        n > 28, lambda: ADX(di_period=14, adx_period=14, input_values=ohlcv)
    )
    st_v = _last_if(
        n > 10, lambda: SuperTrend(atr_period=10, mult=3, input_values=ohlcv)
    )
    rsi = _last_if(n > 14, lambda: RSI(period=14, input_values=closes))
    stoch_v = _last_if(
        n > 17, lambda: Stoch(period=14, smoothing_period=3, input_values=ohlcv)
    )
    macd_v = _last_if(
        n > 35,
        lambda: MACD(
            fast_period=12, slow_period=26, signal_period=9, input_values=closes
        ),
    )
    bb_v = _last_if(
        n >= 20, lambda: BB(period=20, std_dev_mult=2.0, input_values=closes)
    )
    atr = _last_if(n > 14, lambda: ATR(period=14, input_values=ohlcv))
    obv = _last_if(n >= 2, lambda: OBV(input_values=ohlcv))
    mfi_series = _money_flow_series(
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


# --- 세션 앵커/VWAP (순수) ----------------------------------------------------
def _parse_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Candle timestamp must have an explicit UTC offset")
        return value
    return timestamp_datetime(value)


def _minute_start(timestamp: Any) -> datetime:
    """OpenAPI 분봉 timestamp 는 종료 시각: [timestamp - 1분, timestamp)."""
    return _parse_ts(timestamp) - timedelta(minutes=1)


def _session_bars(candles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """최근 세션 분봉만 반환. 30분 초과 갭을 세션 경계로 본다.

    분봉 간격을 표본에서 추정하면 희소 데이터의 야간 갭 자체가 기준 간격이 되어
    전일 봉이 섞인다. 고정 임계를 사용하되, 장중 무거래 구간도 나뉠 수 있는 휴리스틱이다.
    KR 등 진짜 야간 갭이 있는 시장에서 동작한다. 거의 24시간 연속 거래되는 US 는 갭이
    없어 경계를 못 찾으므로(전체 반환), 이때는 _resolve_session 으로 정규장 시작을
    명시 앵커해야 한다(_select_session 참조).
    """
    candles = _normalize_candles(candles)
    if len(candles) < 2:
        return candles
    times = [_parse_ts(c["timestamp"]) for c in candles]
    boundary = 0
    for i in range(1, len(times)):
        if times[i] - times[i - 1] > timedelta(minutes=30):
            boundary = i
    return candles[boundary:]


def _select_session(
    candles: list[dict[str, Any]],
    session_start: str | None = None,
    session_end: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """(세션 봉, 세션 시작 관측 여부)를 반환한다.

    session_start(ISO) 가 주어지면 세션 [start, end) 의 분봉을 선택한다. API timestamp 는
    봉 종료 시각이므로 start < timestamp <= end (end=None 이면 상한 없음).
    없으면 _session_bars 갭 휴리스틱(KR 등). complete=False 면
    윈도가 세션 시작까지 못 닿아 고저가 불완전함을 뜻한다(조용한 잘림 방지 플래그).
    """
    candles = _normalize_candles(candles)
    if session_start is not None:
        start = _parse_ts(session_start)
        end = _parse_ts(session_end) if session_end is not None else None
        session = [
            c
            for c in candles
            if _parse_ts(c["timestamp"]) > start
            and (end is None or _parse_ts(c["timestamp"]) <= end)
        ]
        complete = bool(candles) and _minute_start(candles[0]["timestamp"]) <= start
        return session, complete
    session = _session_bars(candles)
    return session, len(session) < len(candles)


def _session_windows(calendar: Any) -> list[dict[str, str]]:
    """캘린더 → 세션 인스턴스 [{name,start,end}] (start 오름차순). 결측/null 세션 제외.

    US 4 세션(dayMarket/preMarket/regularMarket/afterMarket)을 previous/today/next 영업일에서
    모아 정렬한다. 순수 함수(네트워크 없음).
    """
    if not isinstance(calendar, dict):
        return []
    out: list[dict[str, str]] = []
    for day in ("previousBusinessDay", "today", "nextBusinessDay"):
        info = calendar.get(day)
        if not isinstance(info, dict):
            continue
        for name in _US_SESSIONS:
            sess = info.get(name)
            if isinstance(sess, dict) and sess.get("startTime") and sess.get("endTime"):
                out.append(
                    {"name": name, "start": sess["startTime"], "end": sess["endTime"]}
                )
    out.sort(key=lambda w: _parse_ts(w["start"]))
    return out


def _resolve_session(
    windows: list[dict[str, str]], ref: Any, requested: str
) -> tuple[dict[str, str] | None, str | None]:
    """(선택 세션 윈도, 현재 활성 세션명)을 고른다. 순수 함수.

    active = start ≤ ref < end 인 인스턴스(최대 1개). requested='auto' 는 active, 없으면 ref
    이전 시작한 가장 최근 세션. 명시(day/pre/regular/after)는 해당 name 중 ref 이전 시작한 가장
    최근 인스턴스(없으면 None). active_name 은 chosen 과 무관하게 현재 열린 세션명(or None).
    """
    r = _parse_ts(ref)
    active = next(
        (w for w in windows if _parse_ts(w["start"]) <= r < _parse_ts(w["end"])), None
    )
    active_name = active["name"] if active else None
    if requested == "auto":
        if active is not None:
            return active, active_name
        started = [w for w in windows if _parse_ts(w["start"]) <= r]
        chosen = max(started, key=lambda w: _parse_ts(w["start"])) if started else None
        return chosen, active_name
    target = _SESSION_ALIAS.get(requested)
    cands = [w for w in windows if w["name"] == target and _parse_ts(w["start"]) <= r]
    chosen = max(cands, key=lambda w: _parse_ts(w["start"])) if cands else None
    return chosen, active_name


def compute_vwap(
    candles: list[dict[str, Any]],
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


def session_context(
    candles: list[dict[str, Any]],
    session_start: str | None = None,
    session_end: str | None = None,
) -> dict[str, Any] | None:
    """현재 세션 봉만으로 장중 고저/세션 시작을 요약한다(1분봉 지표 대시보드 보강).

    session_start 가 주어지면 US 세션 캘린더로 앵커, 없으면 갭 휴리스틱(KR).
    종료 시각 기준 분봉은 session_start < timestamp <= session_end 로 선택한다.
    반환 session_start 는 첫 봉의 실제 시작 시각이며, session_end 미지정 시 상한은 없다.
    롤링 윈도 기준 range.period_high/low 와 달리 여기 고저는 당일 세션 실제 고저라,
    윈도가 세션 일부만 덮어도 장중 극단값을 놓치지 않는다. session_complete=False 면
    윈도가 세션 시작까지 못 닿아 고저가 불완전하다는 뜻.
    """
    if not candles:
        return None
    session, complete = _select_session(candles, session_start, session_end)
    if not session:
        return None
    return {
        "session_start": _minute_start(session[0]["timestamp"]).isoformat(),
        "bars_in_session": len(session),
        "session_high": _r(max(c["high"] for c in session)),
        "session_low": _r(min(c["low"] for c in session)),
        "session_complete": complete,
    }


# --- 마이크로구조/위험 사실 대시보드 (순수, 점수 없음) ------------------------
def _trade_flow(trades: list[dict[str, Any]]) -> dict[str, Any]:
    rows = []
    for t in trades or []:
        p, v = _f(t.get("price")), _f(t.get("volume"))
        if p is None or v is None:
            continue
        rows.append((t.get("timestamp") or "", p, v))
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

    up, lo, lp = (
        _f(limits.get("upperLimitPrice")),
        _f(limits.get("lowerLimitPrice")),
        _f(last_price),
    )
    limit: dict[str, Any] = {}
    if up and lp:
        limit["pct_to_upper"] = _r((up / lp - 1) * 100, 2)
        limit["near_upper"] = (lp / up) >= 0.97
    if lo and lp:
        limit["pct_to_lower"] = _r((lp / lo - 1) * 100, 2)
        limit["near_lower"] = (lp / lo) <= 1.03
    facts["limit"] = limit or {"note": "가격제한 없음(해외 등)"}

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


# --- 캔들/캘린더 캐시 (rate-limit 완화; 닫힌 봉/캘린더만, 라이브는 항상 신선) ------
# 기본은 인메모리 dict(휘발성). db_path 설정 시 SQLite 파일에 영속(opt-in, 아래 CandleCache).
_MAX_PAGES = 10  # 캐시 역방향 페이지네이션 가드(200*10=2000봉)
_CANDLE_RETENTION = 7 * 86400.0  # 디스크 보존창(초). 이보다 오래 미재조회된 봉은 prune.

_CANDLE_SCHEMA = """
CREATE TABLE {table}(
  symbol TEXT NOT NULL, interval TEXT NOT NULL, instant TEXT NOT NULL,
  timestamp TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL,
  volume REAL, fetched_at REAL,
  PRIMARY KEY (symbol, interval, instant)
)
"""


class _SqliteStore:
    """닫힌 봉/캘린더의 SQLite 영속 저장소(stdlib sqlite3, 의존성 0).

    CandleCache 의 파일 모드에서만 쓰인다. 동기 호출/단일 장수 연결이며 모든 SQL/직렬화/prune
    를 여기 가둔다(파일 모드 신규 실패 모드 격리). 손상 파일이면 __init__ 에서 예외 → 호출자 폴백.
    """

    def __init__(
        self, db_path: str, retention_seconds: float = _CANDLE_RETENTION
    ) -> None:
        self._conn = sqlite3.connect(db_path)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")  # 다중 프로세스 공존
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._initialize_schema()
        except BaseException:
            self._conn.close()  # also release locks if schema migration is interrupted
            raise
        self._retention = retention_seconds

    def _initialize_schema(self) -> None:
        """Atomically migrate legacy source-string keys, keeping local-date labels.

        Validation, alias reconciliation and the table swap share one transaction.
        A malformed entry or interrupt rolls back the entire migration. Stop old
        server versions before sharing the upgraded database with new processes.
        """
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            columns = {
                row[1] for row in self._conn.execute("PRAGMA table_info(candles)")
            }
            if not columns:
                self._conn.execute(_CANDLE_SCHEMA.format(table="candles"))
            elif "instant" not in columns:
                rows = self._conn.execute(
                    "SELECT symbol, interval, timestamp, open, high, low, close, volume, fetched_at "
                    "FROM candles ORDER BY fetched_at, timestamp"
                ).fetchall()
                migrated: dict[tuple[str, str, str], tuple[Any, ...]] = {}
                for symbol, interval, timestamp, o, h, low, c, volume, fetched in rows:
                    candle = {
                        "timestamp": timestamp,
                        "open": o,
                        "high": h,
                        "low": low,
                        "close": c,
                        "volume": volume,
                    }
                    _normalize_candles([candle])
                    if _f(fetched) is None:
                        raise ValueError("Legacy candle fetched_at must be finite")
                    key = (symbol, interval, _candle_key(candle))
                    record = (*key, timestamp, o, h, low, c, volume, fetched)
                    previous = migrated.get(key)
                    if (
                        previous is not None
                        and previous[-1] == fetched
                        and previous[4:9] != record[4:9]
                    ):
                        raise ValueError(
                            "Conflicting legacy candle aliases have no newer observation"
                        )
                    migrated[key] = record
                self._conn.execute(_CANDLE_SCHEMA.format(table="candles_migrating"))
                self._conn.executemany(
                    "INSERT INTO candles_migrating VALUES(?,?,?,?,?,?,?,?,?,?)",
                    migrated.values(),
                )
                self._conn.execute("DROP TABLE candles")
                self._conn.execute("ALTER TABLE candles_migrating RENAME TO candles")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS calendar("
                "market TEXT PRIMARY KEY, payload TEXT, fetched_at REAL)"
            )

    def load_candles(self, symbol: str, interval: str) -> list[dict[str, Any]]:
        cur = self._conn.execute(
            "SELECT timestamp, open, high, low, close, volume, instant FROM candles "
            "WHERE symbol=? AND interval=? ORDER BY instant",
            (symbol, interval),
        )
        rows = cur.fetchall()
        candles = [
            {
                "timestamp": r[0],
                "open": r[1],
                "high": r[2],
                "low": r[3],
                "close": r[4],
                "volume": r[5],
            }
            for r in rows
        ]
        for candle, row in zip(candles, rows):
            if _candle_key(candle) != row[6]:
                raise ValueError(
                    "Stored candle timestamp disagrees with its UTC identity"
                )
        return _normalize_candles(candles)

    def upsert_candles(
        self, symbol: str, interval: str, bars: list[dict[str, Any]], now: float
    ) -> None:
        bars = _normalize_candles(bars)
        self._conn.executemany(
            "INSERT INTO candles(symbol,interval,timestamp,open,high,low,close,volume,fetched_at,instant) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(symbol,interval,instant) DO UPDATE SET "
            "timestamp=excluded.timestamp, open=excluded.open, high=excluded.high, low=excluded.low, "
            "close=excluded.close, volume=excluded.volume, fetched_at=excluded.fetched_at",
            [
                (
                    symbol,
                    interval,
                    b["timestamp"],
                    b["open"],
                    b["high"],
                    b["low"],
                    b["close"],
                    b["volume"],
                    now,
                    _candle_key(b),
                )
                for b in bars
            ],
        )
        # 절대 기준 prune(상대 축출 금지: 다중 프로세스 경합 회피)
        self._conn.execute(
            "DELETE FROM candles WHERE fetched_at < ?", (now - self._retention,)
        )
        self._conn.commit()

    def replace_snapshot(
        self,
        symbol: str,
        interval: str,
        expected: list[dict[str, Any]],
        replacement: list[dict[str, Any]],
        now: float,
    ) -> bool:
        """Compare-and-swap a whole series in one SQLite transaction.

        Compare the actual values, not an in-process counter: independent MCP
        processes must not publish a snapshot based on superseded disk data.
        No database lock is held while awaiting HTTP pages.
        """
        replacement = _normalize_candles(replacement)
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if self.load_candles(symbol, interval) != expected:
                return False
            if replacement == expected:
                return True
            self._conn.execute(
                "DELETE FROM candles WHERE symbol=? AND interval=?", (symbol, interval)
            )
            self.upsert_candles(symbol, interval, replacement, now)
        return True

    def delete_series(self, symbol: str, interval: str) -> None:
        self._conn.execute(
            "DELETE FROM candles WHERE symbol=? AND interval=?", (symbol, interval)
        )
        self._conn.commit()

    def load_calendar(self, market: str) -> tuple[Any, float] | None:
        cur = self._conn.execute(
            "SELECT payload, fetched_at FROM calendar WHERE market=?", (market,)
        )
        row = cur.fetchone()
        if row is None:
            return None
        return json.loads(row[0]), row[1]

    def save_calendar(self, market: str, payload: Any, now: float) -> None:
        self._conn.execute(
            "INSERT INTO calendar(market,payload,fetched_at) VALUES(?,?,?) "
            "ON CONFLICT(market) DO UPDATE SET payload=excluded.payload, "
            "fetched_at=excluded.fetched_at",
            (market, json.dumps(payload), now),
        )
        self._conn.commit()

    def close(self) -> None:
        """SQLite 연결을 닫는다(idempotent). GC 폴백에 기대지 않고 명시적으로 해제."""
        self._conn.close()


class _SnapshotConflict(Exception):
    """A peer published different data while this request was collecting pages."""


class CandleCache:
    """확정(닫힌) 캔들과 시장 캘린더의 캐시(서버 수명 1개).

    확정 봉은 정정 여부를 확인해 보관하고 라이브 봉은 저장하지 않는다. 동일 시리즈의
    조회는 직렬화하고, 완성된 스냅샷만 게시한다. SQLite 공유 시에는 원본 값 비교로
    다른 프로세스의 갱신을 감지한다. 캘린더는 market 별 TTL이다.

    기본은 인메모리 dict(휘발성, 현행). db_path 가 주어지면(opt-in) 닫힌 봉/캘린더를 SQLite
    파일에 write-through 하고 최초 접근 시 로드해 재시작 후에도 재사용한다. dict 가 인프로세스
    단일 진실원(핫 패스)이고 SQLite 는 영속 사이드카다. 연결/스키마 실패/손상 시 로그 후 인메모리로
    폴백한다(분석은 절대 막지 않음). 캘린더 TTL 은 wall-clock(`now` 주입) 기준이라 재시작 후에도 유효.
    """

    def __init__(
        self,
        max_bars: int = 2000,
        max_series: int = 64,
        calendar_ttl: float = 1800.0,
        db_path: str | None = None,
        retention_seconds: float = _CANDLE_RETENTION,
        *,
        lazy: bool = False,
    ) -> None:
        if max_bars < 1 or max_series < 1:
            raise ValueError("Cache capacities must be positive")
        self._series_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._candles: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._calendar: dict[str, tuple[Any, float]] = {}
        self._max_bars = max_bars
        self._max_series = max_series
        self._calendar_ttl = calendar_ttl
        self._db_path = db_path
        self._retention_seconds = retention_seconds
        self._store: _SqliteStore | None = None
        if not lazy:
            self.open()

    def open(self) -> None:
        """Open persistence on startup, including a reused server's next lifespan."""
        if self._store is None and self._db_path is not None:
            try:
                self._store = _SqliteStore(self._db_path, self._retention_seconds)
            except Exception as exc:  # 손상/권한 등 → 인메모리 폴백
                logger.warning("캔들 캐시 SQLite 비활성(인메모리 폴백): %s", exc)

    def series_lock(self, symbol: str, interval: str) -> asyncio.Lock:
        key = (symbol, interval)
        lock = self._series_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._series_locks[key] = lock
        return lock

    def snapshot(self, symbol: str, interval: str) -> list[dict[str, Any]]:
        """Read a baseline before HTTP begins; refresh independent-process disk changes."""
        if self._store is not None:
            try:
                return self._store.load_candles(symbol, interval)
            except Exception as exc:
                logger.warning("캔들 스냅샷 로드 실패(인메모리 전환): %s", exc)
                self.close()
        return list(self.get_candles(symbol, interval))

    def publish(
        self,
        symbol: str,
        interval: str,
        expected: list[dict[str, Any]],
        replacement: list[dict[str, Any]],
    ) -> None:
        """Publish once; a conflict restarts the request instead of mixing generations."""
        replacement = _normalize_candles(replacement)[-self._max_bars :]
        if self._store is not None:
            try:
                if not self._store.replace_snapshot(
                    symbol, interval, expected, replacement, time.time()
                ):
                    raise _SnapshotConflict
            except _SnapshotConflict:
                raise
            except Exception as exc:
                logger.warning("캔들 스냅샷 저장 실패(인메모리 전환): %s", exc)
                self.close()
        elif self.get_candles(symbol, interval) != expected:
            raise _SnapshotConflict
        self._remember_series((symbol, interval), replacement)

    def get_candles(self, symbol: str, interval: str) -> list[dict[str, Any]]:
        key = (symbol, interval)
        if key not in self._candles and self._store is not None:
            try:
                loaded = self._store.load_candles(symbol, interval)
            except Exception as exc:
                logger.warning("캔들 캐시 로드 실패(%s/%s): %s", symbol, interval, exc)
                loaded = []
            if loaded:
                self._remember_series(key, loaded)
        return self._candles.get(key, [])

    def _remember_series(
        self, key: tuple[str, str], bars: list[dict[str, Any]]
    ) -> None:
        """Apply the same memory bounds to fresh data and disk restoration."""
        bars = _normalize_candles(bars)
        if key not in self._candles:
            while len(self._candles) >= self._max_series:
                self._candles.pop(next(iter(self._candles)))
        self._candles[key] = bars[-self._max_bars :]

    def extend_candles(
        self, symbol: str, interval: str, bars: list[dict[str, Any]]
    ) -> None:
        key = (symbol, interval)
        bars = _normalize_candles(bars)
        out = _normalize_candles(self._candles.get(key, []) + bars)
        self._remember_series(key, out)
        if self._store is not None and bars:
            try:
                self._store.upsert_candles(symbol, interval, bars, time.time())
            except Exception as exc:  # 영속 실패는 비치명(인메모리는 이미 갱신됨)
                logger.warning("캔들 캐시 영속 실패(%s/%s): %s", symbol, interval, exc)

    def invalidate(self, symbol: str, interval: str) -> None:
        """해당 시리즈를 인메모리/디스크에서 폐기(조정가격 재조정 감지 시)."""
        self._candles.pop((symbol, interval), None)
        if self._store is not None:
            try:
                self._store.delete_series(symbol, interval)
            except Exception as exc:
                logger.warning(
                    "캔들 캐시 무효화 실패(%s/%s): %s", symbol, interval, exc
                )

    def get_calendar(self, market: str, now: float) -> Any | None:
        hit = self._calendar.get(market)
        if hit is None and self._store is not None:
            try:
                hit = self._store.load_calendar(market)
            except Exception as exc:
                logger.warning("캘린더 캐시 로드 실패(%s): %s", market, exc)
                hit = None
            if hit is not None:
                self._calendar[market] = hit
        if hit is not None and now - hit[1] < self._calendar_ttl:
            return hit[0]
        return None

    def set_calendar(self, market: str, payload: Any, now: float) -> None:
        self._calendar[market] = (payload, now)
        if self._store is not None:
            try:
                self._store.save_calendar(market, payload, now)
            except Exception as exc:
                logger.warning("캘린더 캐시 영속 실패(%s): %s", market, exc)

    def close(self) -> None:
        """SQLite 연결을 닫는다. 인메모리 모드(db_path 미설정)면 no-op."""
        if self._store is not None:
            self._store.close()
            self._store = None


def _merge_for_lookback(
    cached_closed: list[dict[str, Any]],
    fresh_page: list[dict[str, Any]],
    lookback: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """(시각순 고유 봉, 신규/정정 확정 봉, 과거 조회 기준시각)을 반환한다.

    최신 시각의 봉은 중복 출현해도 라이브로 취급해 저장하지 않는다. 이미 확정된 최신
    봉보다 늦지 않은 페이지는 지연 응답으로 간주해 무시한다. 가격 기준 혼합을 막는
    일관성 검사는 호출자가 담당한다. 순수 함수(네트워크 없음).
    """
    cached_closed = _normalize_candles(cached_closed)
    fresh = _normalize_candles(fresh_page)
    if _snapshot_is_stale(cached_closed, fresh):
        fresh = []
    closed_fresh = fresh[:-1]
    merged = {_candle_key(c): c for c in cached_closed}
    closed_to_add = [c for c in closed_fresh if merged.get(_candle_key(c)) != c]
    for c in fresh:
        merged[_candle_key(c)] = c
    available = [merged[key] for key in sorted(merged)]
    result = available[-lookback:]
    need_before = (
        available[0]["timestamp"] if available and len(available) < lookback else None
    )
    return result, closed_to_add, need_before


def _snapshot_is_stale(
    cached_closed: list[dict[str, Any]], fresh_page: list[dict[str, Any]]
) -> bool:
    """A page cannot make an already-confirmed bar live again."""
    return bool(cached_closed and fresh_page) and max(
        _candle_key(c) for c in fresh_page
    ) <= max(_candle_key(c) for c in cached_closed)


def _overlap_consistent(
    cached_closed: list[dict[str, Any]], fresh_page: list[dict[str, Any]]
) -> bool | None:
    """겹치는 모든 확정 봉의 OHLC가 일치하는지 검사한다.

    어느 봉이든 가격이 달라지면 재조정 범위를 알 수 없으므로 캐시를 폐기하고 재구성한다.
    거래량만 달라지면 전체 가격 시리즈는 유지하고 _merge_for_lookback이 정정값을 저장한다.
    None은 확정 봉의 겹침이 없어 가격 기준을 검증할 수 없음을 뜻한다.
    """
    if not cached_closed or not fresh_page:
        return None
    fresh = _normalize_candles(fresh_page)
    fresh_by_ts = {_candle_key(c): c for c in fresh[:-1]}
    matched = False
    for c in cached_closed:
        f = fresh_by_ts.get(_candle_key(c))
        if f is not None:
            matched = True
            if any(c[key] != f[key] for key in ("open", "high", "low", "close")):
                return False
    return True if matched else None


# --- fetch (httpx, 순수 계산과 분리) ------------------------------------------
def _error_detail(resp: httpx.Response) -> str:
    """토스 에러 엔벨로프(ApiError{code,message,requestId})를 LLM 친화 메시지로.

    생성 툴(OpenAPITool)이 에러 바디를 노출하는 것과 일관되게, 분석 툴도 원인을 드러낸다.
    바디에 requestId 가 없으면 overview.md 안내대로 응답 헤더 추적 ID로 폴백한다.
    """
    try:
        err = resp.json().get("error")
    except Exception:
        err = None
    if isinstance(err, dict):
        rid = (
            err.get("requestId")
            or resp.headers.get("referenceId")
            or resp.headers.get("x-amz-cf-id")
        )
        return (
            f"토스 API {resp.status_code} [{err.get('code')}] "
            f"{err.get('message')} (requestId={rid})"
        )
    return f"토스 API {resp.status_code}: {resp.text[:200]}"


async def _result(
    client: httpx.AsyncClient, path: str, params: dict[str, Any] | None = None
) -> Any:
    resp = await client.get(path, params=params)
    if resp.is_error:
        raise ToolError(_error_detail(resp))
    data = resp.json()
    return data.get("result", data) if isinstance(data, dict) else data


async def _fetch_candles(
    client: httpx.AsyncClient,
    symbol: str,
    interval: str,
    lookback: int,
    cache: CandleCache | None = None,
) -> list[dict[str, Any]]:
    if cache is not None:
        return await _fetch_candles_cached(client, symbol, interval, lookback, cache)
    candles: dict[str, dict[str, Any]] = {}
    async with aclosing(_candle_pages(client, symbol, interval)) as pages:
        async for batch in pages:
            candles.update({_candle_key(c): c for c in batch})
            if len(candles) >= lookback:
                break
    return [candles[key] for key in sorted(candles)][-lookback:]


async def _candle_pages(
    client: httpx.AsyncClient, symbol: str, interval: str
) -> AsyncGenerator[list[dict[str, Any]], None]:
    """One validated, bounded cursor protocol for cached and uncached requests.

    An empty/filtered page is not an end marker: only an absent/null cursor is.
    Callers may stop once enough valid bars are collected. If more are needed,
    cursor cycles and the page budget are errors, never partial-success signals.
    """
    before: str | None = None
    oldest: str | None = None
    visited: set[str] = set()
    for _ in range(_MAX_PAGES + 1):
        params: dict[str, Any] = {
            "symbol": symbol,
            "interval": interval,
            "count": 200,
            "adjusted": True,
        }
        if before is not None:
            params["before"] = before
        try:
            res = await _result(client, "/api/v1/candles", params)
            if not isinstance(res, dict) or not isinstance(res.get("candles"), list):
                raise ValueError("Candle page must contain a candles array")
            cursor = res.get("nextBefore")
            if cursor is not None and (
                not isinstance(cursor, str) or not cursor.strip()
            ):
                raise ValueError("Candle nextBefore must be a nonempty string or null")
            parsed = parse_candles(res["candles"])
        except ValueError as exc:
            raise ToolError(f"잘못된 캔들 데이터: {exc}") from exc
        # Backward pages may overlap but must not rewrite any earlier page,
        # including a live bar or the overlap between two historical pages.
        if oldest is not None:
            parsed = [c for c in parsed if _candle_key(c) < oldest]
        if parsed:
            oldest = _candle_key(parsed[0])
        yield parsed
        if cursor is None:
            return
        if cursor in visited:
            raise ToolError("캔들 페이지 커서가 반복되어 조회를 완료할 수 없습니다.")
        visited.add(cursor)
        before = cursor  # Preserve the vendor's cursor verbatim.
    raise ToolError("캔들 페이지 조회 한도를 초과해 조회를 완료할 수 없습니다.")


async def _fetch_candles_cached(
    client: httpx.AsyncClient,
    symbol: str,
    interval: str,
    lookback: int,
    cache: CandleCache,
) -> list[dict[str, Any]]:
    """Serialize one series, stage complete pages, then publish one checked snapshot."""
    async with cache.series_lock(symbol, interval):
        for _ in range(3):
            try:
                return await _collect_candle_snapshot(
                    client, symbol, interval, lookback, cache
                )
            except _SnapshotConflict:
                # A separate cache/process committed during HTTP. Never write the
                # old pages into its new series; start again from a fresh baseline.
                continue
    raise ToolError(
        "캔들 캐시가 다른 요청에서 계속 변경되어 조회를 완료하지 못했습니다. 다시 조회하세요."
    )


async def _collect_candle_snapshot(
    client: httpx.AsyncClient,
    symbol: str,
    interval: str,
    lookback: int,
    cache: CandleCache,
) -> list[dict[str, Any]]:
    baseline = cache.snapshot(symbol, interval)
    fresh: list[dict[str, Any]] = []
    closed: dict[str, dict[str, Any]] = {}
    result: list[dict[str, Any]] = []
    async with aclosing(_candle_pages(client, symbol, interval)) as pages:
        async for batch in pages:
            if not batch:
                continue
            if not fresh:
                fresh = batch
                if _snapshot_is_stale(baseline, fresh):
                    cache.publish(symbol, interval, baseline, baseline)
                    return baseline[-lookback:]
                cached = baseline
                if cached and _overlap_consistent(cached, fresh) is not True:
                    cached = []
                closed = {_candle_key(c): c for c in cached}
                closed.update({_candle_key(c): c for c in fresh[:-1]})
            else:
                # Overlap must not persist the live bar or replace fresh-page values.
                closed.update(
                    {
                        _candle_key(c): c
                        for c in batch
                        if _candle_key(c) < _candle_key(fresh[0])
                    }
                )
            result, _, need_before = _merge_for_lookback(
                list(closed.values()), fresh, lookback
            )
            if need_before is None:
                break
    if not fresh:
        cache.publish(symbol, interval, baseline, baseline)
        return baseline[-lookback:]
    # Publish only after complete pagination or enough valid data, never on error.
    cache.publish(
        symbol,
        interval,
        baseline,
        [closed[key] for key in sorted(closed)],
    )
    return result


async def _session_anchor(
    client: httpx.AsyncClient,
    symbol: str,
    candles: list[dict[str, Any]],
    requested: str,
    cache: CandleCache | None = None,
    *,
    now: float | None = None,
) -> tuple[str | None, str | None, str | None, str | None]:
    """선택 세션 윈도를 시장 캘린더로 해석한다 → (start, end, name, active_name).

    US 종목만 캘린더 앵커. 명시 세션을 해석할 수 없으면 오류를 반환하며 다른 세션으로
    대체하지 않는다. auto에서만 KR/결측/호출 실패 시 갭 휴리스틱으로 폴백한다.
    숫자가 섞인 티커는 종목 정보로 시장을 확인한다(예: KR 0101N0).
    auto는 최신 분봉의 소속 세션, 명시 세션은 현재 시각 이전에 시작한 최신 인스턴스다.
    active_name은 데이터 지연 여부와 무관하게 현재 시각 기준이다. now는 epoch 초.
    """

    def unavailable(
        reason: str, active: str | None = None
    ) -> tuple[None, None, None, str | None]:
        if requested != "auto":
            raise ToolError(
                f"요청한 US 세션({requested})을 확인할 수 없습니다: {reason}. "
                "다른 세션 데이터로 대체하지 않습니다."
            )
        return None, None, None, active

    if not candles and requested == "auto":
        return None, None, None, None
    if symbol.isdigit():
        return unavailable("국내 종목에는 session=auto를 사용하세요")
    if any(char.isdigit() for char in symbol):
        # 영문이 포함됐다는 이유만으로 US 로 분류하면 국내 종목에 잘못된 세션이 적용된다.
        # 모호한 심볼만 조회하므로 일반 US 티커에는 추가 요청이 없다.
        try:
            stocks = await _result(client, "/api/v1/stocks", {"symbols": symbol})
        except Exception:
            return unavailable("종목의 시장을 조회하지 못했습니다")
        if not isinstance(stocks, list) or not any(
            isinstance(stock, dict)
            and str(stock.get("symbol", "")).upper() == symbol.upper()
            and stock.get("currency") == "USD"
            for stock in stocks
        ):
            return unavailable("US 종목으로 확인되지 않았습니다")
    now = time.time() if now is None else now
    wall_clock = datetime.fromtimestamp(now, timezone.utc)
    try:
        cal = cache.get_calendar("US", now) if cache is not None else None
        fetched = cal is None
        if fetched:
            cal = await _result(client, "/api/v1/market-calendar/US", {})
        windows = _session_windows(cal)
        # 분봉은 종료 시각 표기다. 명시 세션은 봉이 전혀 없어도 실제 현재 시각으로 선택한다.
        reference = (
            _minute_start(candles[-1]["timestamp"])
            if requested == "auto"
            else wall_clock
        )
        chosen, _ = _resolve_session(windows, reference, requested)
        _, active = _resolve_session(windows, wall_clock, "auto")
        if fetched and windows and cache is not None:
            cache.set_calendar("US", cal, now)
    except Exception:
        return unavailable("유효한 시장 캘린더를 조회하지 못했습니다")
    if chosen is None:
        return unavailable("캘린더에 해당 세션 구간이 없습니다", active)
    return chosen["start"], chosen["end"], chosen["name"], active


def _session_in_progress(start: str | None, end: str | None, now: float) -> bool | None:
    """같은 이름의 전일 세션과 구별하여 해당 [start, end) 인스턴스를 판정한다."""
    if start is None or end is None:
        return None
    reference = datetime.fromtimestamp(now, timezone.utc)
    return _parse_ts(start) <= reference < _parse_ts(end)


# --- 등록 --------------------------------------------------------------------
def register_analytics(
    mcp: FastMCP,
    client: httpx.AsyncClient,
    db_path: str | None = None,
    *,
    cache: CandleCache | None = None,
) -> CandleCache:
    """읽기 전용 분석 툴을 등록하고 소유자가 종료 시 닫아야 하는 캐시를 반환한다.

    서버 수명주기가 관리하는 cache를 주입할 수 있다. 독립 등록 시 db_path로 생성한다.
    """
    if cache is None:
        cache = CandleCache(db_path=db_path)

    @mcp.tool(annotations=_READ_ONLY)
    async def analyze_indicators(
        symbol: _SYMBOL,
        interval: Annotated[
            Literal["1m", "1d"],
            Field(
                description="봉 단위: 1d=일봉(중기 추세), "
                "1m=분봉(장중, 세션 앵커: 당일 세션 전체를 덮어 분석)."
            ),
        ] = "1d",
        lookback: Annotated[
            int,
            Field(
                ge=30,
                le=252,
                description="가져올 봉 수(30~252). 52주 고저 근사는 1d+252. "
                "interval=1d 에만 적용된다. 1m 은 lookback 을 무시하고 "
                "당일 세션 전체(약 1,500봉)를 덮는다.",
            ),
        ] = 120,
        session: Annotated[
            Literal["auto", "day", "pre", "regular", "after"],
            Field(
                description="1m 세션 선택: auto=최신 분봉이 속한 세션, "
                "day/pre/regular/after=현재 시각 이전에 시작한 최신 US 해당 세션. interval=1m 에만 적용. "
                "지표 대시보드는 롤링 윈도라 session 과 무관하게 동일하고, session.* 와 VWAP 만 선택 세션을 반영한다. "
                "명시 세션을 해석할 수 없으면 다른 세션으로 대체하지 않고 오류를 반환한다."
            ),
        ] = "auto",
    ) -> dict[str, Any]:
        """기술적 지표 대시보드(EMA/MACD/ADX/SuperTrend/RSI/Stochastic/Bollinger/ATR/OBV/MFI 등).

        가격/거래량을 정확히 계산해 값으로 반환하며, 매매 판단은 하지 않는다(해석은 호출자).

        interval=1m 은 당일 세션 전체를 가져와 분석하고 `session`(session_start/
        bars_in_session/session_high/session_low/session_complete)을 함께 반환한다.
        US 는 거의 24h 연속 거래라 갭으로 세션을 못 가르므로 시장 캘린더의 선택 세션 시작을
        앵커하고(KR 은 야간 갭 휴리스틱), session_complete=False 면 윈도가 세션 시작까지
        못 닿아 고저가 불완전함을 뜻한다. 표준 관례대로 지표 자체는 세션마다 리셋하지 않는
        롤링 윈도로 계산하므로(차트 플랫폼과 동일), 장중 실제 고저는 롤링 윈도의 range 가
        아니라 session_high/low 를 참조해야 한다.
        """
        if interval == "1m":
            candles = await _fetch_candles(client, symbol, "1m", _INTRADAY_BARS, cache)
            now = time.time()
            start, end, name, active = await _session_anchor(
                client, symbol, candles, session, cache, now=now
            )
            sess = session_context(candles, start, end)
            if sess is not None:
                sess = {
                    "name": name,
                    **sess,
                    "in_progress": _session_in_progress(start, end, now),
                }
            else:
                sess = {
                    "name": name,
                    "session_start": None,
                    "bars_in_session": 0,
                    "session_high": None,
                    "session_low": None,
                    "session_complete": False,
                    "in_progress": _session_in_progress(start, end, now),
                }
            return {
                "symbol": symbol,
                "interval": interval,
                "requested_session": session,
                "active_session": active,
                "session_resolution": "calendar"
                if name is not None
                else "gap_heuristic"
                if candles
                else "no_data",
                **compute_indicators(candles),
                "session": sess,
            }
        candles = await _fetch_candles(client, symbol, interval, lookback, cache)
        return {"symbol": symbol, "interval": interval, **compute_indicators(candles)}

    @mcp.tool(annotations=_READ_ONLY)
    async def intraday_vwap(
        symbol: _SYMBOL,
        session: Annotated[
            Literal["auto", "day", "pre", "regular", "after"],
            Field(
                description="세션 선택: auto=최신 분봉이 속한 세션, "
                "day/pre/regular/after=현재 시각 이전에 시작한 최신 US 해당 세션. "
                "해당 세션에 데이터가 없으면 이전 날짜 봉으로 대체하지 않는다. "
                "명시 세션의 캘린더 해석 실패는 오류이며, 추정 폴백은 auto에만 허용한다."
            ),
        ] = "auto",
    ) -> dict[str, Any]:
        """장중 세션 기준 VWAP(거래량가중평균가)과 현재가 괴리율.

        US 는 시장 캘린더로 선택 세션(`session`)의 시작에 앵커하고, KR 은 야간 갭을 세션 경계로
        앵커한다. session_complete=False 면 윈도가 세션 시작까지 못 닿아 VWAP 가 세션 일부만
        반영함을 뜻한다. active_session 은 현재 열린 세션(KR/폴백 시 null).
        """
        candles = await _fetch_candles(client, symbol, "1m", _INTRADAY_BARS, cache)
        now = time.time()
        start, end, name, active = await _session_anchor(
            client, symbol, candles, session, cache, now=now
        )
        res = compute_vwap(candles, start, end)
        out: dict[str, Any] = {
            "symbol": symbol,
            "requested_session": session,
            "active_session": active,
            "name": name,
            "session_resolution": "calendar"
            if name is not None
            else "gap_heuristic"
            if candles
            else "no_data",
        }
        if res is not None:
            out.update(res)
            out["in_progress"] = _session_in_progress(start, end, now)
        else:
            # candles 는 있으나 선택 세션 윈도에 봉이 0개(직전 인스턴스가 fetch 윈도 밖)면 name 이 잡힌다.
            # candles 자체가 없으면 name=None. 두 경우 모두 키 집합을 동일하게 유지한다.
            out.update(
                {
                    "vwap": None,
                    "last_price": None,
                    "deviation_pct": None,
                    "bars_in_session": 0,
                    "session_start": None,
                    "session_complete": False,
                    "in_progress": _session_in_progress(start, end, now),
                    "note": "선택 세션에 봉 없음(윈도 밖)"
                    if name is not None
                    else "데이터 없음",
                }
            )
        return out

    @mcp.tool(annotations=_READ_ONLY)
    async def get_market_signals(symbol: _SYMBOL) -> dict[str, Any]:
        """호재/악재 판단에 쓰는 **데이터 파생 신호 사실 대시보드**(점수화하지 않음).

        경고(투자위험/경고/과열/정리매매)/KR 거래정지/상하한가 근접/호가 불균형/체결 흐름/거래량 급증을
        구조화해 반환한다. 호재/악재 분류는 호출자(LLM)가 한다. 뉴스가 아니다.

        부분 실패 내성: 7개 엔드포인트를 병렬 호출하고, 일부가 실패해도 성공한 신호만 모아 반환하며
        실패 항목은 `unavailable` 에 표기한다(US/KR 엔드포인트 거동 차이/일시 오류에 강건).
        """
        results = await asyncio.gather(
            _result(client, f"/api/v1/stocks/{symbol}/warnings"),
            _result(client, "/api/v1/stocks", {"symbols": symbol}),
            _result(client, "/api/v1/price-limits", {"symbol": symbol}),
            _result(client, "/api/v1/prices", {"symbols": symbol}),
            _result(client, "/api/v1/orderbook", {"symbol": symbol}),
            _result(client, "/api/v1/trades", {"symbol": symbol, "count": 50}),
            _fetch_candles(client, symbol, "1d", 20, cache),
            return_exceptions=True,
        )
        unavailable: list[str] = []

        def _ok(value: Any, name: str, default: Any) -> Any:
            if isinstance(value, Exception):
                unavailable.append(name)
                return default
            return value

        warnings = _ok(results[0], "warnings", [])
        stocks = _ok(results[1], "stocks", [])
        limits = _ok(results[2], "price_limits", {})
        prices = _ok(results[3], "prices", [])
        orderbook = _ok(results[4], "orderbook", {})
        trades = _ok(results[5], "trades", [])
        ctx = _ok(results[6], "candles", [])

        kr_detail = stocks[0].get("koreanMarketDetail") if stocks else None
        last_price = prices[0].get("lastPrice") if prices else None
        facts = summarize_microstructure(
            warnings=warnings,
            kr_detail=kr_detail,
            last_price=last_price,
            limits=limits,
            orderbook=orderbook,
            trades=trades,
            volume_ctx=_volume_context(ctx),
        )
        if unavailable:
            facts["unavailable"] = unavailable
        return {"symbol": symbol, **facts}

    return cache
