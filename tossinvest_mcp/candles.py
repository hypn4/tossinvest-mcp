"""Validated immutable candle values; retain display timestamps and cache UTC identity."""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from tossinvest_mcp.timestamps import utc_key

_CANDLE_KEYS = ("openPrice", "highPrice", "lowPrice", "closePrice", "volume")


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


_FIELDS = ("timestamp", "open", "high", "low", "close", "volume")


@dataclass(frozen=True, slots=True, eq=False)
class Candle(Mapping[str, Any]):
    """Read-only Mapping keeps wire-compatible field access without revalidating.

    Equality follows Mapping semantics. UTC identity is internal; iteration retains
    only source fields, so dict(candle) never changes a daily bar's display date.
    """

    timestamp: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    instant: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        for name in _FIELDS[1:]:
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or _f(value) is None:
                raise ValueError(f"Candle {name} must be a finite number")
            object.__setattr__(self, name, float(value))
        if self.volume < 0:
            raise ValueError("Candle volume must be nonnegative")
        object.__setattr__(self, "instant", utc_key(self.timestamp))

    def __getitem__(self, key: str) -> Any:
        if key not in _FIELDS:
            raise KeyError(key)
        return getattr(self, key)

    def __iter__(self) -> Iterator[str]:
        return iter(_FIELDS)

    def __len__(self) -> int:
        return len(_FIELDS)


CandleInput = Sequence[Mapping[str, Any]]


def _candle_key(candle: Mapping[str, Any]) -> str:
    return (
        candle.instant
        if isinstance(candle, Candle)
        else utc_key(candle.get("timestamp"))
    )


def _normalize_candles(candles: CandleInput) -> list[Candle]:
    """Copy and validate external records once; reuse immutable internal records."""
    if not isinstance(candles, (list, tuple)) or any(
        not isinstance(c, Mapping) for c in candles
    ):
        raise ValueError("Candles must be a list of objects")
    indexed: dict[str, Candle] = {}
    for row in candles:
        if isinstance(row, Candle):
            candle = row
        else:
            values: dict[str, Any] = {key: row.get(key) for key in _FIELDS}
            candle = Candle(**values)
        indexed[candle.instant] = candle
    return [indexed[key] for key in sorted(indexed)]


def parse_candles(rows: list[dict[str, Any]]) -> list[Candle]:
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


def _snapshot_is_stale(cached_closed: CandleInput, fresh_page: CandleInput) -> bool:
    """A page cannot make an already-confirmed bar live again."""
    return bool(cached_closed and fresh_page) and max(
        _candle_key(c) for c in fresh_page
    ) <= max(_candle_key(c) for c in cached_closed)


def _overlap_consistent(
    cached_closed: CandleInput, fresh_page: CandleInput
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
