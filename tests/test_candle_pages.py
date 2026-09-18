"""Validate complete candle pages before publishing snapshots; no live HTTP."""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastmcp import Client, FastMCP

from tests.factories import candle as make_candle
from tests.factories import raw, seed_cache
from tossinvest_mcp import analytics as a
from tossinvest_mcp import candle_cache
from tossinvest_mcp.candle_cache import CandleCache


def bar(minute: int, price: float = 50.0) -> dict[str, Any]:
    return make_candle(f"2026-09-16T13:{minute:02d}:00Z", price, 1.0)


def page(minutes: list[int], cursor: Any = None) -> dict[str, Any]:
    return {"candles": [raw(bar(minute)) for minute in minutes], "nextBefore": cursor}


@pytest.mark.parametrize(
    ("mode", "bad"),
    [
        *[
            ("memory", value)
            for value in (
                None,
                [],
                {},
                {"maintenance": True},
                {"candles": None},
                {"candles": {}},
                {"candles": ""},
                {"candles": [None]},
                {"candles": [True]},
            )
        ],
        ("sqlite", {"candles": None}),
    ],
)
async def test_malformed_older_page_is_not_a_successful_end_of_history(
    tmp_path: Path,
    mode: str,
    bad: Any,
) -> None:
    cache = CandleCache(
        db_path=str(tmp_path / "candles.db") if mode == "sqlite" else None
    )
    baseline = [bar(30, 100.0)]
    with closing(cache):
        (await seed_cache(cache, "AAPL", "1m", baseline))

        def handle(request: httpx2.Request) -> httpx2.Response:
            payload = bad if "before" in request.url.params else page([33, 34], "older")
            return httpx2.Response(200, json={"result": payload})

        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handle)
        ) as client:
            with pytest.raises(a.ToolError, match="캔들"):
                await a._fetch_candles(client, "AAPL", "1m", 5, cache)
        assert (await cache.snapshot("AAPL", "1m")) == baseline


@pytest.mark.parametrize("cursor", [False, 3, [], {}, "", "   "])
async def test_invalid_cursor_is_rejected_before_cache_publication(cursor: Any) -> None:
    with closing(candle_cache.CandleCache()) as cache:
        async with httpx2.AsyncClient(
            base_url="https://api.test",
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(
                    200, json={"result": page([33, 34], cursor)}
                )
            ),
        ) as client:
            with pytest.raises(a.ToolError, match="캔들"):
                await a._fetch_candles(client, "AAPL", "1m", 2, cache)
        assert (await cache.snapshot("AAPL", "1m")) == []


@pytest.mark.parametrize("empty_first", [False, True])
@pytest.mark.parametrize("missing_values", [False, True])
async def test_empty_or_missing_only_page_with_cursor_does_not_end_pagination(
    empty_first: bool,
    missing_values: bool,
) -> None:
    cache = CandleCache()
    hole = [{**raw(bar(32)), "openPrice": None}] if missing_values else []
    replies = (
        [
            {"candles": hole, "nextBefore": "more"},
            page([30, 31]),
        ]
        if empty_first
        else [
            page([33, 34], "gap"),
            {"candles": hole, "nextBefore": "more"},
            page([30, 31]),
        ]
    )
    cursors: list[str | None] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        cursors.append(request.url.params.get("before"))
        return httpx2.Response(200, json={"result": replies[len(cursors) - 1]})

    async with httpx2.AsyncClient(
        base_url="https://api.test", transport=httpx2.MockTransport(handle)
    ) as client:
        result = await a._fetch_candles(
            client, "AAPL", "1m", 2 if empty_first else 3, cache
        )
    assert result == (
        [bar(30), bar(31)] if empty_first else [bar(31), bar(33), bar(34)]
    )
    assert cursors == ([None, "more"] if empty_first else [None, "gap", "more"])
    assert bar(31 if empty_first else 34) not in (await cache.snapshot("AAPL", "1m"))


@pytest.mark.parametrize("mode", ["memory", "sqlite"])
@pytest.mark.parametrize("stop", ["cycle", "budget"])
async def test_unfinished_pagination_never_replaces_a_valid_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    stop: str,
) -> None:
    if stop == "budget":
        monkeypatch.setattr(a, "_MAX_PAGES", 1)
    cache = CandleCache(
        db_path=str(tmp_path / "pages.db") if mode == "sqlite" else None
    )
    baseline = [bar(29, 100.0)]
    calls = 0
    with closing(cache):
        (await seed_cache(cache, "AAPL", "1m", baseline))

        def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            assert calls <= 2, "Must fail without spinning or requesting a third page"
            payload = (
                page([33, 34], "older")
                if calls == 1
                else page([31, 32], "older" if stop == "cycle" else "further")
            )
            return httpx2.Response(200, json={"result": payload})

        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handle)
        ) as client:
            with pytest.raises(a.ToolError, match="캔들"):
                await a._fetch_candles(client, "AAPL", "1m", 6, cache)
        assert calls == 2
        assert (await cache.snapshot("AAPL", "1m")) == baseline


