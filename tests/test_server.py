"""정적 검증: 자격증명 없이 동작. 핀된 스펙으로 서버가 올바르게 조립되는지 확인."""

from __future__ import annotations

import httpx2
import pytest
from fastmcp import Client, FastMCP
from mcp.types import GetPromptResult, TextContent
from pydantic import SecretStr

from tossinvest_mcp.config import Settings
from tossinvest_mcp.server import build_server, load_spec

# 거래 비활성(기본) 시 노출되는 읽기 전용 툴
READ_ONLY_TOOLS = {
    # Market Data
    "getOrderbook",
    "getPrices",
    "getTrades",
    "getPriceLimit",
    "getCandles",
    # Stock Info
    "getStocks",
    "listStocks",
    "getStockWarnings",
    "getStockInvestorTrading",
    "getStockProgramTrades",
    "getStockShortSelling",
    "getStockCreditTrades",
    "getStockSecuritiesLending",
    # Market Info
    "getExchangeRate",
    "getKrMarketCalendar",
    "getUsMarketCalendar",
    # Ranking
    "getRankings",
    "getInvestorTradingRankings",
    # Sector
    "listSectors",
    "getSector",
    "getSectorStocks",
    "getSectorEtfs",
    "getSectorRankings",
    # Market Indicators
    "getMarketIndicatorPrices",
    "getMarketIndicatorCandles",
    "getMarketIndicatorInvestorTrading",
    # Account / Asset
    "getAccounts",
    "getHoldings",
    "getTransactions",
    # Order History
    "getOrders",
    "getOrder",
    # Order Info
    "getBuyingPower",
    "getSellableQuantity",
    "getCommissions",
    # Conditional Order History
    "getConditionalOrders",
    "getConditionalOrder",
    # 계산형 분석 툴(analytics.py)
    "analyze_indicators",
    "intraday_vwap",
    "get_market_signals",
}
# 거래 활성 시 추가로 노출되는 주문/조건주문 변경 툴 6개
TRADING_TOOLS = {
    "createOrder",
    "modifyOrder",
    "cancelOrder",
    "createConditionalOrder",
    "modifyConditionalOrder",
    "cancelConditionalOrder",
}
ALL_TOOLS = READ_ONLY_TOOLS | TRADING_TOOLS


def _mock_client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient(base_url="https://openapi.tossinvest.com")


def _trading_settings(*, enable_trading: bool) -> Settings:
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]  # BaseSettings 런타임 옵션
        client_id="test",
        client_secret=SecretStr("test"),
        enable_trading=enable_trading,
        cache_db_path=None,
    )


def _prompt_text(result: GetPromptResult) -> str:
    content = result.messages[0].content
    assert isinstance(content, TextContent)
    return content.text


async def test_default_is_read_only_tools() -> None:
    client = _mock_client()
    try:
        names = {t.name for t in await build_server(client=client).list_tools()}
        assert "issueOAuth2Token" not in names, "토큰 발급은 인증 계층 담당 -> 툴 제외"
        assert names.isdisjoint(TRADING_TOOLS), "기본은 읽기 전용 -> 주문 변경 툴 제외"
        assert names == READ_ONLY_TOOLS
    finally:
        await client.aclose()


async def test_enable_trading_exposes_all_tools() -> None:
    client = _mock_client()
    try:
        mcp = build_server(_trading_settings(enable_trading=True), client=client)
        names = {t.name for t in await mcp.list_tools()}
        assert TRADING_TOOLS <= names, "거래 활성 시 주문 변경 툴 노출"
        assert names == ALL_TOOLS
    finally:
        await client.aclose()


async def test_all_read_tools_are_annotated_read_only() -> None:
    async with _mock_client() as client:
        for tool in await build_server(client=client).list_tools():
            assert tool.name in READ_ONLY_TOOLS
            ann = tool.annotations
            assert ann is not None, tool.name
            assert ann.read_only_hint is True, tool.name
            assert ann.destructive_hint is False, tool.name
            assert ann.idempotent_hint is True, tool.name


