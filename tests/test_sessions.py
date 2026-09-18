"""Behavioral tests for sessions."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from tests.factories import candle as make_candle
from tossinvest_mcp import sessions
from tossinvest_mcp.sessions import (
    _resolve_session,
    _session_bars,
    _session_windows,
    session_context,
)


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


def test_vwap_session_anchoring() -> None:
    # 전일 세션(야간 갭) 봉은 제외되어야 한다
    prev = [
        {
            "timestamp": f"2026-06-01T09:0{i}:00+09:00",
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.0,
            "volume": 9999.0,
        }
        for i in range(2)
    ]
    assert len(_session_bars(prev + _vwap_bars())) == 3


def test_session_context_excludes_prior_session() -> None:
    # 전일 세션의 극단 고저(9999/0.1)는 당일 세션 컨텍스트에서 제외되어야 한다.
    prev = [
        {
            "timestamp": f"2026-06-01T09:0{i}:00+09:00",
            "open": 1.0,
            "high": 9999.0,
            "low": 0.1,
            "close": 1.0,
            "volume": 1.0,
        }
        for i in range(2)
    ]
    cur = [
        {
            # API timestamp 는 09:00 시작 분봉의 종료 시각(09:01).
            "timestamp": f"2026-06-02T09:0{i + 1}:00+09:00",
            "open": 10.0,
            "high": 12.0 + i,
            "low": 9.0 - i,
            "close": 10.0,
            "volume": 100.0,
        }
        for i in range(3)
    ]
    ctx = session_context(prev + cur)
    assert ctx is not None
    assert ctx["bars_in_session"] == 3
    assert ctx["session_start"] == "2026-06-02T09:00:00+09:00"
    assert ctx["session_high"] == 14.0  # 당일 최고(12+2), 9999 아님
    assert ctx["session_low"] == 7.0  # 당일 최저(9-2), 0.1 아님


def test_session_context_empty_returns_none() -> None:
    assert session_context([]) is None


def test_session_bars_threshold_20min_no_split_40min_split() -> None:
    # 임계 max(step*5, 1800s)=30분. step=1분일 때 20분 갭은 미분리, 40분 갭은 분리.
    def bar(t: str) -> dict[str, Any]:
        return {
            "timestamp": t,
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 1.0,
        }

    base = [bar(f"2026-06-02T09:0{i}:00+09:00") for i in range(3)]  # step=1분
    assert len(_session_bars(base + [bar("2026-06-02T09:22:00+09:00")])) == 4  # 20분 갭
    assert len(_session_bars(base + [bar("2026-06-02T09:42:00+09:00")])) == 1  # 40분 갭


_CAL = {
    "previousBusinessDay": {
        "regularMarket": {
            "startTime": "2026-06-02T22:30:00+09:00",
            "endTime": "2026-06-03T05:00:00+09:00",
        }
    },
    "today": {
        "regularMarket": {
            "startTime": "2026-06-03T22:30:00+09:00",
            "endTime": "2026-06-04T05:00:00+09:00",
        }
    },
    "nextBusinessDay": {"regularMarket": None},
}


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


def test_session_windows_collects_and_sorts() -> None:
    w = _session_windows(_CAL4)
    assert [x["name"] for x in w] == [
        "dayMarket",
        "preMarket",
        "regularMarket",
        "afterMarket",  # 전일 4
        "dayMarket",
        "preMarket",
        "regularMarket",  # 당일 3(after=None 제외)
    ]
    assert w[0]["start"] == "2026-06-02T09:00:00+09:00"
    assert w[3]["end"] == "2026-06-03T08:50:00+09:00"


@pytest.mark.parametrize(
    "session",
    [
        {},
        {"startTime": "2026-09-16T09:30:00-04:00"},
        {"endTime": "2026-09-16T16:00:00-04:00"},
        [],
        {"startTime": "2026-09-16T09:30:00-04:00", "endTime": None},
    ],
)
def test_partial_session_is_not_treated_as_a_holiday(session: Any) -> None:
    with pytest.raises(ValueError, match="Calendar"):
        _session_windows({**_CAL, "today": {"regularMarket": session}})


def test_session_windows_skips_nondict_and_missing() -> None:
    assert _session_windows(None) == []
    assert (
        _session_windows(
            {
                "today": None,
                "previousBusinessDay": {"regularMarket": None},
                "nextBusinessDay": {},
            }
        )
        == []
    )


def test_resolve_session_active_when_ref_in_window() -> None:
    chosen, active = _resolve_session(
        _session_windows(_CAL4), "2026-06-03T03:50:00+09:00", "auto"
    )
    assert active == "regularMarket"  # 03:50 은 전일 정규장(22:30~05:00) 안
    assert chosen is not None
    assert chosen["name"] == "regularMarket"
    assert chosen["start"] == "2026-06-02T22:30:00+09:00"


def test_resolve_session_auto_falls_back_to_recent_when_no_active() -> None:
    # 08:55 는 애프터(08:50 종료)~데이(09:00 시작) 사이 공백 → active 없음 → 직전 시작 세션
    chosen, active = _resolve_session(
        _session_windows(_CAL4), "2026-06-03T08:55:00+09:00", "auto"
    )
    assert active is None
    assert chosen is not None
    assert chosen["name"] == "afterMarket"
    assert chosen["start"] == "2026-06-03T05:00:00+09:00"


def test_resolve_session_explicit_picks_latest_started() -> None:
    # 당일 데이마켓 10:00 에 regular 선택 → 당일 정규장(22:30) 미개장 → 전일 정규장
    chosen, active = _resolve_session(
        _session_windows(_CAL4), "2026-06-03T10:00:00+09:00", "regular"
    )
    assert active == "dayMarket"  # 10:00 은 당일 데이마켓 활성
    assert chosen is not None
    assert chosen["start"] == "2026-06-02T22:30:00+09:00"


def test_resolve_session_explicit_missing_returns_none() -> None:
    cal = {
        "today": {
            "regularMarket": {
                "startTime": "2026-06-03T22:30:00+09:00",
                "endTime": "2026-06-04T05:00:00+09:00",
            }
        }
    }
    chosen, _ = _resolve_session(
        _session_windows(cal), "2026-06-03T10:00:00+09:00", "after"
    )
    assert chosen is None


def test_resolve_session_regular_anchor_matches_legacy() -> None:
    # 구 _pick_session_start 대체: ref 가 전일 정규장 안 → 전일 정규장 시작
    chosen, _ = _resolve_session(
        _session_windows(_CAL), "2026-06-03T03:50:00+09:00", "regular"
    )
    assert chosen is not None
    assert chosen["start"] == "2026-06-02T22:30:00+09:00"


def test_resolve_session_none_when_no_regular() -> None:
    cal = {"previousBusinessDay": {"regularMarket": None}, "today": {}}
    chosen, _ = _resolve_session(
        _session_windows(cal), "2026-06-03T03:50:00+09:00", "regular"
    )
    assert chosen is None


def test_session_context_calendar_anchor_excludes_pre_session() -> None:
    # 정규장 시작(22:30) 이전 프리장 봉(극단 9999/0.1)은 세션 고저에서 제외되어야 한다.
    pre = [
        {
            "timestamp": f"2026-06-02T21:0{i}:00+09:00",
            "open": 1.0,
            "high": 9999.0,
            "low": 0.1,
            "close": 1.0,
            "volume": 1.0,
        }
        for i in range(2)
    ]
    reg = [
        {
            "timestamp": f"2026-06-02T22:3{i + 1}:00+09:00",
            "open": 10.0,
            "high": 12.0 + i,
            "low": 9.0 - i,
            "close": 10.0,
            "volume": 100.0,
        }
        for i in range(3)
    ]
    ctx = session_context(pre + reg, session_start="2026-06-02T22:30:00+09:00")
    assert ctx is not None
    assert ctx["bars_in_session"] == 3
    assert ctx["session_high"] == 14.0  # 9999(프리장) 제외
    assert ctx["session_low"] == 7.0
    assert ctx["session_complete"] is True  # 데이터가 정규장 시작 이전(21:0x)까지 닿음


def test_session_context_flags_incomplete_when_window_misses_open() -> None:
    # 모든 봉이 정규장 시작 이후 → 시작 이전 데이터 없음 → 조용한 잘림 대신 미완 플래그.
    reg = [
        {
            "timestamp": f"2026-06-02T23:0{i}:00+09:00",
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0,
            "volume": 100.0,
        }
        for i in range(3)
    ]
    ctx = session_context(reg, session_start="2026-06-02T22:30:00+09:00")
    assert ctx is not None
    assert ctx["session_complete"] is False


def test_select_session_end_bound_excludes_after_session() -> None:
    # 결함 A: 정규장 [22:30,05:00) 윈도가 종료(05:00) 이후 애프터마켓 봉을 제외
    reg = [
        {
            "timestamp": f"2026-06-02T23:0{i}:00+09:00",
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0,
            "volume": 100.0,
        }
        for i in range(2)
    ]
    after = [
        {
            "timestamp": "2026-06-03T05:30:00+09:00",
            "open": 10.0,
            "high": 99.0,
            "low": 1.0,
            "close": 10.0,
            "volume": 100.0,
        }
    ]
    ctx = session_context(
        reg + after,
        session_start="2026-06-02T22:30:00+09:00",
        session_end="2026-06-03T05:00:00+09:00",
    )
    assert ctx is not None
    assert ctx["bars_in_session"] == 2  # 애프터 봉 제외
    assert ctx["session_high"] == 11.0  # 99(애프터) 아님


def test_select_session_blend_fix_excludes_prev_regular() -> None:
    # 결함 B: 데이마켓 [09:00,17:00) 선택 시 전일 정규장 봉 미포함
    prev_reg = [
        {
            "timestamp": "2026-06-02T23:00:00+09:00",
            "open": 10.0,
            "high": 88.0,
            "low": 1.0,
            "close": 10.0,
            "volume": 100.0,
        }
    ]
    day = [
        {
            "timestamp": f"2026-06-03T10:0{i}:00+09:00",
            "open": 10.0,
            "high": 12.0 + i,
            "low": 9.0,
            "close": 10.0,
            "volume": 100.0,
        }
        for i in range(2)
    ]
    ctx = session_context(
        prev_reg + day,
        session_start="2026-06-03T09:00:00+09:00",
        session_end="2026-06-03T17:00:00+09:00",
    )
    assert ctx is not None
    assert ctx["bars_in_session"] == 2
    assert ctx["session_high"] == 13.0  # 88(전일 정규장) 아님


def test_select_session_end_none_keeps_legacy_behavior() -> None:
    # session_end 미지정 → 현행(상한 없음) 동작 유지(후방호환)
    reg = [
        {
            "timestamp": f"2026-06-02T23:0{i}:00+09:00",
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0,
            "volume": 100.0,
        }
        for i in range(2)
    ]
    after = [
        {
            "timestamp": "2026-06-03T05:30:00+09:00",
            "open": 10.0,
            "high": 99.0,
            "low": 1.0,
            "close": 10.0,
            "volume": 100.0,
        }
    ]
    ctx = session_context(reg + after, session_start="2026-06-02T22:30:00+09:00")
    assert ctx is not None
    assert ctx["bars_in_session"] == 3  # 상한 없음 → 애프터 포함(현행)


def bar(timestamp: str, price: float = 10.0) -> dict[str, Any]:
    return make_candle(timestamp, price, 1.0)


@pytest.mark.parametrize("minutes", [20, 30, 31, 600, 1051])
def test_sparse_minute_gaps_do_not_use_overnight_as_sampling_interval(
    minutes: int,
) -> None:
    first = datetime.fromisoformat("2026-09-15T15:30:00+09:00")
    candles = [
        bar(first.isoformat(), 100.0),
        bar((first + timedelta(minutes=minutes)).isoformat()),
    ]
    context = sessions.session_context(candles)
    assert context is not None
    assert context["bars_in_session"] == (1 if minutes > 30 else 2)
    assert context["session_high"] == (10.0 if minutes > 30 else 100.0)


@pytest.mark.parametrize("count", [0, 1])
def test_sparse_zero_or_one_bar_unchanged(count: int) -> None:
    candles = [bar("2026-09-16T09:01:00+09:00")][:count]
    assert sessions._session_bars(candles) == candles


@pytest.mark.parametrize(
    "end", ["invalid", "2026-09-16T09:30:00-04:00", "2026-09-16T09:29:00-04:00"]
)
def test_session_windows_validate_both_ends_before_caching(end: str) -> None:
    payload = {
        "today": {
            "regularMarket": {
                "startTime": "2026-09-16T09:30:00-04:00",
                "endTime": end,
            }
        }
    }
    with pytest.raises(ValueError):
        _session_windows(payload)
