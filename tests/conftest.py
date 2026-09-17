"""Live API tests require both the e2e marker and an explicit --run-e2e flag."""

from __future__ import annotations

from typing import Any

import httpx
import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-e2e",
        action="store_true",
        default=False,
        help="Allow explicitly marked e2e tests to access the live API (credentials required)",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if config.getoption("--run-e2e"):
        return
    skip = pytest.mark.skip(reason="Live API tests require explicit --run-e2e")
    for item in items:
        if item.get_closest_marker("e2e") is not None:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def block_unexpected_http(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if (
        request.config.getoption("--run-e2e")
        and request.node.get_closest_marker("e2e") is not None
    ):
        return

    def blocked(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(
            "Live HTTP is disabled in offline tests; use MockTransport. "
            "Live access requires the e2e marker AND --run-e2e."
        )

    async def blocked_async(*args: Any, **kwargs: Any) -> Any:
        return blocked(*args, **kwargs)

    # Block the network transports, not Client.get/send: MockTransport and
    # in-process ASGI/MCP transports must remain available to offline tests.
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked_async)
