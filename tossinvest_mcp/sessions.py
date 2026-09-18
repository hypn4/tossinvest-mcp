"""Pure market-session selection and summaries; no HTTP or persistence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from tossinvest_mcp.candles import Candle, CandleInput, _normalize_candles, _r
from tossinvest_mcp.timestamps import timestamp_datetime

_US_SESSIONS = ("dayMarket", "preMarket", "regularMarket", "afterMarket")


_SESSION_ALIAS = {
    "day": "dayMarket",
    "pre": "preMarket",
    "regular": "regularMarket",
    "after": "afterMarket",
}


def _parse_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Candle timestamp must have an explicit UTC offset")
        return value
    return timestamp_datetime(value)


def _minute_start(timestamp: Any) -> datetime:
    """OpenAPI 분봉 timestamp 는 종료 시각: [timestamp - 1분, timestamp)."""
    return _parse_ts(timestamp) - timedelta(minutes=1)


def _session_bars(candles: CandleInput) -> list[Candle]:
    """최근 세션 분봉만 반환. 30분 초과 갭을 세션 경계로 본다.

    분봉 간격을 표본에서 추정하면 희소 데이터의 야간 갭 자체가 기준 간격이 되어
    전일 봉이 섞인다. 고정 임계를 사용하되, 장중 무거래 구간도 나뉠 수 있는 휴리스틱이다.
    KR 등 진짜 야간 갭이 있는 시장에서 동작한다. 거의 24시간 연속 거래되는 US 는 갭이
    없어 경계를 못 찾으므로(전체 반환), 이때는 _resolve_session 으로 정규장 시작을
    명시 앵커해야 한다(_select_session 참조).
    """
    return _gap_session(_normalize_candles(candles))


def _gap_session(candles: list[Candle]) -> list[Candle]:
    if len(candles) < 2:
        return candles
    times = [_parse_ts(c["timestamp"]) for c in candles]
    boundary = 0
    for i in range(1, len(times)):
        if times[i] - times[i - 1] > timedelta(minutes=30):
            boundary = i
    return candles[boundary:]


def _select_session(
    candles: CandleInput,
    session_start: str | None = None,
    session_end: str | None = None,
) -> tuple[list[Candle], bool]:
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
    session = _gap_session(candles)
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
            if sess is None:
                continue  # A missing/null session is a legitimate non-trading window.
            if not isinstance(sess, dict) or not all(
                isinstance(sess.get(key), str) and sess[key]
                for key in ("startTime", "endTime")
            ):
                raise ValueError(
                    "Calendar session must contain both startTime and endTime"
                )
            # A valid previous day must not hide a partially corrupt current day.
            start = _parse_ts(sess["startTime"])
            end = _parse_ts(sess["endTime"])
            if end <= start:
                raise ValueError("Calendar session end must be later than its start")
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


def session_context(
    candles: CandleInput,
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


def _session_in_progress(start: str | None, end: str | None, now: float) -> bool | None:
    """같은 이름의 전일 세션과 구별하여 해당 [start, end) 인스턴스를 판정한다."""
    if start is None or end is None:
        return None
    reference = datetime.fromtimestamp(now, timezone.utc)
    return _parse_ts(start) <= reference < _parse_ts(end)


@dataclass(frozen=True, slots=True)
class SessionSelection:
    """One policy result shared by both intraday tools."""

    requested: str
    start: str | None
    end: str | None
    name: str | None
    active: str | None
    now: float

    @property
    def in_progress(self) -> bool | None:
        return _session_in_progress(self.start, self.end, self.now)

    def metadata(self, has_data: bool) -> dict[str, Any]:
        return {
            "requested_session": self.requested,
            "active_session": self.active,
            "session_resolution": "calendar"
            if self.name is not None
            else "gap_heuristic"
            if has_data
            else "no_data",
        }
