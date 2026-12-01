"""Report allowlisted upstream HTTP diagnostics without forwarding raw errors."""

from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import quote_plus

import httpx2
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from mcp.types import CallToolRequestParams

_MAX_BODY_BYTES = 16 * 1024
_MAX_FIELD_CHARS = 256
_ERROR_FIELDS = ("code", "message", "requestId")
_OAUTH_FIELDS = ("error", "error_description")
_DIAGNOSTIC_HEADERS = (
    "Retry-After",
    "X-RateLimit-Limit",
    "X-RateLimit-Remaining",
    "X-RateLimit-Reset",
    "X-Request-Id",
    "referenceId",
    "x-amz-cf-id",
    "X-Trace-Id",
)


def _json_object(response: httpx2.Response) -> dict[str, object] | None:
    try:
        if len(response.content) > _MAX_BODY_BYTES:
            return None
        payload = response.json()
    except (ValueError, RecursionError, httpx2.ResponseNotRead):
        # Some caller-owned HTTP clients raise from a hook before reading the body.
        return None
    return payload if isinstance(payload, dict) else None


def _redactor(
    request: httpx2.Request, oauth_credentials: tuple[str, ...]
) -> re.Pattern[str] | None:
    secrets = {
        variant
        for credential in oauth_credentials
        if credential
        for variant in (credential, quote_plus(credential))
    }
    authorization = request.headers.get("Authorization", "")
    if credential := authorization.partition(" ")[2].strip():
        secrets.add(credential)
    if not secrets:
        return None

    # Short values should not erase parts of protocol words (e.g. id in invalid_client).
    patterns = [
        re.escape(value) if len(value) >= 8 else rf"(?<!\w){re.escape(value)}(?!\w)"
        for value in sorted(secrets, key=len, reverse=True)
    ]
    return re.compile("|".join(patterns))


def _append_fields(
    parts: list[str],
    fields: Mapping[str, object],
    keys: tuple[str, ...],
    redact: re.Pattern[str] | None,
) -> None:
    for key in keys:
        value = fields.get(key)
        if not isinstance(value, str):
            continue
        if redact is not None:
            value = redact.sub("[redacted]", value)
        value = value.strip()
        if not value:
            continue
        if len(value) > _MAX_FIELD_CHARS:
            value = f"{value[: _MAX_FIELD_CHARS - 1]}…"
        if not value.isprintable():
            value = "".join(c if c.isprintable() else " " for c in value)
        parts.append(f"{key}={value}")


def _http_failure_detail(
    request: httpx2.Request,
    response: httpx2.Response,
    *,
    oauth_credentials: tuple[str, ...] | None = None,
) -> str:
    status = response.status_code
    if oauth_credentials is not None:
        parts = [f"OAuth token request failed (HTTP {status})"]
    else:
        parts = [f"Rate limited by upstream API (HTTP {status}), please retry later"]

    redact = _redactor(request, oauth_credentials or ())
    if (payload := _json_object(response)) is not None:
        if isinstance(error := payload.get("error"), dict):
            _append_fields(parts, error, _ERROR_FIELDS, redact)
        elif oauth_credentials is not None:
            _append_fields(parts, payload, _OAUTH_FIELDS, redact)
    _append_fields(parts, response.headers, _DIAGNOSTIC_HEADERS, redact)
    return "; ".join(parts)


class OAuthTokenError(httpx2.HTTPStatusError):
    """An OAuth endpoint HTTP failure with safe details for direct or MCP callers."""

    def __init__(
        self, response: httpx2.Response, *, client_id: str, client_secret: str
    ) -> None:
        request = response.request
        super().__init__(
            _http_failure_detail(
                request, response, oauth_credentials=(client_id, client_secret)
            ),
            request=request,
            response=response,
        )


class UpstreamDiagnosticsMiddleware(Middleware):
    """Recover the upstream response from FastMCP's tool-error translation."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        try:
            return await call_next(context)
        except (ToolError, httpx2.HTTPStatusError) as exc:
            cause = exc.__cause__ if isinstance(exc, ToolError) else exc
            if isinstance(cause, OAuthTokenError):
                raise ToolError(str(cause)) from None
            if (
                isinstance(cause, httpx2.HTTPStatusError)
                and cause.response.status_code == 429
            ):
                detail = _http_failure_detail(cause.request, cause.response)
                raise ToolError(detail) from None
            raise
