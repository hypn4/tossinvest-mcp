"""Cache integrity regressions: delayed snapshots, corrections and disk restoration."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from tossinvest_mcp.analytics import (
    CandleCache,
    _fetch_candles_cached,
    _merge_for_lookback,
    _overlap_consistent,
    compute_vwap,
)


def bar(minute: int, price: float = 10.0, volume: float = 1.0) -> dict[str, Any]:
    return {
        "timestamp": f"2026-09-16T09:{minute:02d}:00-04:00",
        "open": price,
        "high": price,
        "low": price,
        "close": price,
        "volume": volume,
    }


def raw(candle: dict[str, Any]) -> dict[str, Any]:
    return {
        "timestamp": candle["timestamp"],
        **{f"{key}Price": str(candle[key]) for key in ("open", "high", "low", "close")},
        "volume": str(candle["volume"]),
    }


@pytest.mark.parametrize("last_minute", [32, 33])
def test_delayed_snapshot_never_duplicates_or_overwrites_confirmed_bars(
    last_minute: int,
) -> None:
    cached = [bar(31, 10.0), bar(32, 20.0), bar(33, 100.0)]
    delayed = [bar(31, 10.0), bar(last_minute, 999.0)]
    result, updates, _ = _merge_for_lookback(cached, delayed, 10)
    assert result == cached
    assert updates == []
    vwap = compute_vwap(result)
    assert vwap is not None
    assert vwap["bars_in_session"] == 3
    assert vwap["last_price"] == 100.0
    assert vwap["vwap"] == pytest.approx(43.3333)


def test_duplicate_live_timestamp_is_never_persisted() -> None:
    latest = bar(33, 30.0)
    result, updates, _ = _merge_for_lookback([bar(31)], [bar(32), latest, latest], 10)
    assert [item["timestamp"] for item in result] == [
        bar(31)["timestamp"],
        bar(32)["timestamp"],
        latest["timestamp"],
    ]
    assert updates == [bar(32)]


@pytest.mark.parametrize("change", [{"close": 12.0}, {"volume": 5.0}])
def test_existing_corrected_bars_are_persistable_updates(
    change: dict[str, float],
) -> None:
    original = bar(31)
    corrected = {**original, **change}
    result, updates, _ = _merge_for_lookback(
        [original, bar(32)], [corrected, bar(32), bar(33)], 10
    )
    assert result[0] == corrected
    assert updates == [corrected]


def test_price_consistency_checks_all_overlapping_closed_bars() -> None:
    cached = [bar(31), bar(32)]
    assert _overlap_consistent(cached, [bar(31, 12.0), bar(32), bar(33)]) is False
    assert _overlap_consistent(cached, [bar(31, volume=5.0), bar(32), bar(33)]) is True


@pytest.mark.parametrize("correction", ["price", "volume"])
async def test_corrections_survive_next_page_and_server_restart(
    tmp_path: Path,
    correction: str,
) -> None:
    path = str(tmp_path / "candles.db")
    corrected = bar(31, 12.0) if correction == "price" else bar(31, volume=5.0)
    pages = [
        [corrected, bar(32), bar(33)],
        [bar(32), bar(33), bar(34)],
    ]
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        assert "before" not in request.url.params
        rows = pages[requests]
        requests += 1
        return httpx.Response(
            200,
            json={
                "result": {"candles": [raw(row) for row in rows], "nextBefore": None}
            },
        )

    with closing(CandleCache(db_path=path)) as cache:
        cache.extend_candles("AAPL", "1m", [bar(30), bar(31), bar(32)])
        result: list[dict[str, Any]] = []
        async with httpx.AsyncClient(
            base_url="https://api.test", transport=httpx.MockTransport(handler)
        ) as client:
            for _ in range(2):
                result = await _fetch_candles_cached(client, "AAPL", "1m", 10, cache)
                assert (
                    next(
                        row
                        for row in result
                        if row["timestamp"] == corrected["timestamp"]
                    )
                    == corrected
                )
        if correction == "price":
            # Unknown adjustment scope: rebuild history rather than mix price bases.
            assert bar(30) not in result
        else:
            assert bar(30) in result
    with closing(CandleCache(db_path=path)) as restored:
        persisted = restored.get_candles("AAPL", "1m")
        assert (
            next(row for row in persisted if row["timestamp"] == corrected["timestamp"])
            == corrected
        )
        assert bar(34) not in persisted  # latest/live bar is not cached
    assert requests == 2


@pytest.mark.parametrize(
    "delayed",
    [
        [bar(31, 99.0), bar(32, 99.0)],
        [bar(28, 99.0), bar(29, 99.0)],
    ],
)
async def test_delayed_page_cannot_invalidate_newer_cache_or_page_its_old_cursor(
    delayed: list[dict[str, Any]],
) -> None:
    cached = [bar(31), bar(32), bar(33)]
    cache = CandleCache()
    cache.extend_candles("AAPL", "1m", cached)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert "before" not in request.url.params
        return httpx.Response(
            200,
            json={
                "result": {
                    "candles": [raw(row) for row in delayed],
                    "nextBefore": "old-cursor",
                }
            },
        )

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handler)
    ) as client:
        result = await _fetch_candles_cached(client, "AAPL", "1m", 10, cache)
    assert result == cached
    assert cache.get_candles("AAPL", "1m") == cached
    assert calls == 1


def test_disk_restoration_obeys_memory_capacity_without_deleting_persisted_data(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "many-series.db")
    with closing(CandleCache(db_path=path)) as original:
        for symbol in ("A", "B", "C", "D"):
            original.extend_candles(symbol, "1m", [bar(31)])
    with closing(CandleCache(db_path=path, max_series=2)) as restored:
        for symbol in ("A", "B", "C", "D", "A"):
            assert restored.get_candles(symbol, "1m") == [bar(31)]
            assert len(restored._candles) <= 2
        restored.extend_candles("E", "1m", [bar(31)])
        assert len(restored._candles) <= 2
    with closing(CandleCache(db_path=path)) as restarted:
        for symbol in ("A", "B", "C", "D", "E"):
            assert restarted.get_candles(symbol, "1m") == [bar(31)]
