"""Operation-specific corrections to FastMCP's generated tool schemas."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastmcp.tools import Tool
    from fastmcp.utilities.openapi import HTTPRoute


def adapt_tool_schema(route: HTTPRoute, tool: Tool) -> None:
    """Correct the generated contracts without changing the vendored OpenAPI."""
    if route.operation_id == "createOrder":
        body = tool.parameters["properties"]["body"]
        # FastMCP converts the upstream oneOf to anyOf; keep its generated branches.
        if "anyOf" in body:
            body["oneOf"] = body.pop("anyOf")
        # oneOf alone permits both keys if a value only matches one branch.
        # The operation also requires exactly one sizing key to be present.
        body["not"] = {"required": ["quantity", "orderAmount"]}
    elif route.operation_id == "getStocks" and tool.output_schema is not None:
        # With output validation disabled FastMCP omits these definitions.
        stock = tool.output_schema.get("$defs", {}).get("StockInfo")
        if stock is not None and "englishName" in stock["required"]:
            stock["required"].remove("englishName")
            # The official ETF example omits englishName, but if present its
            # existing string constraint still applies. Other rows require it.
            stock.setdefault("allOf", []).append(
                {
                    "if": {"properties": {"securityType": {"const": "ETF"}}},
                    "else": {"required": ["englishName"]},
                }
            )