async def test_order_tool_annotated_destructive() -> None:
    client = _mock_client()
    try:
        mcp = build_server(_trading_settings(enable_trading=True), client=client)
        create = await mcp.get_tool("createOrder")
        assert create is not None
        ann = create.annotations
        assert ann is not None
        assert ann.destructive_hint is True
        assert ann.read_only_hint is False
        assert ann.idempotent_hint is False  # 이중주문 위험 -> 비멱등
    finally:
        await client.aclose()


async def test_analytics_tool_params_documented() -> None:
    # MCP best practice: 파라미터 설명은 스키마에 있어야 한다(docstring 산문만으로는 부족).
    client = _mock_client()
    try:
        mcp = build_server(client=client)
        for name in ("analyze_indicators", "intraday_vwap", "get_market_signals"):
            tool = await mcp.get_tool(name)
            assert tool is not None, name
            props = tool.parameters.get("properties", {})
            assert props and all(p.get("description") for p in props.values()), name
        analyze = await mcp.get_tool("analyze_indicators")
        assert analyze is not None
        lookback = analyze.parameters["properties"]["lookback"]
        assert lookback.get("minimum") == 30 and lookback.get("maximum") == 252
    finally:
        await client.aclose()


async def test_market_signals_resilient_to_partial_failure() -> None:
    # 호가만 실패시켜도 전체 신호가 죽지 않고, 성공 신호 + unavailable 표기를 반환해야 한다.
    def handler(req: httpx2.Request) -> httpx2.Response:
        path = req.url.path
        if path.endswith("/warnings"):
            return httpx2.Response(
                200,
                json={
                    "result": [
                        {
                            "warningType": "OVERHEATED",
                            "startDate": "2026-05-01",
                            "endDate": None,
                        }
                    ]
                },
            )
        if path == "/api/v1/orderbook":
            return httpx2.Response(
                500,
                json={
                    "error": {"code": "OB", "message": "호가 오류", "requestId": "r"}
                },
            )
        if path == "/api/v1/candles":
            return httpx2.Response(
                200, json={"result": {"candles": [], "nextBefore": None}}
            )
        if path == "/api/v1/price-limits":
            return httpx2.Response(200, json={"result": {}})
        return httpx2.Response(200, json={"result": []})  # stocks/prices/trades

    client = httpx2.AsyncClient(
        base_url="https://openapi.tossinvest.com",
        transport=httpx2.MockTransport(handler),
    )
    try:
        async with Client(build_server(client=client)) as c:
            data = (await c.call_tool("get_market_signals", {"symbol": "005930"})).data
        assert "orderbook" in data["unavailable"]  # 실패 항목 표기
        assert data["warnings"][0]["type"] == "OVERHEATED"  # 성공 신호는 살아있음
    finally:
        await client.aclose()


# 등록되는 워크플로 프롬프트(거래 활성화와 무관하게 항상 노출)
PROMPTS = {
    "포트폴리오_분석",
    "오늘_장_열리나",
    "매수_전_체크리스트",
    "종합_시세_브리핑",
    "차트_분석",
    "호재악재_신호_점검",
}


async def test_prompts_registered() -> None:
    client = _mock_client()
    try:
        names = {p.name for p in await build_server(client=client).list_prompts()}
        assert names == PROMPTS
    finally:
        await client.aclose()


async def test_pre_buy_prompt_takes_symbol() -> None:
    client = _mock_client()
    try:
        prompt = await build_server(client=client).get_prompt("매수_전_체크리스트")
        assert prompt is not None
        assert {arg.name for arg in (prompt.arguments or [])} == {"symbol"}
    finally:
        await client.aclose()


