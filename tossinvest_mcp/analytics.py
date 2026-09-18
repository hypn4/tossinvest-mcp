"""REST collection and MCP orchestration; calculations and persistence live separately."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import httpx2
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from tossinvest_mcp.candle_cache import CandleCache, _SnapshotConflict
from tossinvest_mcp.candles import (
    Candle,
    CandleInput,
    _candle_key,
    _f,
    _overlap_consistent,
    _snapshot_is_stale,
    parse_candles,
)
from tossinvest_mcp.indicators import (
    _volume_context,
    compute_indicators,
    compute_vwap,
    summarize_microstructure,
)
from tossinvest_mcp.sessions import (
    SessionSelection,
    _minute_start,
    _resolve_session,
    _session_windows,
    session_context,
)

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)


_SYMBOL = Annotated[
    str,
    Field(
        # Same rule as the pinned SymbolQuery; a contract test detects drift.
        pattern=r"^[A-Za-z0-9.\-]+$",
        description="종목 심볼. KRX: 6자리 종목코드 "
        "(숫자 또는 영문·숫자 조합; 예: 005930, 0101N0), US: 영문 티커 (예: AAPL). "
        "영문 대/소문자, 숫자, '.', '-' 만 허용한다.",
    ),
]


_INTRADAY_BARS = 1500


_MAX_PAGES = 10


def _validate_signal_payload(value: Any, name: str) -> None:
    """Validate the containers consumed by the signal calculator, per endpoint.

    This is not a second full OpenAPI schema. Keep malformed optional data inside
    its own failure boundary instead of letting it break unrelated valid signals.
    """

    def records(rows: Any) -> list[dict[str, Any]]:
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"{name} must contain an array of objects")
        return rows

    if name == "candles":
        return  # Already validated by the shared candle collector.
    if name in ("price_limits", "orderbook"):
        if not isinstance(value, dict):
            raise ValueError(f"{name} must be an object")
        if name == "orderbook":
            for side in ("asks", "bids"):
                for row in records(value.get(side)):
                    volume = _f(row.get("volume"))
                    if volume is None or volume < 0:
                        raise ValueError(
                            "Orderbook volume must be finite and nonnegative"
                        )
    else:
        rows = records(value)
        if name == "stocks" and any(
            row.get("koreanMarketDetail") is not None
            and not isinstance(row["koreanMarketDetail"], dict)
            for row in rows
        ):
            raise ValueError("koreanMarketDetail must be an object or null")


def _error_detail(resp: httpx2.Response) -> str:
    """토스 에러 엔벨로프(ApiError{code,message,requestId})를 LLM 친화 메시지로.

    생성 툴(OpenAPITool)이 에러 바디를 노출하는 것과 일관되게, 분석 툴도 원인을 드러낸다.
    바디에 requestId 가 없으면 overview.md 안내대로 응답 헤더 추적 ID로 폴백한다.
    """
    try:
        err = resp.json().get("error")
    except (ValueError, AttributeError):
        err = None
    if isinstance(err, dict):
        rid = (
            err.get("requestId")
            or resp.headers.get("referenceId")
            or resp.headers.get("x-amz-cf-id")
        )
        return (
            f"토스 API {resp.status_code} [{err.get('code')}] "
            f"{err.get('message')} (requestId={rid})"
        )
    return f"토스 API {resp.status_code}: {resp.text[:200]}"


async def _result(
    client: httpx2.AsyncClient, path: str, params: dict[str, Any] | None = None
) -> Any:
    resp = await client.get(path, params=params)
    if resp.is_error:
        raise ToolError(_error_detail(resp))
    data = resp.json()
    return data.get("result", data) if isinstance(data, dict) else data


async def _candle_pages(
    client: httpx2.AsyncClient, symbol: str, interval: str
) -> AsyncGenerator[list[Candle], None]:
    """One validated, bounded cursor protocol for all candle requests.

    An empty/filtered page is not an end marker: only an absent/null cursor is.
    Callers may stop once enough valid bars are collected. If more are needed,
    cursor cycles and the page budget are errors, never partial-success signals.
    """
    before: str | None = None
    oldest: str | None = None
    visited: set[str] = set()
    for _ in range(_MAX_PAGES + 1):
        params: dict[str, Any] = {
            "symbol": symbol,
            "interval": interval,
            "count": 200,
            "adjusted": True,
        }
        if before is not None:
            params["before"] = before
        try:
            res = await _result(client, "/api/v1/candles", params)
            if not isinstance(res, dict) or not isinstance(res.get("candles"), list):
                # ruff: ignore[TRY004] -- Malformed response data shares the collector ValueError boundary.
                raise ValueError("Candle page must contain a candles array")
            cursor = res.get("nextBefore")
            if cursor is not None and (
                not isinstance(cursor, str) or not cursor.strip()
            ):
                raise ValueError("Candle nextBefore must be a nonempty string or null")
            parsed = parse_candles(res["candles"])
        except ValueError as exc:
            raise ToolError(f"잘못된 캔들 데이터: {exc}") from exc
        # Backward pages may overlap but must not rewrite any earlier page,
        # including a live bar or the overlap between two historical pages.
        if oldest is not None:
            parsed = [c for c in parsed if _candle_key(c) < oldest]
        if parsed:
            oldest = _candle_key(parsed[0])
        yield parsed
        if cursor is None:
            return
        if cursor in visited:
            raise ToolError("캔들 페이지 커서가 반복되어 조회를 완료할 수 없습니다.")
        visited.add(cursor)
        before = cursor  # Preserve the vendor's cursor verbatim.
    raise ToolError("캔들 페이지 조회 한도를 초과해 조회를 완료할 수 없습니다.")


async def _fetch_candles(
    client: httpx2.AsyncClient,
    symbol: str,
    interval: str,
    lookback: int,
    cache: CandleCache,
) -> list[Candle]:
    """Serialize one series, stage complete pages, then publish one checked snapshot."""
    async with cache.series_lock(symbol, interval):
        for _ in range(3):
            try:
                return await _collect_candle_snapshot(
                    client, symbol, interval, lookback, cache
                )
            except _SnapshotConflict:
                # A separate cache/process committed during HTTP. Never write the
                # old pages into its new series; start again from a fresh baseline.
                continue
    raise ToolError(
        "캔들 캐시가 다른 요청에서 계속 변경되어 조회를 완료하지 못했습니다. 다시 조회하세요."
    )


async def _collect_candle_snapshot(
    client: httpx2.AsyncClient,
    symbol: str,
    interval: str,
    lookback: int,
    cache: CandleCache,
) -> list[Candle]:
    baseline = await cache.snapshot(symbol, interval)
    fresh: list[Candle] = []
    closed: dict[str, Candle] = {}
    async with aclosing(_candle_pages(client, symbol, interval)) as pages:
        async for batch in pages:
            if not batch:
                continue
            if not fresh:
                fresh = batch
                if _snapshot_is_stale(baseline, fresh):
                    await cache.publish(symbol, interval, baseline, baseline)
                    return baseline[-lookback:]
                cached = baseline
                if cached and _overlap_consistent(cached, fresh) is not True:
                    cached = []
                closed = {_candle_key(c): c for c in cached}
                closed.update({_candle_key(c): c for c in fresh[:-1]})
            else:
                closed.update({_candle_key(c): c for c in batch})
            if len(closed) + 1 >= lookback:
                break
    if not fresh:
        await cache.publish(symbol, interval, baseline, baseline)
        return baseline[-lookback:]
    # Publish only after complete pagination or enough valid data, never on error.
    ordered = [closed[key] for key in sorted(closed)]
    await cache.publish(symbol, interval, baseline, ordered)
    return (ordered + [fresh[-1]])[-lookback:]


async def _session_anchor(
    client: httpx2.AsyncClient,
    symbol: str,
    candles: CandleInput,
    requested: str,
    cache: CandleCache | None = None,
    *,
    now: float | None = None,
) -> tuple[str | None, str | None, str | None, str | None]:
    """선택 세션 윈도를 시장 캘린더로 해석한다 → (start, end, name, active_name).

    US 종목만 캘린더 앵커. 명시 세션을 해석할 수 없으면 오류를 반환하며 다른 세션으로
    대체하지 않는다. auto에서만 KR/결측/호출 실패 시 갭 휴리스틱으로 폴백한다.
    숫자가 섞인 티커는 종목 정보로 시장을 확인한다(예: KR 0101N0).
    auto는 최신 분봉의 소속 세션, 명시 세션은 현재 시각 이전에 시작한 최신 인스턴스다.
    active_name은 데이터 지연 여부와 무관하게 현재 시각 기준이다. now는 epoch 초.
    """

    def unavailable(
        reason: str, active: str | None = None
    ) -> tuple[None, None, None, str | None]:
        if requested != "auto":
            raise ToolError(
                f"요청한 US 세션({requested})을 확인할 수 없습니다: {reason}. "
                "다른 세션 데이터로 대체하지 않습니다."
            )
        return None, None, None, active

    if not candles and requested == "auto":
        return None, None, None, None
    if symbol.isdigit():
        return unavailable("국내 종목에는 session=auto를 사용하세요")
    if any(char.isdigit() for char in symbol):
        # 영문이 포함됐다는 이유만으로 US 로 분류하면 국내 종목에 잘못된 세션이 적용된다.
        # 모호한 심볼만 조회하므로 일반 US 티커에는 추가 요청이 없다.
        try:
            stocks = await _result(client, "/api/v1/stocks", {"symbols": symbol})
        # ruff: ignore[BLE001] -- Optional session resolution falls back only for auto; explicit requests fail.
        except Exception:
            return unavailable("종목의 시장을 조회하지 못했습니다")
        if not isinstance(stocks, list) or not any(
            isinstance(stock, dict)
            and str(stock.get("symbol", "")).upper() == symbol.upper()
            and stock.get("currency") == "USD"
            for stock in stocks
        ):
            return unavailable("US 종목으로 확인되지 않았습니다")
    now = time.time() if now is None else now
    wall_clock = datetime.fromtimestamp(now, UTC)
    try:
        cal = await cache.get_calendar("US", now) if cache is not None else None
        try:
            windows = _session_windows(cal)
        except ValueError:
            windows = []
        # Invalid cached windows are not evidence that the upstream is unavailable.
        # Refresh once; malformed/failed fresh data follows the normal error policy.
        fetched = not windows
        if fetched:
            cal = await _result(client, "/api/v1/market-calendar/US", {})
            windows = _session_windows(cal)
        # 분봉은 종료 시각 표기다. 명시 세션은 봉이 전혀 없어도 실제 현재 시각으로 선택한다.
        reference = (
            _minute_start(candles[-1]["timestamp"])
            if requested == "auto"
            else wall_clock
        )
        chosen, _ = _resolve_session(windows, reference, requested)
        _, active = _resolve_session(windows, wall_clock, "auto")
        if fetched and windows and cache is not None:
            await cache.set_calendar("US", cal, now)
    # ruff: ignore[BLE001] -- Optional session resolution falls back only for auto; explicit requests fail.
    except Exception:
        return unavailable("유효한 시장 캘린더를 조회하지 못했습니다")
    if chosen is None:
        return unavailable("캘린더에 해당 세션 구간이 없습니다", active)
    return chosen["start"], chosen["end"], chosen["name"], active


async def _intraday_context(
    client: httpx2.AsyncClient,
    symbol: str,
    requested: str,
    cache: CandleCache,
) -> tuple[list[Candle], SessionSelection]:
    candles = await _fetch_candles(client, symbol, "1m", _INTRADAY_BARS, cache)
    now = time.time()
    start, end, name, active = await _session_anchor(
        client, symbol, candles, requested, cache, now=now
    )
    return candles, SessionSelection(requested, start, end, name, active, now)


def register_analytics(
    mcp: FastMCP,
    client: httpx2.AsyncClient,
    db_path: str | None = None,
    *,
    cache: CandleCache | None = None,
) -> CandleCache:
    """읽기 전용 분석 툴을 등록하고 소유자가 종료 시 닫아야 하는 캐시를 반환한다.

    서버 수명주기가 관리하는 cache를 주입할 수 있다. 독립 등록 시 db_path로 생성한다.
    """
    if cache is None:
        cache = CandleCache(db_path=db_path)

    @mcp.tool(annotations=_READ_ONLY)
    async def analyze_indicators(
        symbol: _SYMBOL,
        interval: Annotated[
            Literal["1m", "1d"],
            Field(
                description="봉 단위: 1d=일봉(중기 추세), "
                "1m=분봉(장중, 세션 앵커: 당일 세션 전체를 덮어 분석)."
            ),
        ] = "1d",
        lookback: Annotated[
            int,
            Field(
                ge=30,
                le=252,
                description="가져올 봉 수(30~252). 52주 고저 근사는 1d+252. "
                "interval=1d 에만 적용된다. 1m 은 lookback 을 무시하고 "
                "당일 세션 전체(약 1,500봉)를 덮는다.",
            ),
        ] = 120,
        session: Annotated[
            Literal["auto", "day", "pre", "regular", "after"],
            Field(
                description="1m 세션 선택: auto=최신 분봉이 속한 세션, "
                "day/pre/regular/after=현재 시각 이전에 시작한 최신 US 해당 세션. interval=1m 에만 적용. "
                "지표 대시보드는 롤링 윈도라 session 과 무관하게 동일하고, session.* 와 VWAP 만 선택 세션을 반영한다. "
                "명시 세션을 해석할 수 없으면 다른 세션으로 대체하지 않고 오류를 반환한다."
            ),
        ] = "auto",
    ) -> dict[str, Any]:
        """기술적 지표 대시보드(EMA/MACD/ADX/SuperTrend/RSI/Stochastic/Bollinger/ATR/OBV/MFI 등).

        가격/거래량을 정확히 계산해 값으로 반환하며, 매매 판단은 하지 않는다(해석은 호출자).

        interval=1m 은 당일 세션 전체를 가져와 분석하고 `session`(session_start/
        bars_in_session/session_high/session_low/session_complete)을 함께 반환한다.
        US 는 거의 24h 연속 거래라 갭으로 세션을 못 가르므로 시장 캘린더의 선택 세션 시작을
        앵커하고(KR 은 야간 갭 휴리스틱), session_complete=False 면 윈도가 세션 시작까지
        못 닿아 고저가 불완전함을 뜻한다. 표준 관례대로 지표 자체는 세션마다 리셋하지 않는
        롤링 윈도로 계산하므로(차트 플랫폼과 동일), 장중 실제 고저는 롤링 윈도의 range 가
        아니라 session_high/low 를 참조해야 한다.
        """
        if interval == "1m":
            candles, selected = await _intraday_context(client, symbol, session, cache)
            sess = session_context(candles, selected.start, selected.end) or {
                "session_start": None,
                "bars_in_session": 0,
                "session_high": None,
                "session_low": None,
                "session_complete": False,
            }
            return {
                "symbol": symbol,
                "interval": interval,
                **selected.metadata(bool(candles)),
                **compute_indicators(candles),
                "session": {
                    "name": selected.name,
                    **sess,
                    "in_progress": selected.in_progress,
                },
            }
        candles = await _fetch_candles(client, symbol, interval, lookback, cache)
        return {"symbol": symbol, "interval": interval, **compute_indicators(candles)}

    @mcp.tool(annotations=_READ_ONLY)
    async def intraday_vwap(
        symbol: _SYMBOL,
        session: Annotated[
            Literal["auto", "day", "pre", "regular", "after"],
            Field(
                description="세션 선택: auto=최신 분봉이 속한 세션, "
                "day/pre/regular/after=현재 시각 이전에 시작한 최신 US 해당 세션. "
                "해당 세션에 데이터가 없으면 이전 날짜 봉으로 대체하지 않는다. "
                "명시 세션의 캘린더 해석 실패는 오류이며, 추정 폴백은 auto에만 허용한다."
            ),
        ] = "auto",
    ) -> dict[str, Any]:
        """장중 세션 기준 VWAP(거래량가중평균가)과 현재가 괴리율.

        US 는 시장 캘린더로 선택 세션(`session`)의 시작에 앵커하고, KR 은 야간 갭을 세션 경계로
        앵커한다. session_complete=False 면 윈도가 세션 시작까지 못 닿아 VWAP 가 세션 일부만
        반영함을 뜻한다. active_session 은 현재 열린 세션(KR/폴백 시 null).
        """
        candles, selected = await _intraday_context(client, symbol, session, cache)
        result = compute_vwap(candles, selected.start, selected.end)
        if result is None:
            result = {
                "vwap": None,
                "last_price": None,
                "deviation_pct": None,
                "bars_in_session": 0,
                "session_start": None,
                "session_complete": False,
                "note": "선택 세션에 봉 없음(윈도 밖)"
                if selected.name is not None
                else "데이터 없음",
            }
        return {
            "symbol": symbol,
            "name": selected.name,
            **selected.metadata(bool(candles)),
            **result,
            "in_progress": selected.in_progress,
        }

    @mcp.tool(annotations=_READ_ONLY)
    async def get_market_signals(symbol: _SYMBOL) -> dict[str, Any]:
        """호재/악재 판단에 쓰는 **데이터 파생 신호 사실 대시보드**(점수화하지 않음).

        경고(투자위험/경고/과열/정리매매)/KR 거래정지/상하한가 근접/호가 불균형/체결 흐름/거래량 급증을
        구조화해 반환한다. 호재/악재 분류는 호출자(LLM)가 한다. 뉴스가 아니다.

        부분 실패 내성: 7개 엔드포인트를 병렬 호출하고, 일부가 실패해도 성공한 신호만 모아 반환하며
        실패 항목은 `unavailable` 에 표기한다(US/KR 엔드포인트 거동 차이/일시 오류에 강건).
        """
        results = await asyncio.gather(
            _result(client, f"/api/v1/stocks/{symbol}/warnings"),
            _result(client, "/api/v1/stocks", {"symbols": symbol}),
            _result(client, "/api/v1/price-limits", {"symbol": symbol}),
            _result(client, "/api/v1/prices", {"symbols": symbol}),
            _result(client, "/api/v1/orderbook", {"symbol": symbol}),
            _result(client, "/api/v1/trades", {"symbol": symbol, "count": 50}),
            _fetch_candles(client, symbol, "1d", 20, cache),
            return_exceptions=True,
        )
        unavailable: list[str] = []

        def _ok(value: Any, name: str, default: Any) -> Any:
            if isinstance(value, Exception):
                unavailable.append(name)
                return default
            if isinstance(value, BaseException):
                raise value  # In particular, never turn cancellation into data.
            try:
                _validate_signal_payload(value, name)
            except ValueError:
                unavailable.append(name)
                return default
            return value

        warnings = _ok(results[0], "warnings", [])
        stocks = _ok(results[1], "stocks", [])
        limits = _ok(results[2], "price_limits", {})
        prices = _ok(results[3], "prices", [])
        orderbook = _ok(results[4], "orderbook", {})
        trades = _ok(results[5], "trades", [])
        ctx = _ok(results[6], "candles", [])

        kr_detail = stocks[0].get("koreanMarketDetail") if stocks else None
        # A valid empty list is still missing evidence for the requested symbol.
        # Never use a different symbol's quote or invent a price of zero.
        last_price = _f(
            next(
                (
                    row.get("lastPrice")
                    for row in prices
                    if str(row.get("symbol", "")).upper() == symbol.upper()
                ),
                None,
            )
        )
        if (last_price is None or last_price <= 0) and "prices" not in unavailable:
            unavailable.append("prices")
        facts = summarize_microstructure(
            warnings=warnings,
            kr_detail=kr_detail,
            last_price=last_price,
            limits=limits,
            orderbook=orderbook,
            trades=trades,
            volume_ctx=_volume_context(ctx),
        )
        if unavailable:
            # Missing evidence is not an empty book, zero flow or absent risk.
            fields = {
                "warnings": "warnings",
                "stocks": "kr_flags",
                "price_limits": "limit",
                "orderbook": "orderbook",
                "trades": "trade_flow",
                "candles": "volume_surge",
            }
            for name in unavailable:
                # A missing quote affects proximity, not separately known limits.
                if name in fields:
                    facts[fields[name]] = None
            facts["unavailable"] = unavailable
        return {"symbol": symbol, **facts}

    return cache
