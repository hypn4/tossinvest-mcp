"""Settings -> real client/auth/retry/lifespan -> MCP -> schema-valid results.

Only the wire transport is mocked. Never replace build_client or suppress a
failed MCP result in a successful-request integration test.
"""

from __future__ import annotations

from typing import Any, Literal

import httpx2
import pytest
from fastmcp import Client

from tests.factories import settings
from tossinvest_mcp.server import build_server, load_spec


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
async def test_owned_client_auth_account_defaults_overrides_and_restart(
    monkeypatch: pytest.MonkeyPatch,
    mode: Literal["2026-07-28", "legacy"],
) -> None:
    requests: list[tuple[str, dict[str, str], dict[str, str]]] = []
    tokens: list[str] = []
    transports: list[httpx2.MockTransport] = []
    closed: list[httpx2.MockTransport] = []
    spec = load_spec()
    holding_response = spec["paths"]["/api/v1/holdings"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["examples"]["emptyHoldings"]["value"]
    price_response = spec["paths"]["/api/v1/prices"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["examples"]["krStock"]["value"]

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/oauth2/token":
            assert b"client_id=test-id" in request.content
            assert b"client_secret=test-secret" in request.content
            token = f"test-token-{len(tokens) + 1}"
            tokens.append(token)
            return httpx2.Response(
                200, json={"access_token": token, "expires_in": 3600}
            )
        requests.append(
            (request.url.path, dict(request.headers), dict(request.url.params))
        )
        assert request.headers["Authorization"] == f"Bearer {tokens[-1]}"
        return httpx2.Response(
            200,
            json=holding_response
            if request.url.path == "/api/v1/holdings"
            else price_response,
        )

    class ObservedTransport(httpx2.MockTransport):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(handle)
            transports.append(self)

        async def aclose(self) -> None:
            closed.append(self)
            await super().aclose()

    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", ObservedTransport)
    mcp = build_server(settings(default_account_seq=42))
    assert not transports  # Assembly must not allocate a network client.
    for _ in range(2):
        async with Client(mcp, mode=mode) as client:
            assert not (
                await client.call_tool("getPrices", {"symbols": "005930"})
            ).is_error
            assert not (await client.call_tool("getHoldings", {})).is_error
            assert not (
                await client.call_tool("getHoldings", {"X-Tossinvest-Account": "999"})
            ).is_error
            assert not (await client.call_tool("getHoldings", {})).is_error
        latest = requests[-4:]
        assert latest[0][0] == "/api/v1/prices"
        assert latest[0][2] == {"symbols": "005930"}
        assert [row[1]["x-tossinvest-account"] for row in latest] == [
            "42",
            "42",
            "999",
            "42",
        ]
    assert len(tokens) == 2  # Once per owned lifespan; not once per tool call.
    assert len(transports) == 4  # Separate API and OAuth transports in each lifespan.
    assert len(closed) == 4