async def test_overseas_prompts_reference_exchange_rate() -> None:
    # 해외(외화) 종목은 환율 확인이 필수 -> 관련 프롬프트가 getExchangeRate 를 안내해야 한다.
    http = _mock_client()
    try:
        async with Client(build_server(client=http)) as client:
            pre_buy = await client.get_prompt("매수_전_체크리스트", {"symbol": "AAPL"})
            assert "getExchangeRate" in _prompt_text(pre_buy)
            portfolio = await client.get_prompt("포트폴리오_분석")
            assert "getExchangeRate" in _prompt_text(portfolio)
    finally:
        await http.aclose()


async def test_account_without_default_is_required_before_http() -> None:
    calls: list[httpx2.Request] = []

    def upstream(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(400)

    async with (
        httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(upstream)
        ) as http,
        Client(build_server(client=http)) as client,
    ):
        tool = next(t for t in await client.list_tools() if t.name == "getHoldings")
        assert "X-Tossinvest-Account" in tool.input_schema["required"]
        for args in (
            {},
            {"X-Tossinvest-Account": ""},
            {"X-Tossinvest-Account": None},
            {"X-Tossinvest-Account": "7\n"},
            {"X-Tossinvest-Account": "７"},
        ):
            result = await client.call_tool("getHoldings", args, raise_on_error=False)
            assert result.is_error
    assert calls == []


async def test_create_order_rejects_unknown_tool_arguments_before_http() -> None:
    calls: list[httpx2.Request] = []

    def upstream(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(200, json={"result": {"orderId": "offline-order"}})

    async with (
        httpx2.AsyncClient(
            base_url="https://api.test", transport=httpx2.MockTransport(upstream)
        ) as http,
        Client(
            build_server(_trading_settings(enable_trading=True), client=http)
        ) as client,
    ):
        args = {
            "X-Tossinvest-Account": "7",
            "body": {
                "symbol": "AAPL",
                "side": "BUY",
                "orderType": "MARKET",
                "quantity": "1",
            },
        }
        rejected = await client.call_tool_mcp(
            "createOrder", {**args, "orderAmount": "10"}
        )
        assert rejected.is_error
        assert not calls
        accepted = await client.call_tool_mcp("createOrder", args)
        assert not accepted.is_error
    assert len(calls) == 1


async def test_account_scoped_tool_exposes_optional_header_with_default() -> None:
    client = _mock_client()
    client.headers["X-Tossinvest-Account"] = "7"
    try:
        mcp: FastMCP = build_server(client=client)
        holdings = await mcp.get_tool("getHoldings")
        assert holdings is not None
        props = holdings.parameters.get("properties", {})
        required = holdings.parameters.get("required", [])
        assert "X-Tossinvest-Account" in props
        assert "X-Tossinvest-Account" not in required  # 기본값 + 호출시 override

        # 비계좌 엔드포인트엔 계좌 헤더가 없어야 한다
        prices = await mcp.get_tool("getPrices")
        assert prices is not None
        assert "X-Tossinvest-Account" not in prices.parameters.get("properties", {})
        assert "symbols" in prices.parameters.get("required", [])
    finally:
        await client.aclose()


@pytest.mark.parametrize("client_account", [None, "8"])
async def test_injected_client_respects_account_defaults_without_mutation(
    client_account: str | None,
) -> None:
    key = "X-Tossinvest-Account"
    sent: list[str] = []
    payload = load_spec()["paths"]["/api/v1/holdings"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["examples"]["emptyHoldings"]["value"]

    def upstream(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.headers[key])
        return httpx2.Response(200, json=payload)

    config = _trading_settings(enable_trading=False)
    config.default_account_seq = 7
    async with httpx2.AsyncClient(
        base_url="https://api.test",
        headers={key: client_account} if client_account is not None else None,
        transport=httpx2.MockTransport(upstream),
    ) as http:
        async with Client(build_server(config, client=http)) as client:
            invalid = await client.call_tool_mcp("getHoldings", {key: None})
            assert invalid.is_error
            for args in ({}, {key: "9"}, {}):
                await client.call_tool("getHoldings", args)
        assert http.headers.get(key) == client_account
    default = client_account if client_account is not None else "7"
    assert sent == [default, "9", default]
