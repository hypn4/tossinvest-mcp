"""Behavioral tests for candle cache."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx2
import pytest

from tests.factories import candle as make_candle
from tests.factories import raw, seed_cache, seed_store
from tossinvest_mcp.analytics import _fetch_candles
from tossinvest_mcp.candle_cache import CandleCache, _SqliteStore
from tossinvest_mcp.candles import _overlap_consistent


def _bar(ts: str, high: float = 1.0, low: float = 1.0) -> dict[str, Any]:
    return make_candle(ts, 1.0, 1.0, high=high, low=low)


async def test_candle_cache_publication_deduplicates_and_sorts() -> None:
    c = CandleCache()
    (
        await seed_cache(
            c,
            "AAPL",
            "1m",
            [_bar("2026-06-02T10:01:00+09:00"), _bar("2026-06-02T10:00:00+09:00")],
        )
    )
    (
        await seed_cache(
            c,
            "AAPL",
            "1m",
            [_bar("2026-06-02T10:01:00+09:00"), _bar("2026-06-02T10:02:00+09:00")],
        )
    )
    got = await c.snapshot("AAPL", "1m")
    assert [b["timestamp"] for b in got] == [
        "2026-06-02T10:00:00+09:00",
        "2026-06-02T10:01:00+09:00",
        "2026-06-02T10:02:00+09:00",
    ]


async def test_candle_cache_caps_oldest() -> None:
    c = CandleCache(max_bars=3)
    (
        await seed_cache(
            c, "AAPL", "1m", [_bar(f"2026-06-02T10:0{i}:00+09:00") for i in range(5)]
        )
    )
    got = await c.snapshot("AAPL", "1m")
    assert len(got) == 3
    assert got[0]["timestamp"] == "2026-06-02T10:02:00+09:00"  # 오래된 것 폐기


async def test_candle_cache_empty_key_returns_list() -> None:
    assert (await CandleCache().snapshot("NONE", "1m")) == []


async def test_candle_cache_evicts_oldest_series() -> None:
    c = CandleCache(max_series=2)
    (await seed_cache(c, "A", "1m", [_bar("2026-06-02T10:00:00+09:00")]))
    (await seed_cache(c, "B", "1m", [_bar("2026-06-02T10:00:00+09:00")]))
    (
        await seed_cache(c, "C", "1m", [_bar("2026-06-02T10:00:00+09:00")])
    )  # 새 시리즈 → 가장 오래된 A 폐기
    assert (await c.snapshot("A", "1m")) == []
    assert (await c.snapshot("B", "1m")) != []
    assert (await c.snapshot("C", "1m")) != []


async def test_candle_cache_calendar_ttl() -> None:
    c = CandleCache(calendar_ttl=100.0)
    (await c.set_calendar("US", {"today": {}}, now=1000.0))
    assert (await c.get_calendar("US", now=1050.0)) == {"today": {}}  # TTL 내
    assert (await c.get_calendar("US", now=1101.0)) is None  # 만료
    assert (await c.get_calendar("KR", now=1050.0)) is None  # 미설정


async def test_fetch_candles_reuses_history() -> None:
    from tossinvest_mcp.analytics import _fetch_candles

    # 페이지 A(before 없음): 10:00..10:09(끝=라이브). 페이지 B(before=10:00): 09:50..09:59.
    page_a = [
        {
            "timestamp": f"2026-06-02T10:0{i}:00+09:00",
            "openPrice": "1",
            "highPrice": "1",
            "lowPrice": "1",
            "closePrice": "1",
            "volume": "1",
        }
        for i in range(10)
    ]
    page_b = [
        {
            "timestamp": f"2026-06-02T09:5{i}:00+09:00",
            "openPrice": "1",
            "highPrice": "1",
            "lowPrice": "1",
            "closePrice": "1",
            "volume": "1",
        }
        for i in range(10)
    ]
    calls = {"n": 0}

    def handler(req: httpx2.Request) -> httpx2.Response:
        calls["n"] += 1
        before = req.url.params.get("before")
        if before:  # 역방향: 과거 페이지 B, 더 이상 없음
            return httpx2.Response(
                200, json={"result": {"candles": page_b, "nextBefore": None}}
            )
        return httpx2.Response(  # 최신 페이지 A + 과거 커서
            200,
            json={
                "result": {
                    "candles": page_a,
                    "nextBefore": "2026-06-02T10:00:00+09:00",
                }
            },
        )

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    cache = CandleCache()
    try:
        r1 = await _fetch_candles(client, "AAPL", "1m", 15, cache)
        first = calls["n"]
        r2 = await _fetch_candles(client, "AAPL", "1m", 15, cache)
        second = calls["n"] - first
    finally:
        await client.aclose()

    assert first == 2  # 최신 1 + 역방향 1
    assert second == 1  # 2번째는 최신 페이지만(과거는 캐시)
    assert len(r1) == 15 and len(r2) == 15
    assert r1[-1]["timestamp"] == "2026-06-02T10:09:00+09:00"  # 라이브 신선
    assert [b["timestamp"] for b in r1] == [b["timestamp"] for b in r2]  # 동일 결과


async def test_fetch_candles_refreshes_live_bar() -> None:
    from tossinvest_mcp.analytics import _fetch_candles

    state = {"close": "100"}

    def handler(req: httpx2.Request) -> httpx2.Response:
        if req.url.params.get("before"):
            return httpx2.Response(
                200, json={"result": {"candles": [], "nextBefore": None}}
            )
        candles = [
            {
                "timestamp": "2026-06-02T10:00:00+09:00",
                "openPrice": "1",
                "highPrice": "1",
                "lowPrice": "1",
                "closePrice": "1",
                "volume": "1",
            },
            {
                "timestamp": "2026-06-02T10:01:00+09:00",
                "openPrice": "1",
                "highPrice": "1",
                "lowPrice": "1",
                "closePrice": state["close"],
                "volume": "1",
            },  # 라이브 봉
        ]
        return httpx2.Response(
            200, json={"result": {"candles": candles, "nextBefore": None}}
        )

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    cache = CandleCache()
    try:
        r1 = await _fetch_candles(client, "AAPL", "1m", 2, cache)
        state["close"] = "200"  # 라이브 봉 가격 변동
        r2 = await _fetch_candles(client, "AAPL", "1m", 2, cache)
    finally:
        await client.aclose()

    assert r1[-1]["close"] == 100.0
    assert r2[-1]["close"] == 200.0  # 라이브 봉은 매번 신선: 캐시 stale 아님


async def test_fetch_candles_grows_lookback_across_calls() -> None:
    from tossinvest_mcp.analytics import _fetch_candles

    def day(d: int) -> str:
        return f"2026-06-{d:02d}T00:00:00+09:00"

    def row(d: int) -> dict[str, Any]:
        return {
            "timestamp": day(d),
            "openPrice": "1",
            "highPrice": "1",
            "lowPrice": "1",
            "closePrice": "1",
            "volume": "1",
        }

    page_a = [row(d) for d in range(10, 15)]  # 06-10..06-14 (최신, 끝=라이브)
    page_b = [row(d) for d in range(5, 10)]  # 06-05..06-09 (과거)
    calls = {"n": 0}

    def handler(req: httpx2.Request) -> httpx2.Response:
        calls["n"] += 1
        if req.url.params.get("before"):
            return httpx2.Response(
                200, json={"result": {"candles": page_b, "nextBefore": None}}
            )
        return httpx2.Response(
            200, json={"result": {"candles": page_a, "nextBefore": day(10)}}
        )

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    cache = CandleCache()
    try:
        small = await _fetch_candles(client, "AAPL", "1d", 3, cache)
        n_small = calls["n"]
        large = await _fetch_candles(client, "AAPL", "1d", 8, cache)
        n_large = calls["n"] - n_small
    finally:
        await client.aclose()

    assert len(small) == 3 and n_small == 1  # 최신 페이지로 충분
    assert len(large) == 8 and n_large == 2  # 최신 1 + 역방향 1(과거 보충)


def _cbar(ts: str, close: float = 10.0) -> dict[str, Any]:
    return make_candle(ts, close, 100.0, open=10.0, high=11.0, low=9.0)


async def test_candle_cache_persists_closed_bars_across_instances(
    tmp_path: Any, closing: Any
) -> None:
    db = str(tmp_path / "c.db")
    bars = [_cbar(f"2026-06-02T22:3{i}:00+09:00", close=10.0 + i) for i in range(3)]
    c1 = closing(CandleCache(db_path=db))
    (await seed_cache(c1, "AAPL", "1m", bars))
    c2 = closing(CandleCache(db_path=db))  # 재시작 시뮬: 디스크에서 로드
    assert (await c2.snapshot("AAPL", "1m")) == bars


async def test_candle_cache_db_none_stays_pure_dict() -> None:
    c1 = CandleCache()
    (await seed_cache(c1, "AAPL", "1m", [_cbar("2026-06-02T22:30:00+09:00")]))
    assert (await CandleCache().snapshot("AAPL", "1m")) == []  # 인메모리 → 영속 안 됨


async def test_candle_cache_calendar_persists_with_wall_clock_ttl(
    tmp_path: Any, closing: Any
) -> None:
    db = str(tmp_path / "c.db")
    (
        await closing(CandleCache(db_path=db, calendar_ttl=100.0)).set_calendar(
            "US", {"today": {"x": 1}}, now=1000.0
        )
    )
    c2 = closing(CandleCache(db_path=db, calendar_ttl=100.0))
    assert (await c2.get_calendar("US", now=1050.0)) == {
        "today": {"x": 1}
    }  # TTL 내, 디스크 로드
    assert (await c2.get_calendar("US", now=1200.0)) is None  # TTL 만료


async def test_candle_cache_empty_publication_clears_disk(
    tmp_path: Any, closing: Any
) -> None:
    db = str(tmp_path / "c.db")
    c = closing(CandleCache(db_path=db))
    (await seed_cache(c, "AAPL", "1m", [_cbar("2026-06-02T22:30:00+09:00")]))
    (await c.publish("AAPL", "1m", await c.snapshot("AAPL", "1m"), []))
    assert (await closing(CandleCache(db_path=db)).snapshot("AAPL", "1m")) == []


async def test_candle_cache_corrupt_db_falls_back_to_memory(tmp_path: Any) -> None:
    db = tmp_path / "c.db"
    db.write_text("not a sqlite database")
    c = CandleCache(db_path=str(db))  # 예외 없이 dict 폴백
    (await seed_cache(c, "AAPL", "1m", [_cbar("2026-06-02T22:30:00+09:00")]))
    assert len(await c.snapshot("AAPL", "1m")) == 1  # 인메모리로 정상 동작


def test_sqlite_store_prunes_by_retention(tmp_path: Any, closing: Any) -> None:
    from tossinvest_mcp.candle_cache import _SqliteStore

    s = closing(_SqliteStore(str(tmp_path / "c.db"), retention_seconds=10.0))
    old = "2026-06-02T09:31:00+09:00"
    new = "2026-06-02T09:32:00+09:00"
    seed_store(s, "AAPL", "1m", [_cbar(old)], now=1000.0)
    seed_store(s, "MSFT", "1m", [_cbar(new)], now=1100.0)  # fetched_at<1090 prune
    assert s.load_candles("AAPL", "1m") == []
    assert [b["timestamp"] for b in s.load_candles("MSFT", "1m")] == [new]


def test_sqlite_store_close_releases_connection(tmp_path: Any) -> None:
    import sqlite3

    from tossinvest_mcp.candle_cache import _SqliteStore

    s = _SqliteStore(str(tmp_path / "c.db"))
    s.close()
    s.close()  # idempotent
    with pytest.raises(sqlite3.ProgrammingError):
        s.load_candles("AAPL", "1m")  # 닫힌 연결 사용은 실패해야 한다


def test_candle_cache_close_without_store_is_noop() -> None:
    CandleCache().close()  # 인메모리 모드(연결 없음)에서도 안전


def test_overlap_consistent_detects_readjustment() -> None:
    from tossinvest_mcp.candles import _overlap_consistent

    def candle(minute: int, close: float = 10.0) -> dict[str, Any]:
        return _cbar(f"2026-06-02T09:{minute:02d}:00+09:00", close=close)

    cached = [candle(1, close=10.0), candle(2, close=20.0)]
    assert _overlap_consistent(cached, [candle(2, close=20.0), candle(3)]) is True
    assert _overlap_consistent(cached, [candle(2, close=999.0), candle(3)]) is False
    assert _overlap_consistent(cached, [candle(9), candle(10)]) is None
    assert _overlap_consistent([], [candle(2)]) is None


async def test_fetch_candles_invalidates_on_readjustment(
    tmp_path: Any, closing: Any
) -> None:
    from tossinvest_mcp.analytics import _fetch_candles

    db = str(tmp_path / "c.db")
    stale = closing(CandleCache(db_path=db))  # 이전 세션이 저장한(조정 전, close=10) 봉
    (
        await seed_cache(
            stale,
            "AAPL",
            "1m",
            [
                _cbar("2026-06-02T22:30:00+09:00", close=10.0),
                _cbar("2026-06-02T22:31:00+09:00", close=10.0),
            ],
        )
    )
    cache = closing(CandleCache(db_path=db))  # 새 세션: 디스크에서 로드

    def row(ts: str) -> dict[str, Any]:
        return {
            "timestamp": ts,
            "openPrice": "5",
            "highPrice": "5",
            "lowPrice": "5",
            "closePrice": "5",
            "volume": "100",
        }

    def handler(req: httpx2.Request) -> httpx2.Response:
        if req.url.params.get("before"):  # 역방향
            return httpx2.Response(
                200,
                json={
                    "result": {
                        "candles": [row("2026-06-02T22:29:00+09:00")],
                        "nextBefore": None,
                    }
                },
            )
        # 최신 페이지: 같은 ts 를 재조정값(close 5, 저장된 10과 불일치)으로 + 라이브봉
        return httpx2.Response(
            200,
            json={
                "result": {
                    "candles": [
                        row("2026-06-02T22:31:00+09:00"),
                        row("2026-06-02T22:32:00+09:00"),
                    ],
                    "nextBefore": "cur",
                }
            },
        )

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    try:
        result = await _fetch_candles(client, "AAPL", "1m", 3, cache)
    finally:
        await client.aclose()
    closes = [b["close"] for b in result]
    assert 10.0 not in closes  # 재조정 감지 → 조정 전(10) 폐기
    assert all(c == 5.0 for c in closes)  # fresh 조정값만


async def test_fetch_candles_invalidates_on_no_overlap_in_memory() -> None:
    # 인메모리(db_path 없음) 경로에서도, 캐시와 최신 페이지가 겹치지 않으면(예: 같은 세션
    # 내 >3.3h 뒤 재조회) 가드가 캐시를 폐기하고 fresh 기준 연속 윈도로 재구성한다.
    from tossinvest_mcp.analytics import _fetch_candles

    cache = CandleCache()  # 인메모리
    (
        await seed_cache(
            cache,
            "AAPL",
            "1m",
            [
                _cbar("2026-06-03T09:30:00+09:00", close=10.0),
                _cbar("2026-06-03T09:31:00+09:00", close=10.0),
            ],
        )
    )

    def row(ts: str) -> dict[str, Any]:
        return {
            "timestamp": ts,
            "openPrice": "5",
            "highPrice": "5",
            "lowPrice": "5",
            "closePrice": "5",
            "volume": "100",
        }

    def handler(req: httpx2.Request) -> httpx2.Response:
        if req.url.params.get("before"):
            return httpx2.Response(
                200,
                json={
                    "result": {
                        "candles": [row("2026-06-03T13:58:00+09:00")],
                        "nextBefore": None,
                    }
                },
            )
        return httpx2.Response(
            200,
            json={
                "result": {
                    "candles": [
                        row("2026-06-03T13:59:00+09:00"),
                        row("2026-06-03T14:00:00+09:00"),
                    ],
                    "nextBefore": "cur",
                }
            },
        )

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    try:
        result = await _fetch_candles(client, "AAPL", "1m", 3, cache)
    finally:
        await client.aclose()
    ts = [b["timestamp"] for b in result]
    assert "2026-06-03T09:30:00+09:00" not in ts  # 겹침 없는 아침 봉 폐기
    assert all("T13:" in t or "T14:" in t for t in ts)  # fresh 기준 연속


async def test_fetch_candles_empty_fresh_preserves_cache(
    tmp_path: Any, closing: Any
) -> None:
    # API 가 일시적으로 빈 응답(candles: [])을 줘도 영속 캐시를 파괴하지 않고 서빙해야 한다.
    from tossinvest_mcp.analytics import _fetch_candles

    db = str(tmp_path / "c.db")
    cache = closing(CandleCache(db_path=db))
    (
        await seed_cache(
            cache,
            "AAPL",
            "1m",
            [
                _cbar("2026-06-03T09:30:00+09:00"),
                _cbar("2026-06-03T09:31:00+09:00"),
            ],
        )
    )

    def handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, json={"result": {"candles": [], "nextBefore": None}}
        )

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    try:
        result = await _fetch_candles(client, "AAPL", "1m", 5, cache)
    finally:
        await client.aclose()
    assert len(result) == 2  # 캐시 서빙(파괴 안 됨)
    assert (
        len(await closing(CandleCache(db_path=db)).snapshot("AAPL", "1m")) == 2
    )  # 디스크도 보존


def bar(minute: int, price: float = 10.0, volume: float = 1.0) -> dict[str, Any]:
    return make_candle(f"2026-09-16T09:{minute:02d}:00-04:00", price, volume)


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

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        assert "before" not in request.url.params
        rows = pages[requests]
        requests += 1
        return httpx2.Response(
            200,
            json={
                "result": {"candles": [raw(row) for row in rows], "nextBefore": None}
            },
        )

    with closing(CandleCache(db_path=path)) as cache:
        (await seed_cache(cache, "AAPL", "1m", [bar(30), bar(31), bar(32)]))
        result = []
        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handler)
        ) as client:
            for _ in range(2):
                result = await _fetch_candles(client, "AAPL", "1m", 10, cache)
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
        persisted = await restored.snapshot("AAPL", "1m")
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
    (await seed_cache(cache, "AAPL", "1m", cached))
    calls = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        assert "before" not in request.url.params
        return httpx2.Response(
            200,
            json={
                "result": {
                    "candles": [raw(row) for row in delayed],
                    "nextBefore": "old-cursor",
                }
            },
        )

    async with httpx2.AsyncClient(
        base_url="https://api.test", transport=httpx2.MockTransport(handler)
    ) as client:
        result = await _fetch_candles(client, "AAPL", "1m", 10, cache)
    assert result == cached
    assert (await cache.snapshot("AAPL", "1m")) == cached
    assert calls == 1


async def test_disk_restoration_obeys_memory_capacity_without_deleting_persisted_data(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "many-series.db")
    with closing(CandleCache(db_path=path)) as original:
        for symbol in ("A", "B", "C", "D"):
            (await seed_cache(original, symbol, "1m", [bar(31)]))
    with closing(CandleCache(db_path=path, max_series=2)) as restored:
        for symbol in ("A", "B", "C", "D", "A"):
            assert (await restored.snapshot(symbol, "1m")) == [bar(31)]
            assert len(restored._candles) <= 2
        (await seed_cache(restored, "E", "1m", [bar(31)]))
        assert len(restored._candles) <= 2
    with closing(CandleCache(db_path=path)) as restarted:
        for symbol in ("A", "B", "C", "D", "E"):
            assert (await restarted.snapshot(symbol, "1m")) == [bar(31)]


async def test_duplicate_live_timestamp_is_never_persisted() -> None:
    latest = bar(33, 30.0)
    cache = CandleCache()
    from tossinvest_mcp.analytics import _fetch_candles

    async with httpx2.AsyncClient(
        base_url="https://api.test",
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(
                200,
                json={"result": {"candles": [raw(bar(32)), raw(latest), raw(latest)]}},
            )
        ),
    ) as client:
        result = await _fetch_candles(client, "AAPL", "1m", 10, cache)
    assert result == [bar(32), latest]
    assert await cache.snapshot("AAPL", "1m") == [bar(32)]


@pytest.mark.parametrize("fetched_at", [None, "broken", float("inf")])
async def test_corrupt_calendar_clock_does_not_poison_memory(
    tmp_path: Path,
    fetched_at: Any,
) -> None:
    import sqlite3

    path = str(tmp_path / "calendar-clock.db")
    with closing(CandleCache(db_path=path)) as cache:
        await cache.open()
        assert cache._store is not None
        connection = cache._store._conn
        with connection:
            connection.execute(
                "INSERT INTO calendar VALUES(?,?,?)",
                ("US", '{"today": {}}', fetched_at),
            )
        assert await cache.get_calendar("US", now=1000.0) is None
        assert cache._store is None
        assert "US" not in cache._calendar
        # Keep corrupt persistence intact; a fresh in-memory result must still work.
        with closing(sqlite3.connect(path)) as disk:
            assert disk.execute("SELECT fetched_at FROM calendar").fetchone() == (
                fetched_at,
            )
        await cache.set_calendar("US", {"today": {}}, now=1000.0)
        assert await cache.get_calendar("US", now=1050.0) == {"today": {}}


@pytest.mark.parametrize(
    ("payload", "now"), [({"today": {}}, float("nan")), ([], 1000.0)]
)
async def test_invalid_calendar_write_preserves_previous_entry(
    tmp_path: Path,
    payload: Any,
    now: float,
) -> None:
    baseline = {"today": {"existing": True}}
    with closing(CandleCache(db_path=str(tmp_path / "calendar-write.db"))) as cache:
        await cache.set_calendar("US", baseline, now=900.0)
        assert cache._store is not None
        with pytest.raises(ValueError, match="Calendar"):
            await cache.set_calendar("US", payload, now=now)
        assert cache._calendar["US"] == (baseline, 900.0)
        assert cache._store.load_calendar("US") == (baseline, 900.0)


async def test_unsupported_cache_schema_is_rejected_without_conversion(
    tmp_path: Path,
) -> None:
    path = tmp_path / "unsupported.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE candles(symbol TEXT, interval TEXT, timestamp TEXT, "
            "open REAL, high REAL, low REAL, close REAL, volume REAL, fetched_at REAL, "
            "PRIMARY KEY(symbol, interval, timestamp))"
        )
        db.execute(
            "INSERT INTO candles VALUES(?,?,?,?,?,?,?,?,?)",
            ("AAPL", "1m", "2026-09-16T13:31:00Z", 10, 10, 10, 10, 1, 1),
        )
        original = tuple(db.iterdump())
    with (
        pytest.raises(ValueError, match="Unsupported candle cache schema"),
        closing(_SqliteStore(str(path))),
    ):
        pass
    with closing(CandleCache(db_path=str(path))) as cache:
        await cache.open()
        assert cache._disabled and cache._store is None
        assert await cache.snapshot("AAPL", "1m") == []
        fresh = [_bar("2026-09-16T13:32:00Z")]
        await cache.publish("AAPL", "1m", [], fresh)
        assert await cache.snapshot("AAPL", "1m") == fresh
    with closing(sqlite3.connect(path)) as db:
        assert tuple(db.iterdump()) == original


@pytest.mark.parametrize("failure", [sqlite3.OperationalError, KeyboardInterrupt])
def test_current_schema_initialization_rolls_back_and_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: type[BaseException],
) -> None:
    import tossinvest_mcp.candle_cache as module

    path = tmp_path / "interrupted-init.db"
    connect = sqlite3.connect
    connections: list[sqlite3.Connection] = []

    class InterruptedConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            result = super().execute(sql, parameters)
            if sql.startswith("CREATE TABLE IF NOT EXISTS calendar"):
                raise failure("interrupted schema initialization")
            return result

    def interrupted_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = connect(*args, factory=InterruptedConnection, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(module.sqlite3, "connect", interrupted_connect)
    with pytest.raises(failure, match="interrupted schema initialization"):
        module._SqliteStore(str(path))
    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")
    with closing(connect(path)) as db:
        assert (
            db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            == []
        )
    # A new startup must work after failed creation, without a conversion path.
    monkeypatch.setattr(module.sqlite3, "connect", connect)
    with closing(module._SqliteStore(str(path))) as store:
        assert store.load_candles("AAPL", "1m") == []
