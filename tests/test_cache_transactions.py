"""Real cache/SQLite interleavings with controlled mock HTTP responses."""

from __future__ import annotations

import asyncio
import multiprocessing
import sqlite3
import time
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from tossinvest_mcp.analytics import CandleCache, _SqliteStore, _fetch_candles_cached


def bar(minute: int, price: float) -> dict[str, Any]:
    return {
        "timestamp": f"2026-09-16T09:{minute:02d}:00-04:00",
        "open": price,
        "high": price,
        "low": price,
        "close": price,
        "volume": 1.0,
    }


def response(bars: list[dict[str, Any]], cursor: str | None = None) -> httpx.Response:
    rows = [
        {
            "timestamp": b["timestamp"],
            "volume": str(b["volume"]),
            **{f"{key}Price": str(b[key]) for key in ("open", "high", "low", "close")},
        }
        for b in bars
    ]
    return httpx.Response(200, json={"result": {"candles": rows, "nextBefore": cursor}})


@pytest.mark.parametrize("separate_caches", [False, True])
async def test_inflight_old_pages_cannot_overwrite_new_price_basis(
    tmp_path: Path,
    separate_caches: bool,
) -> None:
    path = str(tmp_path / "shared.db")
    old_page_waiting = asyncio.Event()
    release_old_page = asyncio.Event()
    latest_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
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
        async with httpx.AsyncClient(
            base_url="https://api.test", transport=httpx.MockTransport(handler)
        ) as http:
            old = asyncio.create_task(
                _fetch_candles_cached(http, "AAPL", "1m", 3, first_cache)
            )
            new: asyncio.Task[Any] | None = None
            try:
                await asyncio.wait_for(old_page_waiting.wait(), 2)
                new = asyncio.create_task(
                    _fetch_candles_cached(http, "AAPL", "1m", 3, second_cache)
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
            values = restored.get_candles("AAPL", "1m")
            assert values
            assert {b["close"] for b in values} == {50.0}


@pytest.mark.parametrize("failure", ["cancel", "http"])
async def test_failed_snapshot_does_not_publish_partial_rebuild(
    tmp_path: Path, failure: str
) -> None:
    path = str(tmp_path / "candles.db")
    original = [bar(31, 100), bar(32, 100)]
    waiting = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("before"):
            if failure == "http":
                return httpx.Response(
                    503, json={"error": {"code": "unavailable", "message": "down"}}
                )
            waiting.set()
            await asyncio.Event().wait()
        return response([bar(32, 50), bar(33, 50)], "older")

    with closing(CandleCache(db_path=path)) as cache:
        cache.extend_candles("AAPL", "1m", original)
        async with httpx.AsyncClient(
            base_url="https://api.test", transport=httpx.MockTransport(handler)
        ) as http:
            pending = asyncio.create_task(
                _fetch_candles_cached(http, "AAPL", "1m", 4, cache)
            )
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
        assert cache.get_candles("AAPL", "1m") == original
    with closing(CandleCache(db_path=path)) as restored:
        assert restored.get_candles("AAPL", "1m") == original


async def test_slow_symbol_does_not_block_other_symbols() -> None:
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["symbol"] == "AAPL":
            waiting.set()
            await release.wait()
        return response([bar(31, 10), bar(32, 10)])

    with closing(CandleCache()) as cache:
        async with httpx.AsyncClient(
            base_url="https://api.test", transport=httpx.MockTransport(handler)
        ) as http:
            first = asyncio.create_task(
                _fetch_candles_cached(http, "AAPL", "1m", 2, cache)
            )
            try:
                await asyncio.wait_for(waiting.wait(), 2)
                result = await asyncio.wait_for(
                    _fetch_candles_cached(http, "MSFT", "1m", 2, cache), 2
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
        parent.upsert_candles("AAPL", "1m", baseline, time.time())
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
        store.upsert_candles("AAPL", "1m", baseline, time.time())
        store._conn.execute(
            "CREATE TRIGGER reject_write BEFORE INSERT ON candles "
            "BEGIN SELECT RAISE(ABORT, 'simulated disk failure'); END"
        )
        with pytest.raises(sqlite3.DatabaseError, match="simulated disk failure"):
            store.replace_snapshot("AAPL", "1m", baseline, [bar(32, 50)], time.time())
        assert store.load_candles("AAPL", "1m") == baseline
