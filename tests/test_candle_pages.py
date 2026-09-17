"""Validate complete candle pages before publishing snapshots; no live HTTP."""

from __future__ import annotations

import json
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP

from tossinvest_mcp import analytics as a


def bar(minute: int, price: float = 50.0) -> dict[str, Any]:
    return {
        "timestamp": f"2026-09-16T13:{minute:02d}:00Z",
        "open": price,
        "high": price,
        "low": price,
        "close": price,
        "volume": 1.0,
    }


def raw(candle: dict[str, Any]) -> dict[str, Any]:
    return {
        "timestamp": candle["timestamp"],
        "volume": str(candle["volume"]),
        **{f"{key}Price": str(candle[key]) for key in ("open", "high", "low", "close")},
    }


def page(minutes: list[int], cursor: Any = None) -> dict[str, Any]:
    return {"candles": [raw(bar(minute)) for minute in minutes], "nextBefore": cursor}


@pytest.mark.parametrize("mode", ["uncached", "memory", "sqlite"])
@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        {"maintenance": True},
        {"candles": None},
        {"candles": {}},
        {"candles": ""},
        {"candles": [None]},
        {"candles": [True]},
    ],
)
async def test_malformed_older_page_is_not_a_successful_end_of_history(
    tmp_path: Path,
    mode: str,
    bad: Any,
) -> None:
    cache = (
        None
        if mode == "uncached"
        else a.CandleCache(
            db_path=str(tmp_path / "candles.db") if mode == "sqlite" else None
        )
    )
    baseline = [bar(30, 100.0)]
    with closing(cache) if cache is not None else nullcontext():
        if cache is not None:
            cache.extend_candles("AAPL", "1m", baseline)

        def handle(request: httpx.Request) -> httpx.Response:
            payload = bad if "before" in request.url.params else page([33, 34], "older")
            return httpx.Response(200, json={"result": payload})

        async with httpx.AsyncClient(
            base_url="https://api.test", transport=httpx.MockTransport(handle)
        ) as client:
            with pytest.raises(a.ToolError, match="캔들"):
                await a._fetch_candles(client, "AAPL", "1m", 5, cache)
        if cache is not None:
            assert cache.get_candles("AAPL", "1m") == baseline
            assert cache.snapshot("AAPL", "1m") == baseline


@pytest.mark.parametrize("cursor", [False, 3, [], {}, "", "   "])
async def test_invalid_cursor_is_rejected_before_cache_publication(cursor: Any) -> None:
    with closing(a.CandleCache()) as cache:
        async with httpx.AsyncClient(
            base_url="https://api.test",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"result": page([33, 34], cursor)}
                )
            ),
        ) as client:
            with pytest.raises(a.ToolError, match="캔들"):
                await a._fetch_candles(client, "AAPL", "1m", 2, cache)
        assert cache.snapshot("AAPL", "1m") == []


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("empty_first", [False, True])
@pytest.mark.parametrize("missing_values", [False, True])
async def test_empty_or_missing_only_page_with_cursor_does_not_end_pagination(
    cached: bool,
    empty_first: bool,
    missing_values: bool,
) -> None:
    cache = a.CandleCache() if cached else None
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

    def handle(request: httpx.Request) -> httpx.Response:
        cursors.append(request.url.params.get("before"))
        return httpx.Response(200, json={"result": replies[len(cursors) - 1]})

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handle)
    ) as client:
        result = await a._fetch_candles(
            client, "AAPL", "1m", 2 if empty_first else 3, cache
        )
    assert result == (
        [bar(30), bar(31)] if empty_first else [bar(31), bar(33), bar(34)]
    )
    assert cursors == ([None, "more"] if empty_first else [None, "gap", "more"])
    if cache is not None:
        assert bar(31 if empty_first else 34) not in cache.get_candles("AAPL", "1m")


@pytest.mark.parametrize("mode", ["uncached", "memory", "sqlite"])
@pytest.mark.parametrize("stop", ["cycle", "budget"])
async def test_unfinished_pagination_never_replaces_a_valid_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    stop: str,
) -> None:
    if stop == "budget":
        monkeypatch.setattr(a, "_MAX_PAGES", 1)
    cache = (
        None
        if mode == "uncached"
        else a.CandleCache(
            db_path=str(tmp_path / "pages.db") if mode == "sqlite" else None
        )
    )
    baseline = [bar(29, 100.0)]
    calls = 0
    with closing(cache) if cache is not None else nullcontext():
        if cache is not None:
            cache.extend_candles("AAPL", "1m", baseline)

        def handle(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            assert calls <= 2, "Must fail without spinning or requesting a third page"
            payload = (
                page([33, 34], "older")
                if calls == 1
                else page([31, 32], "older" if stop == "cycle" else "further")
            )
            return httpx.Response(200, json={"result": payload})

        async with httpx.AsyncClient(
            base_url="https://api.test", transport=httpx.MockTransport(handle)
        ) as client:
            with pytest.raises(a.ToolError, match="캔들"):
                await a._fetch_candles(client, "AAPL", "1m", 6, cache)
        assert calls == 2
        if cache is not None:
            assert cache.get_candles("AAPL", "1m") == baseline
            assert cache.snapshot("AAPL", "1m") == baseline


@pytest.mark.parametrize("cursor_present", [False, True])
async def test_legitimate_short_final_page_is_allowed(cursor_present: bool) -> None:
    payload = page([33, 34])
    if not cursor_present:
        del payload["nextBefore"]
    async with httpx.AsyncClient(
        base_url="https://api.test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"result": payload})
        ),
    ) as client:
        assert await a._fetch_candles(client, "AAPL", "1m", 10) == [bar(33), bar(34)]


