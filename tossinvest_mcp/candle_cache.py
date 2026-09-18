"""Memory and SQLite snapshot storage; optimistic cross-process publication."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from typing import Any, TypeVar
from weakref import WeakValueDictionary

from fastmcp.exceptions import ToolError

from tossinvest_mcp.candles import (
    Candle,
    CandleInput,
    _candle_key,
    _f,
    _normalize_candles,
)

logger = logging.getLogger(__name__)


_CANDLE_RETENTION = 7 * 86400.0


_CANDLE_SCHEMA = """
CREATE TABLE {table}(
  symbol TEXT NOT NULL, interval TEXT NOT NULL, instant TEXT NOT NULL,
  timestamp TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL,
  volume REAL, fetched_at REAL,
  PRIMARY KEY (symbol, interval, instant)
)
"""


def _calendar_record(payload: Any, fetched_at: Any) -> tuple[dict[str, Any], float]:
    """Validate cache metadata before TTL arithmetic or any persistent mutation."""
    if not isinstance(payload, dict):
        # ruff: ignore[TRY004] -- Invalid cached content is rejected consistently as ValueError.
        raise ValueError("Calendar payload must be an object")
    timestamp = _f(fetched_at) if isinstance(fetched_at, (int, float)) else None
    if timestamp is None:
        raise ValueError("Calendar fetched_at must be a finite number")
    return payload, timestamp


class _SqliteStore:
    """닫힌 봉/캘린더의 SQLite 영속 저장소(stdlib sqlite3, 의존성 0).

    CandleCache 의 파일 모드에서만 쓰인다. 동기 호출/단일 장수 연결이며 모든 SQL/직렬화/prune
    를 여기 가둔다(파일 모드 신규 실패 모드 격리). 손상 파일이면 __init__ 에서 예외 → 호출자 폴백.
    """

    def __init__(
        self, db_path: str, retention_seconds: float = _CANDLE_RETENTION
    ) -> None:
        self._conn = sqlite3.connect(db_path, timeout=0)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")  # 다중 프로세스 공존
            self._conn.execute("PRAGMA busy_timeout=0")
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

    def load_candles(self, symbol: str, interval: str) -> list[Candle]:
        cur = self._conn.execute(
            "SELECT timestamp, open, high, low, close, volume, instant FROM candles "
            "WHERE symbol=? AND interval=? ORDER BY instant",
            (symbol, interval),
        )
        # The primary key and ORDER BY already guarantee unique, ordered instants.
        # Construct validated values once rather than parse each timestamp twice.
        candles: list[Candle] = []
        for timestamp, o, high, low, close, volume, instant in cur:
            candle = Candle(timestamp, o, high, low, close, volume)
            if candle.instant != instant:
                raise ValueError(
                    "Stored candle timestamp disagrees with its UTC identity"
                )
            candles.append(candle)
        return candles

    def _write_candles(
        self, symbol: str, interval: str, bars: list[Candle], now: float
    ) -> None:
        """Write already-validated rows inside the caller-owned transaction."""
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

    def replace_snapshot(
        self,
        symbol: str,
        interval: str,
        expected: CandleInput,
        replacement: CandleInput,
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
            self._write_candles(symbol, interval, replacement, now)
        return True

    def load_calendar(self, market: str) -> tuple[Any, float] | None:
        cur = self._conn.execute(
            "SELECT payload, fetched_at FROM calendar WHERE market=?", (market,)
        )
        row = cur.fetchone()
        if row is None:
            return None
        return _calendar_record(json.loads(row[0]), row[1])

    def save_calendar(self, market: str, payload: Any, now: float) -> None:
        payload, now = _calendar_record(payload, now)
        with self._conn:
            self._conn.execute(
                "INSERT INTO calendar(market,payload,fetched_at) VALUES(?,?,?) "
                "ON CONFLICT(market) DO UPDATE SET payload=excluded.payload, "
                "fetched_at=excluded.fetched_at",
                (market, json.dumps(payload), now),
            )

    def close(self) -> None:
        """SQLite 연결을 닫는다(idempotent). GC 폴백에 기대지 않고 명시적으로 해제."""
        self._conn.close()


class _SnapshotConflict(Exception):
    """A peer published different data while this request was collecting pages."""


T = TypeVar("T")


class CandleCache:
    """Bounded immutable snapshots with optional cross-process SQLite persistence.

    SQLite never waits synchronously for locks. All runtime disk entry points use
    a cancellable asynchronous retry loop on the connection's owning thread.
    Schema and snapshot writes are atomic; a lock timeout is not a successful
    in-memory fallback. Corruption/other I/O errors disable persistence explicitly.
    """

    def __init__(
        self,
        max_bars: int = 2000,
        max_series: int = 64,
        calendar_ttl: float = 1800.0,
        db_path: str | None = None,
        retention_seconds: float = _CANDLE_RETENTION,
    ) -> None:
        if max_bars < 1 or max_series < 1:
            raise ValueError("Cache capacities must be positive")
        self._series_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._candles: dict[tuple[str, str], list[Candle]] = {}
        self._calendar: dict[str, tuple[Any, float]] = {}
        self._max_bars, self._max_series = max_bars, max_series
        self._calendar_ttl = calendar_ttl
        self._db_path, self._retention_seconds = db_path, retention_seconds
        self._store: _SqliteStore | None = None
        self._disabled = False
        self._disk_lock = asyncio.Lock()
        self._lock_timeout = 5.0

    async def _retry(self, operation: Callable[[], T], deadline: float) -> T:
        loop = asyncio.get_running_loop()
        while True:
            # Recheck after queueing/opening as well as after every busy retry.
            # Never begin a new write after the shared waiting budget expires.
            if loop.time() >= deadline:
                raise TimeoutError("Timed out waiting for candle cache")
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for candle cache") from exc
                await asyncio.sleep(min(0.01, remaining))

    async def _disk(self, operation: Callable[[_SqliteStore], T]) -> T | None:
        if self._db_path is None or self._disabled:
            return None
        deadline = asyncio.get_running_loop().time() + self._lock_timeout
        try:
            # One budget includes the in-process queue, opening and busy retries.
            # External cancellation propagates; only this timeout becomes ToolError.
            async with asyncio.timeout_at(deadline):
                async with self._disk_lock:
                    if self._disabled:
                        return None
                    try:
                        if self._store is None:
                            path = self._db_path
                            self._store = await self._retry(
                                lambda: _SqliteStore(path, self._retention_seconds),
                                deadline,
                            )
                        store = self._store
                        return await self._retry(lambda: operation(store), deadline)
                    except TimeoutError:
                        raise
                    # ruff: ignore[BLE001] -- An optional persistence failure disables that store and preserves memory.
                    except Exception as exc:
                        # Only the operation holding the lock may disable the store.
                        logger.warning(
                            "캔들 캐시 SQLite 비활성(인메모리 전환): %s", exc
                        )
                        self.close()
                        self._disabled = True
                        return None
        except TimeoutError as exc:
            raise ToolError(
                "캔들 캐시 잠금 대기 시간이 초과되었습니다. 다시 조회하세요."
            ) from exc

    async def open(self) -> None:
        """Allocate persistence only during an explicit async startup/access."""
        await self._disk(lambda store: None)

    def series_lock(self, symbol: str, interval: str) -> asyncio.Lock:
        key = (symbol, interval)
        lock = self._series_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._series_locks[key] = lock
        return lock

    async def snapshot(self, symbol: str, interval: str) -> list[Candle]:
        loaded = await self._disk(lambda store: store.load_candles(symbol, interval))
        if loaded is not None:
            self._remember_series((symbol, interval), loaded)
            return loaded  # full baseline is needed for the disk comparison
        return list(self._candles.get((symbol, interval), []))

    async def publish(
        self,
        symbol: str,
        interval: str,
        expected: CandleInput,
        replacement: CandleInput,
    ) -> None:
        replacement = _normalize_candles(replacement)[-self._max_bars :]
        stored = await self._disk(
            lambda store: store.replace_snapshot(
                symbol, interval, expected, replacement, time.time()
            )
        )
        if stored is False or (
            stored is None and self._candles.get((symbol, interval), []) != expected
        ):
            raise _SnapshotConflict
        self._remember_series((symbol, interval), replacement)

    def _remember_series(self, key: tuple[str, str], bars: list[Candle]) -> None:
        if key not in self._candles:
            while len(self._candles) >= self._max_series:
                self._candles.pop(next(iter(self._candles)))
        self._candles[key] = bars[-self._max_bars :]

    async def get_calendar(self, market: str, now: float) -> Any | None:
        hit = self._calendar.get(market)
        if hit is None or not 0 <= now - hit[1] < self._calendar_ttl:
            hit = await self._disk(lambda store: store.load_calendar(market))
            if hit is not None:
                self._calendar[market] = hit
        return (
            hit[0]
            if hit is not None and 0 <= now - hit[1] < self._calendar_ttl
            else None
        )

    async def set_calendar(self, market: str, payload: Any, now: float) -> None:
        # Invalid caller data must not be mistaken for a disk error/fallback.
        payload, now = _calendar_record(payload, now)
        await self._disk(lambda store: store.save_calendar(market, payload, now))
        self._calendar[market] = (payload, now)

    def close(self) -> None:
        if self._store is not None:
            self._store.close()
            self._store = None
