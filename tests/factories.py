"""Small valid test-data factories; invalid tests override only the target field."""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from tossinvest_mcp.candle_cache import CandleCache, _SqliteStore
from tossinvest_mcp.candles import CandleInput
from tossinvest_mcp.config import Settings


def candle(
    timestamp: Any, price: float = 10.0, volume: float = 1.0, **overrides: Any
) -> dict[str, Any]:
    return {
        "timestamp": timestamp,
        "open": price,
        "high": price,
        "low": price,
        "close": price,
        "volume": volume,
        **overrides,
    }


def raw(candle: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "timestamp": candle["timestamp"],
        "volume": str(candle["volume"]),
        **{f"{key}Price": str(candle[key]) for key in ("open", "high", "low", "close")},
    }


def settings(**overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "client_id": "test-id",
        "client_secret": "test-secret",
        **overrides,
    }
    return Settings(**data)


async def seed_cache(
    cache: CandleCache, symbol: str, interval: str, bars: CandleInput
) -> None:
    baseline = await cache.snapshot(symbol, interval)
    await cache.publish(symbol, interval, baseline, list(baseline) + list(bars))


def seed_store(
    store: _SqliteStore,
    symbol: str,
    interval: str,
    bars: CandleInput,
    now: float | None = None,
) -> None:
    baseline = store.load_candles(symbol, interval)
    assert store.replace_snapshot(
        symbol,
        interval,
        baseline,
        list(baseline) + list(bars),
        time.time() if now is None else now,
    )


def bar_series(
    prices: list[float],
    volumes: list[float] | None = None,
    *,
    start: str = "2026-09-16T09:01:00+09:00",
    step: timedelta = timedelta(minutes=1),
    volume: float = 100.0,
) -> list[dict[str, Any]]:
    beginning = datetime.fromisoformat(start)
    return [
        candle(
            (beginning + i * step).isoformat(),
            price,
            volumes[i] if volumes is not None else volume,
        )
        for i, price in enumerate(prices)
    ]
