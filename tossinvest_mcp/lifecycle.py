"""Stable tool transport with a fresh, owned HTTP client per server lifespan.

The outer HTTPX client is only a request-building facade: it owns no network
connections. Only the active inner client owns authentication and socket pools.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx2


class LifespanTransport(httpx2.AsyncBaseTransport):
    def __init__(self, factory: Callable[[], httpx2.AsyncClient]) -> None:
        self._factory = factory
        self._client: httpx2.AsyncClient | None = None

    def open(self) -> None:
        if self._client is not None:
            raise RuntimeError("HTTP lifespan is already active")
        self._client = self._factory()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        client = self._client
        if client is None:
            raise RuntimeError("HTTP tools require an active server lifespan")
        # send() does not merge defaults onto an already-built Request. Retain
        # account/header overrides while inheriting this lifespan's client defaults.
        headers = httpx2.Headers(client.headers)
        headers.update(request.headers)
        request.headers = headers
        return await client.send(request, stream=True)

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()