async def test_enough_data_does_not_fetch_unneeded_pages() -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert "before" not in request.url.params
        return httpx.Response(200, json={"result": page([33, 34], "not-needed")})

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handle)
    ) as client:
        assert await a._fetch_candles(client, "AAPL", "1m", 2) == [bar(33), bar(34)]
    assert calls == 1


@pytest.mark.parametrize("tool_name", ["analyze_indicators", "intraday_vwap"])
async def test_mcp_page_error_keeps_snapshot_and_later_recovers(
    tmp_path: Path,
    tool_name: str,
) -> None:
    broken = True
    baseline = [bar(30, 100.0)]

    def handle(request: httpx.Request) -> httpx.Response:
        payload = (
            ([] if broken else page([31, 32]))
            if "before" in request.url.params
            else page([33, 34], "older")
        )
        return httpx.Response(200, json={"result": payload})

    with closing(a.CandleCache(db_path=str(tmp_path / "mcp.db"))) as cache:
        cache.extend_candles("005930", "1m", baseline)
        async with httpx.AsyncClient(
            base_url="https://api.test", transport=httpx.MockTransport(handle)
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
                assert cache.get_candles("005930", "1m") == baseline
                assert cache.snapshot("005930", "1m") == baseline
                broken = False
                result = await client.call_tool(tool_name, arguments)
                assert not result.is_error
                json.dumps(result.data, allow_nan=False)
                assert result.data.get("bars", result.data.get("bars_in_session")) == 4
        assert cache.snapshot("005930", "1m") == [bar(31), bar(32), bar(33)]


@pytest.mark.parametrize("cached", [False, True])
async def test_later_overlapping_pages_cannot_rewrite_newer_page_values(
    cached: bool,
) -> None:
    replies = [
        page([34, 35], "first-older"),
        page([32, 33], "second-older"),
        {"candles": [raw(bar(31)), raw(bar(32, 999.0)), raw(bar(35, 999.0))]},
    ]
    calls = 0
    cache = a.CandleCache() if cached else None

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        result = replies[calls]
        calls += 1
        return httpx.Response(200, json={"result": result})

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handle)
    ) as client:
        result = await a._fetch_candles(client, "AAPL", "1m", 5, cache)
    assert result == [bar(minute) for minute in range(31, 36)]
    if cache is not None:
        assert cache.snapshot("AAPL", "1m") == [bar(minute) for minute in range(31, 35)]
    assert calls == 3


@pytest.mark.parametrize("cached", [False, True])
async def test_invalid_json_is_a_page_error(cached: bool) -> None:
    cache = a.CandleCache() if cached else None
    async with httpx.AsyncClient(
        base_url="https://api.test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text="not JSON")
        ),
    ) as client:
        with pytest.raises(a.ToolError, match="캔들"):
            await a._fetch_candles(client, "AAPL", "1m", 2, cache)


@pytest.mark.parametrize("bad", [None, {}, []])
async def test_malformed_latest_page_is_not_disguised_as_stale_cache(bad: Any) -> None:
    baseline = [bar(30)]
    with closing(a.CandleCache()) as cache:
        cache.extend_candles("AAPL", "1m", baseline)
        async with httpx.AsyncClient(
            base_url="https://api.test",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"result": bad})
            ),
        ) as client:
            with pytest.raises(a.ToolError, match="캔들"):
                await a._fetch_candles(client, "AAPL", "1m", 2, cache)
        assert cache.snapshot("AAPL", "1m") == baseline


async def test_terminal_cursor_on_last_allowed_page_is_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(a, "_MAX_PAGES", 1)

    def handle(request: httpx.Request) -> httpx.Response:
        payload = (
            page([31, 32]) if "before" in request.url.params else page([33, 34], "last")
        )
        return httpx.Response(200, json={"result": payload})

    async with httpx.AsyncClient(
        base_url="https://api.test", transport=httpx.MockTransport(handle)
    ) as client:
        assert await a._fetch_candles(client, "AAPL", "1m", 10) == [
            bar(minute) for minute in range(31, 35)
        ]
