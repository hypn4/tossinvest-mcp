"""Bounded retries for buffered REST responses, including body reception.

429 is a rejected request and may be retried for every method. Ambiguous failures
(5xx or transport/body errors) are retried ONLY for GET/HEAD/OPTIONS: replaying an
order POST could duplicate a trade. This transport is not for streaming endpoints.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

import httpx

logger = logging.getLogger(__name__)
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class RetryTransport(httpx.AsyncBaseTransport):
    """Own each response until its complete body is available or the attempt fails."""

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport,
        *,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        max_backoff: float = 30.0,
    ) -> None:
        if max_retries < 0 or any(
            not math.isfinite(value) or value < 0
            for value in (backoff_base, max_backoff)
        ):
            raise ValueError(
                "Retry counts and backoff intervals must be nonnegative and finite"
            )
        self._transport = transport
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._max_backoff = max_backoff

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        is_safe = request.method in _SAFE_METHODS
        for attempt in range(self._max_retries + 1):
            response: httpx.Response | None = None
            try:
                response = await self._transport.handle_async_request(request)
                retry_status = response.status_code == 429 or (
                    response.status_code >= 500 and is_safe
                )
                if retry_status and attempt < self._max_retries:
                    wait = self._wait_for(response, attempt)
                    reason = str(response.status_code)
                    # No need to download a rejected/error body before retrying.
                    await response.aclose()
                else:
                    # HTTPX normally reads after this method returns. Buffer here so
                    # truncated bodies obey exactly the same retry safety policy.
                    await response.aread()
                    return response
            except httpx.TransportError as exc:
                if response is not None:
                    await response.aclose()
                if not is_safe or attempt >= self._max_retries:
                    raise
                wait = self._backoff(attempt)
                reason = type(exc).__name__
            except BaseException:
                if response is not None:
                    await response.aclose()
                raise
            logger.warning(
                "%s %s -> %s; retry %d/%d after %.2fs",
                request.method,
                request.url,
                reason,
                attempt + 1,
                self._max_retries,
                wait,
            )
            # Cancellation propagates; it never creates a new attempt.
            await asyncio.sleep(wait)
        raise AssertionError("Retry loop exhausted without a response or exception")

    def _wait_for(self, response: httpx.Response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after is not None:
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    date = parsedate_to_datetime(retry_after)
                    if date.tzinfo is None:
                        date = date.replace(tzinfo=timezone.utc)
                    delay = max(0.0, date.timestamp() - time.time())
                except (ValueError, TypeError, OverflowError):
                    return self._backoff(attempt)
            if math.isfinite(delay) and delay >= 0:
                # The cap limits OUR backoff, not the server's required delay.
                return delay
        return self._backoff(attempt)

    def _backoff(self, attempt: int) -> float:
        return min(self._backoff_base * (2**attempt), self._max_backoff)

    async def aclose(self) -> None:
        await self._transport.aclose()
