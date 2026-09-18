"""Behavioral tests for cache concurrency."""

from __future__ import annotations

import asyncio
import multiprocessing
import sqlite3
import time
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastmcp.exceptions import ToolError

from tests.factories import candle, seed_cache, seed_store
from tests.factories import candle as make_candle
from tossinvest_mcp.analytics import _fetch_candles
from tossinvest_mcp.candle_cache import CandleCache, _SqliteStore


def bar(minute: int, price: float) -> dict[str, Any]:
    return make_candle(f"2026-09-16T09:{minute:02d}:00-04:00", price, 1.0)


def response(bars: list[dict[str, Any]], cursor: str | None = None) -> httpx2.Response:
    rows = [
        {
            "timestamp": b["timestamp"],
            "volume": str(b["volume"]),
            **{f"{key}Price": str(b[key]) for key in ("open", "high", "low", "close")},
        }
        for b in bars
    ]
    return httpx2.Response(
        200, json={"result": {"candles": rows, "nextBefore": cursor}}
    )


@pytest.mark.parametrize("separate_caches", [False, True])
async def test_inflight_old_pages_cannot_overwrite_new_price_basis(
    tmp_path: Path,
    separate_caches: bool,
) -> None:
    path = str(tmp_path / "shared.db")
    old_page_waiting = asyncio.Event()
    release_old_page = asyncio.Event()
    latest_calls = 0

    async def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal latest_calls
        if request.url.params.get("before"):
            old_page_waiting.set()
            await release_old_page.wait()
            return response([bar(31, 100)])
        latest_calls += 1
        if latest_calls == 1:
            return response([bar(32, 100), bar(33, 100)], "old-cursor")
        return response([bar(31, 50), bar(32, 50), bar(33, 50), bar(34, 50)])

    with ExitStack() as stack:
        first_cache = stack.enter_context(closing(CandleCache(db_path=path)))
        second_cache = (
            stack.enter_context(closing(CandleCache(db_path=path)))
            if separate_caches
            else first_cache
        )
        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handler)
        ) as http:
            old = asyncio.create_task(
                _fetch_candles(http, "AAPL", "1m", 3, first_cache)
            )
            new: asyncio.Task[Any] | None = None
            try:
                await asyncio.wait_for(old_page_waiting.wait(), 2)
                new = asyncio.create_task(
                    _fetch_candles(http, "AAPL", "1m", 3, second_cache)
                )
                if separate_caches:
                    await asyncio.wait_for(asyncio.shield(new), 2)
                else:
                    await asyncio.sleep(0)
                release_old_page.set()
                await asyncio.wait_for(asyncio.gather(old, new), 3)
            finally:
                release_old_page.set()
                for task in (old, new):
                    if task is not None and not task.done():
                        task.cancel()
                await asyncio.gather(
                    *(t for t in (old, new) if t is not None), return_exceptions=True
                )
        with closing(CandleCache(db_path=path)) as restored:
            values = await restored.snapshot("AAPL", "1m")
            assert values
            assert {b["close"] for b in values} == {50.0}


@pytest.mark.parametrize("failure", ["cancel", "http"])
async def test_failed_snapshot_does_not_publish_partial_rebuild(
    tmp_path: Path, failure: str
) -> None:
    path = str(tmp_path / "candles.db")
    original = [bar(31, 100), bar(32, 100)]
    waiting = asyncio.Event()

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.params.get("before"):
            if failure == "http":
                return httpx2.Response(
                    503, json={"error": {"code": "unavailable", "message": "down"}}
                )
            waiting.set()
            await asyncio.Event().wait()
        return response([bar(32, 50), bar(33, 50)], "older")

    with closing(CandleCache(db_path=path)) as cache:
        (await seed_cache(cache, "AAPL", "1m", original))
        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handler)
        ) as http:
            pending = asyncio.create_task(_fetch_candles(http, "AAPL", "1m", 4, cache))
            if failure == "cancel":
                try:
                    await asyncio.wait_for(waiting.wait(), 2)
                finally:
                    pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            else:
                from fastmcp.exceptions import ToolError

                with pytest.raises(ToolError):
                    await pending
        assert (await cache.snapshot("AAPL", "1m")) == original
    with closing(CandleCache(db_path=path)) as restored:
        assert (await restored.snapshot("AAPL", "1m")) == original


