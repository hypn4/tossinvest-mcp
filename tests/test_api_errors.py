"""Exercise upstream error details through an in-memory MCP session."""

from __future__ import annotations

import httpx2
import pytest
from fastmcp import Client
from mcp.types import TextContent

from tossinvest_mcp.auth import ClientCredentialsAuth
from tossinvest_mcp.retry import RetryTransport
from tossinvest_mcp.server import build_server


async def _orderbook_error(http: httpx2.AsyncClient) -> str:
    async with Client(build_server(client=http)) as mcp:
        result = await mcp.call_tool_mcp("getOrderbook", {"symbol": "A005930"})
    assert result.is_error
    return "\n".join(
        block.text for block in result.content if isinstance(block, TextContent)
    )


async def test_exhausted_429_exposes_only_safe_final_response_details() -> None:
    bearer = "private-bearer-token"
    attempts = 0
    seen: list[tuple[str, int]] = []

    async def observe(response: httpx2.Response) -> None:
        seen.append((response.request.url.path, response.status_code))

    def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        if request.url.path == "/health":
            return httpx2.Response(200)
        assert request.url.path == "/api/v1/orderbook"
        attempts += 1
        if attempts <= 2:
            return httpx2.Response(
                429, headers={"Retry-After": "0", "X-Request-Id": "earlier-attempt"}
            )
        return httpx2.Response(
            429,
            headers={
                "Retry-After": "7",
                "X-RateLimit-Limit": "10",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "1",
                "X-Trace-Id": "upstream-trace",
                "Set-Cookie": "session=private-cookie",
            },
            json={
                "error": {
                    "code": "rate-limit-exceeded",
                    "message": (
                        f"요청 한도를 초과했습니다. Bearer {bearer}\x1b "
                        + "e" * 800
                        + "unbounded-message-tail"
                    ),
                    "requestId": "final-request",
                    "data": {"token": "private-error-data"},
                },
                "access_token": "private-json-token",
            },
        )

    async with httpx2.AsyncClient(
        base_url="https://api.test",
        headers={"Authorization": f"Bearer {bearer}"},
        transport=RetryTransport(httpx2.MockTransport(handle), max_retries=2),
        event_hooks={"response": [observe]},
    ) as http:
        error = await _orderbook_error(http)
        assert (await http.get("/health")).status_code == 200

    assert attempts == 3
    assert seen == [("/api/v1/orderbook", 429), ("/health", 200)]
    for part in (
        "429",
        "rate-limit-exceeded",
        "요청 한도를 초과했습니다.",
        "final-request",
        "Retry-After=7",
        "X-RateLimit-Limit=10",
        "X-RateLimit-Remaining=0",
        "X-RateLimit-Reset=1",
        "upstream-trace",
    ):
        assert part in error
    for excluded in (
        "earlier-attempt",
        bearer,
        "\x1b",
        "unbounded-message-tail",
        "private-cookie",
        "private-error-data",
        "private-json-token",
    ):
        assert excluded not in error


@pytest.mark.parametrize(
    ("body", "trace_header"),
    [
        (b"<html>untrusted-body</html>", "X-Request-Id"),
        (b'["untrusted-body"]', "referenceId"),
        (b'{"error":{"message":"untrusted-body' + b"x" * 17000 + b'"}}', "x-amz-cf-id"),
    ],
    ids=["html", "json-array", "oversized-json"],
)
async def test_429_without_safe_error_body_keeps_trace_and_retry_headers(
    body: bytes, trace_header: str
) -> None:
    def handle(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            429,
            headers={
                "Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT",
                trace_header: "edge-ref",
            },
            content=body,
        )

    async with httpx2.AsyncClient(
        base_url="https://api.test", transport=httpx2.MockTransport(handle)
    ) as http:
        error = await _orderbook_error(http)

    assert "429" in error
    assert "Retry-After=Wed, 21 Oct 2026 07:28:00 GMT" in error
    assert "edge-ref" in error
    assert "untrusted-body" not in error


async def test_429_from_caller_response_hook_uses_headers_without_reading_body() -> (
    None
):
    async def reject(response: httpx2.Response) -> None:
        response.raise_for_status()

    def handle(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            429,
            headers={"Retry-After": "3", "X-Request-Id": "unread-response"},
            stream=httpx2.ByteStream(b'{"error": {"message": "not read by HTTPX"}}'),
        )

    async with httpx2.AsyncClient(
        base_url="https://api.test",
        transport=httpx2.MockTransport(handle),
        event_hooks={"response": [reject]},
    ) as http:
        error = await _orderbook_error(http)

    assert "429" in error
    assert "Retry-After=3" in error
    assert "unread-response" in error
    assert "not read by HTTPX" not in error


@pytest.mark.parametrize("status", [403, 429])
async def test_generated_tool_exposes_oauth_failures(status: int) -> None:
    token_attempts = 0

    def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal token_attempts
        assert request.url.path == "/oauth2/token"
        token_attempts += 1
        if status == 429:
            return httpx2.Response(
                status,
                headers={"Retry-After": "0" if token_attempts == 1 else "5"},
                json={
                    "error": {
                        "code": "rate-limit-exceeded",
                        "requestId": "oauth-ref",
                    }
                },
            )
        return httpx2.Response(
            status,
            json={
                "error": "access_denied",
                "error_description": "IP address not allowed",
            },
        )

    auth = ClientCredentialsAuth(
        token_url="https://api.test/oauth2/token",
        client_id="test-id",
        client_secret="test-secret",
        transport=RetryTransport(httpx2.MockTransport(handle), max_retries=1),
    )
    async with httpx2.AsyncClient(
        base_url="https://api.test", auth=auth, transport=httpx2.MockTransport(handle)
    ) as http:
        error = await _orderbook_error(http)

    assert "OAuth" in error and str(status) in error
    if status == 429:
        assert "Retry-After=5" in error and "oauth-ref" in error
        assert "rate-limit-exceeded" in error
        assert token_attempts == 2
    else:
        assert "access_denied" in error and "IP address not allowed" in error
        assert token_attempts == 1
