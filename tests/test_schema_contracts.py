"""Generated tool contracts exercised over MCP with offline HTTP transports."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from fastmcp import Client
from jsonschema import Draft202012Validator
from pydantic import SecretStr

from tossinvest_mcp.config import Settings
from tossinvest_mcp.server import build_server, load_spec

_BASE_URL = "https://example.invalid"
_ORDER_PATH = "/api/v1/orders"
_STOCK_PATH = "/api/v1/stocks"
_ACCOUNT = {"X-Tossinvest-Account": "1"}


@pytest.fixture(scope="module")
def order_bodies() -> tuple[dict[str, Any], dict[str, Any]]:
    operation = load_spec()["paths"][_ORDER_PATH]["post"]
    examples = operation["requestBody"]["content"]["application/json"]["examples"]
    quantity = examples["krLimitBuy"]["value"]
    amount = examples["usMarketBuyAmount"]["value"]
    market = {"symbol": "AAPL", "side": "BUY", "orderType": "MARKET"}
    return {
        "limit quantity": quantity,
        "market fractional quantity": examples["usMarketSellFractionalQuantity"][
            "value"
        ],
        "market amount": amount,
    }, {
        "market with both": {**amount, "quantity": "1"},
        "limit with both": {**quantity, "orderAmount": "100.5"},
        "market with both, one malformed": {**amount, "quantity": None},
        "market with neither": market,
        "malformed amount alone": {**market, "orderAmount": "not-a-decimal"},
    }


@pytest.fixture
async def order_client() -> AsyncIterator[tuple[Client, list[httpx2.Request]]]:
    captured: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json={"result": {"orderId": "offline-order"}})

    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        client_id="offline",
        client_secret=SecretStr("offline"),
        enable_trading=True,
        validate_output=True,
        cache_db_path=None,
    )
    async with (
        httpx2.AsyncClient(
            base_url=_BASE_URL, transport=httpx2.MockTransport(handle)
        ) as http,
        Client(build_server(settings, client=http), mode="2026-07-28") as client,
    ):
        yield client, captured


async def test_create_order_publishes_exclusive_sizing_schema(
    order_client: tuple[Client, list[httpx2.Request]],
    order_bodies: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    client, captured = order_client
    tool = next(
        tool for tool in await client.list_tools() if tool.name == "createOrder"
    )
    schema = tool.input_schema
    body_schema = schema["properties"]["body"]
    assert "oneOf" in body_schema and "anyOf" not in body_schema
    validator = Draft202012Validator(schema)
    valid, invalid = order_bodies
    for label, body in valid.items():
        assert validator.is_valid({**_ACCOUNT, "body": body}), label
    for label, body in invalid.items():
        assert not validator.is_valid({**_ACCOUNT, "body": body}), label
    assert not captured


async def test_create_order_enforces_sizing_for_raw_mcp_calls(
    order_client: tuple[Client, list[httpx2.Request]],
    order_bodies: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    client, captured = order_client
    valid, invalid = order_bodies
    # Raw tools/call requests do not consult or validate against tools/list.
    for label, body in invalid.items():
        result = await client.call_tool_mcp("createOrder", {**_ACCOUNT, "body": body})
        assert not captured, label
        assert result.is_error, label
    for label, body in valid.items():
        result = await client.call_tool_mcp("createOrder", {**_ACCOUNT, "body": body})
        assert not result.is_error, (label, result.content)
    assert [json.loads(request.content) for request in captured] == list(valid.values())
    for request in captured:
        assert (request.method, request.url.path) == ("POST", _ORDER_PATH)
        assert request.headers["X-Tossinvest-Account"] == "1"


async def test_get_stocks_only_etf_rows_may_omit_english_name() -> None:
    response = load_spec()["paths"][_STOCK_PATH]["get"]["responses"]["200"]
    examples = response["content"]["application/json"]["examples"]
    etf_payload = examples["etf"]["value"]
    (etf,) = etf_payload["result"]
    (stock,) = examples["krxStock"]["value"]["result"]
    valid = (
        etf_payload,
        {"result": [etf, stock, {**etf, "englishName": "KODEX 200"}]},
    )
    invalid = {
        "non-ETF missing englishName": {
            "result": [etf, _without(stock, "englishName")]
        },
        "FOREIGN_ETF missing englishName": {
            "result": [{**etf, "securityType": "FOREIGN_ETF"}]
        },
        "ETF with null englishName": {"result": [{**etf, "englishName": None}]},
        "ETF with non-string englishName": {"result": [{**etf, "englishName": 123}]},
        "ETF missing another required field": {"result": [_without(etf, "symbol")]},
        "ETF with invalid currency": {"result": [{**etf, "currency": "invalid"}]},
    }
    responses = iter((*valid, *invalid.values()))

    def handle(request: httpx2.Request) -> httpx2.Response:
        assert (request.method, request.url.path) == ("GET", _STOCK_PATH)
        return httpx2.Response(200, json=next(responses))

    async with (
        httpx2.AsyncClient(
            base_url=_BASE_URL, transport=httpx2.MockTransport(handle)
        ) as http,
        Client(build_server(client=http), mode="2026-07-28") as client,
    ):
        for payload in valid:
            result = await client.call_tool("getStocks", {"symbols": "069500,005930"})
            assert not result.is_error
            assert result.data == payload
        for label in invalid:
            # The MCP client also checks structured responses against tools/list.
            try:
                result = await client.call_tool_mcp(
                    "getStocks", {"symbols": "069500,005930"}
                )
            except RuntimeError as error:
                assert "Invalid structured content" in str(error), (label, error)
            else:
                assert result.is_error, label


def _without(row: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: value for name, value in row.items() if name != key}
