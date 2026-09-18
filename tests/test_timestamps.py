"""One candle instant across wire formats, calculations, SQLite and MCP."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastmcp import Client, FastMCP

from tests.factories import candle as make_candle
from tests.factories import raw, seed_cache
from tossinvest_mcp import analytics as a
from tossinvest_mcp import candle_cache, candles, indicators, sessions


def bar(timestamp: Any, price: float = 10.0) -> dict[str, Any]:
    return make_candle(timestamp, price, 1.0)


def legacy_db(path: Path, rows: list[tuple[dict[str, Any], float]]) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE candles(symbol TEXT, interval TEXT, timestamp TEXT, "
            "open REAL, high REAL, low REAL, close REAL, volume REAL, fetched_at REAL, "
            "PRIMARY KEY(symbol, interval, timestamp))"
        )
        for candle, fetched in rows:
            db.execute(
                "INSERT INTO candles VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    "AAPL",
                    "1m",
                    candle["timestamp"],
                    candle["open"],
                    candle["high"],
                    candle["low"],
                    candle["close"],
                    candle["volume"],
                    fetched,
                ),
            )


def test_mixed_offsets_are_ordered_by_instant_not_source_text() -> None:
    early = bar("2026-09-16T13:31:00Z", 10.0)
    late = bar("2026-09-16T09:32:00-04:00", 20.0)
    data = candles.parse_candles([raw(late), raw(early)])
    assert data == [early, late]
    assert indicators.compute_indicators(data)["latest"] == {
        "close": 20.0,
        "timestamp": late["timestamp"],
    }
    result = indicators.compute_vwap(data)
    assert result is not None
    assert result["last_price"] == 20.0
    assert result["vwap"] == 15.0


@pytest.mark.parametrize(
    "compute",
    [indicators.compute_indicators, indicators.compute_vwap, sessions.session_context],
)
def test_direct_calculations_normalize_time_order_and_duplicate_instants(
    compute: Any,
) -> None:
    early = bar("2026-09-16T13:31:00Z", 10.0)
    alias = bar("2026-09-16T09:31:00.000000-04:00", 10.0)
    late = bar("2026-09-16T09:32:00-04:00", 20.0)
    result = compute([late, early, alias])
    assert result is not None
    assert result.get("bars", result.get("bars_in_session")) == 2
    if compute is indicators.compute_indicators:
        assert result["latest"]["close"] == 20.0
    if compute is indicators.compute_vwap:
        assert result["last_price"] == 20.0


def test_fractional_aliases_deduplicate_without_losing_the_latest_instant() -> None:
    first = bar("2026-09-16T09:31:00.1-04:00")
    alias = bar("2026-09-16T13:31:00.100000Z")
    late = bar("2026-09-16T09:31:00.100001-04:00", 20.0)
    result = candles.parse_candles([raw(first), raw(late), raw(alias)])
    assert result == [alias, late]


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        0,
        True,
        [],
        "",
        "0not-a-date",
        "2026-09-16",
        "2026-09-16T13:31:00",
        "2026-02-30T13:31:00Z",
        "2026-09-16T13:31:00+00:60",
        "2026-09-16T13:31:00+24:00",
        "2026-09-16T13:31:00.0000001Z",
    ],
)
def test_invalid_or_ambiguous_timestamps_are_rejected_at_ingestion(
    invalid: Any,
) -> None:
    with pytest.raises(ValueError, match="timestamp"):
        candles.parse_candles([raw(bar(invalid))])


def test_missing_price_does_not_hide_an_invalid_timestamp() -> None:
    row = {**raw(bar(None)), "openPrice": None}
    with pytest.raises(ValueError, match="timestamp"):
        candles.parse_candles([row])


@pytest.mark.parametrize("writer", ["publish", "replace"])
async def test_all_cache_writes_reject_bad_timestamps_before_mutating(
    tmp_path: Path, writer: str
) -> None:
    baseline = [bar("2026-09-16T09:31:00-04:00")]
    with closing(candle_cache.CandleCache(db_path=str(tmp_path / "cache.db"))) as cache:
        (await seed_cache(cache, "AAPL", "1m", baseline))
        store = cache._store
        assert store is not None
        bad = [bar("0not-a-date")]
        with pytest.raises(ValueError, match="timestamp"):
            if writer == "publish":
                (await cache.publish("AAPL", "1m", baseline, bad))
            else:
                store.replace_snapshot("AAPL", "1m", baseline, bad, time.time())
        assert (await cache.snapshot("AAPL", "1m")) == baseline
        assert store.load_candles("AAPL", "1m") == baseline


async def test_sqlite_keys_use_utc_but_keep_source_date_and_corrected_value(
    tmp_path: Path,
) -> None:
    path = str(tmp_path / "cache.db")
    original = bar("2026-09-17T00:00:00+09:00")
    alias = bar("2026-09-16T15:00:00Z", 12.0)
    with closing(candle_cache.CandleCache(db_path=path)) as cache:
        (await seed_cache(cache, "AAPL", "1d", [original]))
        assert cache._store is not None
        assert cache._store.load_candles("AAPL", "1d") == [original]
        # Original local-midnight representation must survive a disk round trip.
        assert (
            indicators.compute_indicators([original])["latest"]["timestamp"]
            == original["timestamp"]
        )
        (await seed_cache(cache, "AAPL", "1d", [alias]))
        assert (await cache.snapshot("AAPL", "1d")) == [alias]
    with closing(candle_cache.CandleCache(db_path=path)) as restored:
        assert (await restored.snapshot("AAPL", "1d")) == [alias]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT instant FROM candles").fetchall() == [
            ("2026-09-16T15:00:00.000000Z",),
        ]


def test_legacy_cache_migration_uses_newest_fetched_alias_and_is_idempotent(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy.db"
    old = bar("2026-09-16T13:31:00Z", 10.0)
    corrected = bar("2026-09-16T09:31:00-04:00", 12.0)
    legacy_db(path, [(corrected, 20.0), (old, 10.0)])
    for _ in range(2):
        with closing(candle_cache._SqliteStore(str(path))) as store:
            assert store.load_candles("AAPL", "1m") == [corrected]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT instant, timestamp FROM candles").fetchall() == [
            ("2026-09-16T13:31:00.000000Z", corrected["timestamp"]),
        ]


@pytest.mark.parametrize("invalid", [None, "0not-a-date", "2026-09-16T13:31:00"])
async def test_invalid_legacy_migration_leaves_old_table_unchanged(
    tmp_path: Path, invalid: Any
) -> None:
    path = tmp_path / "legacy.db"
    legacy_db(path, [(bar(invalid), 1.0)])
    with closing(candle_cache.CandleCache(db_path=str(path))) as cache:
        await cache.open()
        assert cache._store is None
    with closing(sqlite3.connect(path)) as db:
        assert "instant" not in {
            row[1] for row in db.execute("PRAGMA table_info(candles)")
        }
        assert db.execute("SELECT timestamp FROM candles").fetchall() == [(invalid,)]


@pytest.mark.parametrize("tool_name", ["analyze_indicators", "intraday_vwap"])
async def test_mcp_timestamp_error_preserves_cache_and_recovers(
    tmp_path: Path, tool_name: str
) -> None:
    early = bar("2026-09-16T13:31:00Z", 10.0)
    late = bar("2026-09-16T09:32:00-04:00", 20.0)
    payload = [raw(bar("0not-a-date")), raw(late)]
    baseline = [bar("2026-09-16T13:30:00Z", 9.0)]
    with closing(candle_cache.CandleCache(db_path=str(tmp_path / "mcp.db"))) as cache:
        (await seed_cache(cache, "005930", "1m", baseline))
        async with httpx2.AsyncClient(
            base_url="https://api.test",
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(
                    200,
                    json={
                        "result": {
                            "candles": payload,
                            "nextBefore": None,
                        }
                    },
                )
            ),
        ) as http:
            mcp = FastMCP("timestamp-contract")
            a.register_analytics(mcp, http, cache=cache)
            arguments = {"symbol": "005930"}
            if tool_name == "analyze_indicators":
                arguments["interval"] = "1m"
            async with Client(mcp) as client:
                bad = await client.call_tool(tool_name, arguments, raise_on_error=False)
                assert bad.is_error
                assert (await cache.snapshot("005930", "1m")) == baseline
                payload[:] = [raw(late), raw(early)]
                good = await client.call_tool(tool_name, arguments)
                assert not good.is_error
                result = good.data
                assert (
                    result["latest"]["close"]
                    if tool_name == "analyze_indicators"
                    else result["last_price"]
                ) == 20.0
                json.dumps(result, allow_nan=False)
        assert (await cache.snapshot("005930", "1m")) == [
            early
        ]  # only the older closed bar


@pytest.mark.parametrize("interrupt_after_swap", [False, True])
def test_migration_failure_or_interrupt_rolls_back_schema_and_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt_after_swap: bool
) -> None:
    path = tmp_path / "rollback.db"
    original = bar("2026-09-16T13:31:00Z")
    legacy_db(path, [(original, 1.0)])
    connect = sqlite3.connect

    class InterruptedConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            result = super().execute(sql, parameters)
            if interrupt_after_swap and sql.startswith("ALTER TABLE candles_migrating"):
                raise KeyboardInterrupt("interrupted after table swap")
            if not interrupt_after_swap and sql.startswith("DROP TABLE candles"):
                raise sqlite3.OperationalError("simulated migration failure")
            return result

    monkeypatch.setattr(
        candle_cache.sqlite3,
        "connect",
        lambda *args, **kwargs: connect(*args, factory=InterruptedConnection, **kwargs),
    )
    expected = KeyboardInterrupt if interrupt_after_swap else sqlite3.OperationalError
    with pytest.raises(expected):
        candle_cache._SqliteStore(str(path))
    with closing(connect(path)) as db:
        assert "instant" not in {
            row[1] for row in db.execute("PRAGMA table_info(candles)")
        }
        assert db.execute("SELECT timestamp, close FROM candles").fetchall() == [
            (original["timestamp"], 10.0)
        ]
        assert (
            db.execute(
                "SELECT name FROM sqlite_master WHERE name='candles_migrating'"
            ).fetchall()
            == []
        )


def test_legacy_conflicting_aliases_without_a_newer_observation_fail_closed(
    tmp_path: Path,
) -> None:
    path = tmp_path / "ambiguous.db"
    legacy_db(
        path,
        [
            (bar("2026-09-16T13:31:00Z", 10.0), 1.0),
            (bar("2026-09-16T09:31:00-04:00", 12.0), 1.0),
        ],
    )
    with pytest.raises(ValueError, match="Conflicting"):
        candle_cache._SqliteStore(str(path))
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM candles").fetchone() == (2,)
        assert "instant" not in {
            row[1] for row in db.execute("PRAGMA table_info(candles)")
        }


async def test_stored_key_cannot_disagree_with_source_timestamp(tmp_path: Path) -> None:
    path = str(tmp_path / "mismatch.db")
    with closing(candle_cache.CandleCache(db_path=path)) as cache:
        (await seed_cache(cache, "AAPL", "1m", [bar("2026-09-16T13:31:00Z")]))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE candles SET timestamp='2026-09-16T13:32:00Z'")
    with closing(candle_cache.CandleCache(db_path=path)) as cache:
        assert (await cache.snapshot("AAPL", "1m")) == []
        assert cache._store is None


@pytest.mark.parametrize("offset", ["Z", "+09:00", "-04:00"])
async def test_source_daily_trading_date_survives_sqlite_round_trip(
    tmp_path: Path, offset: str
) -> None:
    path = str(tmp_path / "daily.db")
    daily = bar(f"2026-09-17T00:00:00{offset}")
    with closing(candle_cache.CandleCache(db_path=path)) as cache:
        (await seed_cache(cache, "AAPL", "1d", [daily]))
    with closing(candle_cache.CandleCache(db_path=path)) as cache:
        restored = await cache.snapshot("AAPL", "1d")
        assert restored == [daily]
        assert (
            indicators.compute_indicators(restored)["latest"]["timestamp"]
            == daily["timestamp"]
        )


async def test_mixed_offsets_on_older_pages_use_utc_cursor_boundaries() -> None:
    newest = [
        bar("2026-09-16T09:32:00-04:00", 20.0),
        bar("2026-09-16T09:33:00-04:00", 30.0),
    ]
    previous = bar("2026-09-16T13:31:00Z", 10.0)

    def handle(request: httpx2.Request) -> httpx2.Response:
        older = "before" in request.url.params
        return httpx2.Response(
            200,
            json={
                "result": {
                    "candles": [raw(previous)] if older else [raw(c) for c in newest],
                    "nextBefore": None if older else "opaque-cursor",
                }
            },
        )

    with closing(candle_cache.CandleCache()) as cache:
        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handle)
        ) as http:
            result = await a._fetch_candles(http, "AAPL", "1m", 3, cache)
        assert result == [previous, *newest]
        assert (await cache.snapshot("AAPL", "1m")) == [previous, newest[0]]
