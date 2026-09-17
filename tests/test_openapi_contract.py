"""Pinned REST contract regressions; all HTTP requests use MockTransport."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastmcp import Client
from pydantic import SecretStr

from tossinvest_mcp.config import Settings
from tossinvest_mcp.server import build_server, load_spec

BASE = "https://openapi.tossinvest.com"
TREND_TOOLS = [
    ("getStockInvestorTrading", "investor-trading"),
    ("getStockProgramTrades", "program-trades"),
    ("getStockShortSelling", "short-selling"),
    ("getStockCreditTrades", "credit-trades"),
    ("getStockSecuritiesLending", "securities-lending"),
]


def test_pinned_spec_version_and_operations() -> None:
    spec = load_spec()
    assert spec["info"]["version"] == "1.2.17"
    assert spec["openapi"] == "3.1.0"
    assert len(spec["paths"]) == 33
    assert len(spec["components"]["schemas"]) == 90
    operations = [
        operation["operationId"]
        for path in spec["paths"].values()
        for method, operation in path.items()
        if method
        in {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
    ]
    assert len(operations) == len(set(operations)) == 36


async def test_list_stocks_filters_and_response() -> None:
    captured: list[httpx.Request] = []
    payload = {
        "result": [
            {
                "symbol": "0101N0",
                "name": "테스트 종목",
                "securityType": "STOCK",
                "isCommonShare": False,
                "isinCode": "KR70101N0000",
            }
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(handler)
    ) as http:
        async with Client(build_server(client=http)) as client:
            result = await client.call_tool(
                "listStocks",
                {
                    "market": "KOSPI",
                    "status": "ACTIVE",
                    "securityType": "STOCK",
                    "commonShare": False,
                },
            )
    assert not result.is_error
    assert result.data == payload
    assert len(captured) == 1
    assert captured[0].method == "GET"
    assert captured[0].url.path == "/api/v1/stocks/all"
    assert dict(captured[0].url.params) == {
        "market": "KOSPI",
        "status": "ACTIVE",
        "securityType": "STOCK",
        "commonShare": "false",
    }
    assert "X-Tossinvest-Account" not in captured[0].headers


@pytest.mark.parametrize(("name", "suffix"), TREND_TOOLS)
async def test_stock_trend_pagination_and_nullable_examples(
    name: str, suffix: str
) -> None:
    path = f"/api/v1/stocks/{{symbol}}/{suffix}"
    spec = load_spec()
    assert path in spec["paths"], f"Missing upstream operation: {name}"
    examples = spec["paths"][path]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["examples"]
    captured: list[httpx.Request] = []
    # Exercise every official example, including intraday nulls and empty pages.
    payloads = [example["value"] for example in examples.values()]
    responses = iter(payloads)

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=next(responses))

    async with httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(handler)
    ) as http:
        async with Client(build_server(client=http)) as client:
            for payload in payloads:
                result = await client.call_tool(
                    name,
                    {
                        "symbol": "0101N0",
                        "count": 2,
                        "until": "2026-07-17",
                    },
                )
                assert not result.is_error
                assert result.data == payload
    assert len(captured) == len(payloads)
    for request in captured:
        assert request.method == "GET"
        assert request.url.path == f"/api/v1/stocks/0101N0/{suffix}"
        assert dict(request.url.params) == {"count": "2", "until": "2026-07-17"}
        assert "X-Tossinvest-Account" not in request.headers


async def test_opg_is_exposed_in_generated_order_input_schema() -> None:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]  # BaseSettings 런타임 옵션
        client_id="test",
        client_secret=SecretStr("test"),
        enable_trading=True,
        cache_db_path=None,
    )

    def no_network(request: httpx.Request) -> httpx.Response:
        raise AssertionError(
            f"Schema inspection must not send requests: {request.method}"
        )

    async with httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(no_network)
    ) as http:
        tool = await build_server(settings, client=http).get_tool("createOrder")
        assert tool is not None

        def time_in_force_enums(node: Any) -> list[list[str]]:
            if isinstance(node, dict):
                enums = []
                for key, value in node.items():
                    if (
                        key == "timeInForce"
                        and isinstance(value, dict)
                        and "enum" in value
                    ):
                        enums.append(value["enum"])
                    enums.extend(time_in_force_enums(value))
                return enums
            if isinstance(node, list):
                return [enum for item in node for enum in time_in_force_enums(item)]
            return []

        assert ["DAY", "CLS", "OPG"] in time_in_force_enums(tool.parameters)