@pytest.mark.parametrize("cursor_present", [False, True])
async def test_legitimate_short_final_page_is_allowed(cursor_present: bool) -> None:
    payload = page([33, 34])
    if not cursor_present:
        del payload["nextBefore"]
    async with httpx2.AsyncClient(
        base_url="https://api.test",
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(200, json={"result": payload})
        ),
    ) as client:
        assert await a._fetch_candles(client, "AAPL", "1m", 10, CandleCache()) == [
            bar(33),
            bar(34),
        ]


async def test_enough_data_does_not_fetch_unneeded_pages() -> None:
    calls = 0

    def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        assert "before" not in request.url.params
        return httpx2.Response(200, json={"result": page([33, 34], "not-needed")})

    async with httpx2.AsyncClient(
        base_url="https://api.test", transport=httpx2.MockTransport(handle)
    ) as client:
        assert await a._fetch_candles(client, "AAPL", "1m", 2, CandleCache()) == [
            bar(33),
            bar(34),
        ]
    assert calls == 1


@pytest.mark.parametrize("tool_name", ["analyze_indicators", "intraday_vwap"])
async def test_mcp_page_error_keeps_snapshot_and_later_recovers(
    tmp_path: Path,
    tool_name: str,
) -> None:
    broken = True
    baseline = [bar(30, 100.0)]

    def handle(request: httpx2.Request) -> httpx2.Response:
        payload = (
            ([] if broken else page([31, 32]))
            if "before" in request.url.params
            else page([33, 34], "older")
        )
        return httpx2.Response(200, json={"result": payload})

    with closing(candle_cache.CandleCache(db_path=str(tmp_path / "mcp.db"))) as cache:
        (await seed_cache(cache, "005930", "1m", baseline))
        async with httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(handle)
        ) as http:
            mcp = FastMCP("page-contract")
            a.register_analytics(mcp, http, cache=cache)
            arguments = {"symbol": "005930"}
            if tool_name == "analyze_indicators":
                arguments["interval"] = "1m"
            async with Client(mcp) as client:
                failure = await client.call_tool(
                    tool_name, arguments, raise_on_error=False
                )
                assert failure.is_error
                assert (await cache.snapshot("005930", "1m")) == baseline
                broken = False
                result = await client.call_tool(tool_name, arguments)
                assert not result.is_error
                json.dumps(result.data, allow_nan=False)
                assert result.data.get("bars", result.data.get("bars_in_session")) == 4
        assert (await cache.snapshot("005930", "1m")) == [bar(31), bar(32), bar(33)]


async def test_later_overlapping_pages_cannot_rewrite_newer_page_values() -> None:
    replies = [
        page([34, 35], "first-older"),
        page([32, 33], "second-older"),
        {"candles": [raw(bar(31)), raw(bar(32, 999.0)), raw(bar(35, 999.0))]},
    ]
    calls = 0
    cache = CandleCache()

    def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        result = replies[calls]
        calls += 1
        return httpx2.Response(200, json={"result": result})

    async with httpx2.AsyncClient(
        base_url="https://api.test", transport=httpx2.MockTransport(handle)
    ) as client:
        result = await a._fetch_candles(client, "AAPL", "1m", 5, cache)
    assert result == [bar(minute) for minute in range(31, 36)]
    assert (await cache.snapshot("AAPL", "1m")) == [
        bar(minute) for minute in range(31, 35)
    ]
    assert calls == 3


async def test_invalid_json_is_a_page_error() -> None:
    cache = CandleCache()
    async with httpx2.AsyncClient(
        base_url="https://api.test",
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(200, text="not JSON")
        ),
    ) as client:
        with pytest.raises(a.ToolError, match="캔들"):
            await a._fetch_candles(client, "AAPL", "1m", 2, cache)


@pytest.mark.parametrize("bad", [None, {}, []])
async def test_malformed_latest_page_is_not_disguised_as_stale_cache(bad: Any) -> None:
    baseline = [bar(30)]
    with closing(candle_cache.CandleCache()) as cache:
        (await seed_cache(cache, "AAPL", "1m", baseline))
        async with httpx2.AsyncClient(
            base_url="https://api.test",
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(200, json={"result": bad})
            ),
        ) as client:
            with pytest.raises(a.ToolError, match="캔들"):
                await a._fetch_candles(client, "AAPL", "1m", 2, cache)
        assert (await cache.snapshot("AAPL", "1m")) == baseline


async def test_terminal_cursor_on_last_allowed_page_is_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(a, "_MAX_PAGES", 1)

    def handle(request: httpx2.Request) -> httpx2.Response:
        payload = (
            page([31, 32]) if "before" in request.url.params else page([33, 34], "last")
        )
        return httpx2.Response(200, json={"result": payload})

    async with httpx2.AsyncClient(
        base_url="https://api.test", transport=httpx2.MockTransport(handle)
    ) as client:
        assert await a._fetch_candles(client, "AAPL", "1m", 10, CandleCache()) == [
            bar(minute) for minute in range(31, 35)
        ]
