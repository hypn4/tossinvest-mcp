"""Pinned REST contract regressions; all HTTP requests use MockTransport."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal

import httpx2
import pytest
from fastmcp import Client
from jsonschema import Draft202012Validator
from pydantic import SecretStr

from tossinvest_mcp.config import Settings
from tossinvest_mcp.server import _packaged_spec_path, build_server, load_spec

BASE = "https://openapi.tossinvest.com"
NULLABLE_MODELS = (
    "ConditionalOrderCreateRequest",
    "ConditionalOrderModifyRequest",
    "ConditionalOrderDetailResponse",
)


@pytest.mark.parametrize("model", NULLABLE_MODELS)
def test_nullable_second_keeps_nonnull_validation_and_required_first(
    model: str,
) -> None:
    spec = load_spec()

    def validator(field: str) -> Draft202012Validator:
        return Draft202012Validator(
            {
                "$ref": f"#/components/schemas/{model}/properties/{field}",
                "components": spec["components"],
            }
        )

    second = validator("second")
    assert second.is_valid(None)
    valid = (
        {"type": "STOP", "status": "WATCHING"}
        if model == "ConditionalOrderDetailResponse"
        else {"orderSide": "BUY", "triggerPrice": "100"}
    )
    assert second.is_valid(valid)
    for invalid in (False, 1, "null", [], {}, {**valid, next(iter(valid)): "INVALID"}):
        assert not second.is_valid(invalid), (model, invalid)
    assert not validator("first").is_valid(None)


def test_nullable_loading_changes_only_declared_fields_and_never_vendor_bytes() -> None:
    path = _packaged_spec_path()
    before = path.read_bytes()
    original = json.loads(before)
    loaded = load_spec()
    expected = deepcopy(original)
    account = expected["components"]["parameters"]["AccountSeq"]
    account["required"] = False
    account["schema"] = {"type": "string", "pattern": r"^\d+$"}
    for model in NULLABLE_MODELS:
        field = expected["components"]["schemas"][model]["properties"]["second"]
        description = field.pop("description")
        assert field.pop("nullable") is True
        expected["components"]["schemas"][model]["properties"]["second"] = {
            "description": description,
            "anyOf": [field, {"type": "null"}],
        }
    assert loaded == expected
    loaded["components"]["schemas"].clear()
    assert load_spec() == expected
    assert path.read_bytes() == before


def test_nullable_normalization_ignores_example_data_and_is_idempotent(
    tmp_path: Path,
) -> None:
    example = {"nullable": True, "type": "object"}
    sample = {
        "openapi": "3.1.0",
        "components": {
            "schemas": {
                "Wrapper": {
                    "type": "object",
                    "example": example,
                    "default": example,
                    "properties": {
                        "nullable": {"type": "boolean"},
                        "example": {"type": "string", "nullable": True, "minLength": 2},
                        "rows": {
                            "type": "array",
                            "items": {
                                "allOf": [
                                    {
                                        "type": "string",
                                        "enum": ["ok"],
                                    }
                                ],
                                "nullable": True,
                            },
                        },
                        "native": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                        "strict": {"type": "string", "nullable": False},
                    },
                }
            }
        },
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(sample), encoding="utf-8")
    loaded = load_spec(path)
    model = loaded["components"]["schemas"]["Wrapper"]
    assert model["example"] == model["default"] == example
    assert model["properties"]["nullable"] == {"type": "boolean"}
    assert (
        model["properties"]["native"]
        == sample["components"]["schemas"]["Wrapper"]["properties"]["native"]
    )
    validate = Draft202012Validator(model)
    assert validate.is_valid({"nullable": True, "example": None, "rows": [None, "ok"]})
    assert not validate.is_valid({"example": "x"})
    assert not validate.is_valid({"rows": ["wrong"]})
    assert not validate.is_valid({"strict": None})
    path.write_text(json.dumps(loaded), encoding="utf-8")
    assert load_spec(path) == loaded


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
async def test_mcp_conditional_list_and_detail_preserve_null_and_validate_objects(
    mode: Literal["2026-07-28", "legacy"],
) -> None:
    # Synthetic orders only; the transport refuses every non-GET request.
    detail: dict[str, Any] = {
        "conditionalOrderId": "test-only-id",
        "type": "SINGLE",
        "status": "COMPLETED",
        "symbol": "005930",
        "market": "KR",
        "quantity": "1",
        "orderType": "LIMIT",
        "first": {"type": "STOP", "status": "WATCHING"},
        "second": None,
        "createdAt": "2026-09-16T09:00:00+09:00",
    }
    captured: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.url.path in (
            "/api/v1/conditional-orders",
            "/api/v1/conditional-orders/test-only-id",
        )
        captured.append(request)
        payload = (
            {"conditionalOrders": [detail], "hasNext": False, "nextCursor": None}
            if request.url.path.endswith("conditional-orders")
            else detail
        )
        return httpx2.Response(200, json={"result": payload})

    async with (
        httpx2.AsyncClient(
            base_url=BASE, transport=httpx2.MockTransport(handler)
        ) as http,
        Client(build_server(client=http), mode=mode) as client,
    ):
        calls = (
            (
                "getConditionalOrders",
                {"status": "CLOSED", "X-Tossinvest-Account": "1"},
            ),
            (
                "getConditionalOrder",
                {"conditionalOrderId": "test-only-id", "X-Tossinvest-Account": "1"},
            ),
        )
        for kind, second in (
            ("SINGLE", None),
            ("OCO", detail["first"]),
            ("OTO", detail["first"]),
        ):
            detail.update(type=kind, second=second)
            for name, args in calls:
                result = await client.call_tool(name, args)
                actual = result.data["result"]
                if name == "getConditionalOrders":
                    actual = actual["conditionalOrders"][0]
                assert actual == detail
        for invalid in ({}, "not-an-object"):
            detail["second"] = invalid
            for name, args in calls:
                # SDK v2 validates structured content before interpreting
                # is_error; raise_on_error=False does not bypass validation.
                with pytest.raises(RuntimeError, match="Invalid structured content"):
                    await client.call_tool(name, args, raise_on_error=False)
        detail["second"] = None
        detail["first"] = None
        with pytest.raises(RuntimeError, match="Invalid structured content"):
            await client.call_tool(*calls[1], raise_on_error=False)
        del detail["first"]
        with pytest.raises(RuntimeError, match="Invalid structured content"):
            await client.call_tool(*calls[1], raise_on_error=False)
    assert len(captured) == 12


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
    captured: list[httpx2.Request] = []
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

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json=payload)

    async with (
        httpx2.AsyncClient(
            base_url=BASE, transport=httpx2.MockTransport(handler)
        ) as http,
        Client(build_server(client=http)) as client,
    ):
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
    captured: list[httpx2.Request] = []
    # Exercise every official example, including intraday nulls and empty pages.
    payloads = [example["value"] for example in examples.values()]
    responses = iter(payloads)

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json=next(responses))

    async with (
        httpx2.AsyncClient(
            base_url=BASE, transport=httpx2.MockTransport(handler)
        ) as http,
        Client(build_server(client=http)) as client,
    ):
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

    def no_network(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(
            f"Schema inspection must not send requests: {request.method}"
        )

    async with httpx2.AsyncClient(
        base_url=BASE, transport=httpx2.MockTransport(no_network)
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