async def test_slow_symbol_does_not_block_other_symbols() -> None:
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.params["symbol"] == "AAPL":
            waiting.set()
            await release.wait()
        return response([bar(31, 10), bar(32, 10)])

    with closing(CandleCache()) as cache:
        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handler)
        ) as http:
            first = asyncio.create_task(_fetch_candles(http, "AAPL", "1m", 2, cache))
            try:
                await asyncio.wait_for(waiting.wait(), 2)
                result = await asyncio.wait_for(
                    _fetch_candles(http, "MSFT", "1m", 2, cache), 2
                )
                assert len(result) == 2
            finally:
                release.set()
                await first
    assert not cache._series_locks


def _stale_writer(path: str, ready: Any, proceed: Any, output: Any) -> None:
    try:
        with closing(_SqliteStore(path)) as store:
            baseline = store.load_candles("AAPL", "1m")
            ready.set()
            if not proceed.wait(timeout=10):
                raise TimeoutError("Parent did not publish")
            output.put(
                store.replace_snapshot(
                    "AAPL", "1m", baseline, [bar(30, 100), *baseline], time.time()
                )
            )
    # ruff: ignore[BLE001] -- Child reports any unexpected exception type to the parent assertion.
    except Exception as exc:
        output.put(type(exc).__name__)


def test_separate_process_cannot_publish_over_superseding_snapshot(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "process.db")
    context = multiprocessing.get_context("spawn")
    ready, proceed, output = context.Event(), context.Event(), context.Queue()
    process = context.Process(target=_stale_writer, args=(path, ready, proceed, output))
    with closing(_SqliteStore(path)) as parent:
        baseline = [bar(31, 100), bar(32, 100)]
        replacement = [bar(31, 50), bar(32, 50)]
        seed_store(parent, "AAPL", "1m", baseline, time.time())
        try:
            process.start()
            assert ready.wait(timeout=10)
            assert parent.replace_snapshot(
                "AAPL", "1m", baseline, replacement, time.time()
            )
            proceed.set()
            assert output.get(timeout=10) is False
            process.join(timeout=5)
            assert process.exitcode == 0
            assert parent.load_candles("AAPL", "1m") == replacement
        finally:
            proceed.set()
            if process.is_alive():
                process.terminate()
            if process.pid is not None:
                process.join(timeout=5)
            output.close()
            output.join_thread()


def test_sqlite_replacement_failure_restores_complete_previous_snapshot(
    tmp_path: Path,
) -> None:
    with closing(_SqliteStore(str(tmp_path / "rollback.db"))) as store:
        baseline = [bar(31, 100), bar(32, 100)]
        seed_store(store, "AAPL", "1m", baseline, time.time())
        store._conn.execute(
            "CREATE TRIGGER reject_write BEFORE INSERT ON candles "
            "BEGIN SELECT RAISE(ABORT, 'simulated disk failure'); END"
        )
        with pytest.raises(sqlite3.DatabaseError, match="simulated disk failure"):
            store.replace_snapshot("AAPL", "1m", baseline, [bar(32, 50)], time.time())
        assert store.load_candles("AAPL", "1m") == baseline


