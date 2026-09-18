"""Live API tests require both the e2e marker and an explicit --run-e2e flag."""

from __future__ import annotations

import os
from typing import Any

import httpx2
import pytest

# Set before test modules import FastMCP: deprecated Python aliases must not hide
# an incomplete SDK v2 migration. This is test-only and does not alter wire JSON.
os.environ["FASTMCP_MCP_CAMELCASE_COMPAT"] = "false"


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

    # `_env_file=None` alone does not disable ambient environment variables.
    # Non-E2E tests must never open a user's cache or enable their trading config.
    from tossinvest_mcp.config import Settings

    for key in tuple(os.environ):
        if key.upper().startswith("TOSS_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)

    def blocked(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(
            "Live HTTP is disabled in offline tests; use MockTransport. "
            "Live access requires the e2e marker AND --run-e2e."
        )

    async def blocked_async(*args: Any, **kwargs: Any) -> Any:
        return blocked(*args, **kwargs)

    # Block the network transports, not Client.get/send: MockTransport and
    # in-process ASGI/MCP transports must remain available to offline tests.
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(
        httpx2.AsyncHTTPTransport, "handle_async_request", blocked_async
    )


@pytest.fixture
def closing() -> Any:
    """생성한 캐시/스토어를 테스트 종료 시 명시적으로 닫는다(SQLite 연결 누수 방지).

    GC 폴백에 기대지 않는다: __del__ 을 두면 실제 누수를 잡던 ResourceWarning 트립와이어가
    영구히 죽으므로, 소유자(테스트)가 명시적으로 해제한다.
    """
    created: list[Any] = []

    def track(obj: Any) -> Any:
        created.append(obj)
        return obj

    yield track
    for obj in created:
        obj.close()