@pytest.mark.parametrize("operation", ["startup", "publish"])
async def test_sqlite_contention_allows_event_loop_to_release_lock(
    tmp_path: Path,
    operation: str,
) -> None:
    path = str(tmp_path / "contention.db")
    with closing(CandleCache(db_path=path)) as cache:
        if operation == "publish":
            await cache.open()
            assert cache._store is not None
            assert cache._store._conn.execute("PRAGMA busy_timeout").fetchone() == (0,)
        with closing(sqlite3.connect(path)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            pending = asyncio.create_task(
                cache.open()
                if operation == "startup"
                else cache.publish("AAPL", "1m", [], [candle("2026-09-16T13:31:00Z")])
            )
            try:
                await asyncio.sleep(0.02)
                assert (
                    not pending.done()
                )  # Neither synchronous blocking nor silent fallback.
                blocker.rollback()  # The same event loop releases the competing lock.
                await asyncio.wait_for(pending, 2)
                assert cache._store is not None
            finally:
                blocker.rollback()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
async def test_contended_publication_preserves_snapshot_and_can_recover(
    tmp_path: Path,
    stop: str,
) -> None:
    path = str(tmp_path / "recover.db")
    baseline = [candle("2026-09-16T13:31:00Z")]
    replacement = [candle("2026-09-16T13:31:00Z", 20.0)]
    with closing(CandleCache(db_path=path)) as cache:
        await seed_cache(cache, "AAPL", "1m", baseline)
        if stop == "timeout":
            cache._lock_timeout = 0.03
        with closing(sqlite3.connect(path)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            pending = asyncio.create_task(
                cache.publish("AAPL", "1m", baseline, replacement)
            )
            try:
                if stop == "cancel":
                    await asyncio.sleep(0.01)
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                else:
                    with pytest.raises(ToolError, match="잠금"):
                        await pending
                assert cache._store is not None
                assert cache._store.load_candles("AAPL", "1m") == baseline
                assert cache._candles[("AAPL", "1m")] == baseline
            finally:
                blocker.rollback()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        await cache.publish("AAPL", "1m", baseline, replacement)
        assert await cache.snapshot("AAPL", "1m") == replacement


async def test_disk_write_failure_keeps_disk_baseline_and_uses_memory(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "fallback.db")
    baseline = [bar(31, 100)]
    replacement = [bar(31, 50)]
    with closing(CandleCache(db_path=path)) as cache:
        await seed_cache(cache, "AAPL", "1m", baseline)
        assert cache._store is not None
        cache._store._conn.execute(
            "CREATE TRIGGER reject_write BEFORE INSERT ON candles "
            "BEGIN SELECT RAISE(ABORT, 'simulated disk failure'); END"
        )
        await cache.publish("AAPL", "1m", baseline, replacement)
        assert cache._store is None
        assert await cache.snapshot("AAPL", "1m") == replacement
        with closing(_SqliteStore(path)) as disk:
            assert disk.load_candles("AAPL", "1m") == baseline


async def test_deadline_includes_queue_and_expired_write_never_runs(
    tmp_path: Path,
) -> None:
    baseline = [candle("2026-09-16T13:31:00Z")]
    changed = [candle("2026-09-16T13:31:00Z", 20.0)]
    with closing(CandleCache(db_path=str(tmp_path / "queue.db"))) as cache:
        await seed_cache(cache, "AAPL", "1m", baseline)
        cache._lock_timeout = 0.03
        await cache._disk_lock.acquire()
        pending = asyncio.create_task(cache.publish("AAPL", "1m", baseline, changed))
        try:
            # Keep the queue blocked past its own budget. The outer wait only bounds
            # the red run; success does not depend on a tight timing threshold.
            done, _ = await asyncio.wait({pending}, timeout=0.5)
            assert pending in done, "The queue wait must consume the same deadline"
            with pytest.raises(ToolError, match="잠금"):
                await pending
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            cache._disk_lock.release()
        assert cache._store is not None
        assert cache._store.load_candles("AAPL", "1m") == baseline
        assert cache._candles[("AAPL", "1m")] == baseline
        await cache.publish("AAPL", "1m", baseline, changed)
        assert await cache.snapshot("AAPL", "1m") == changed


async def test_cancellation_while_queued_keeps_store_and_owner_lock(
    tmp_path: Path,
) -> None:
    with closing(CandleCache(db_path=str(tmp_path / "cancel-queue.db"))) as cache:
        await cache.open()
        await cache._disk_lock.acquire()
        pending = asyncio.create_task(cache.snapshot("AAPL", "1m"))
        try:
            await asyncio.sleep(0)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert cache._disk_lock.locked()
            assert cache._store is not None
        finally:
            cache._disk_lock.release()
        assert await cache.snapshot("AAPL", "1m") == []
