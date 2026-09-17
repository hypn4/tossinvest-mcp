"""Verify pytest's opt-in boundary in disposable subprocess test suites, never live APIs."""

from pathlib import Path

import pytest

pytest_plugins = ["pytester"]


@pytest.fixture
def isolated_suite(pytester: pytest.Pytester) -> pytest.Pytester:
    source = Path(__file__).with_name("conftest.py")
    if source.exists():
        pytester.makeconftest(source.read_text(encoding="utf-8"))
    pytester.makeini("[pytest]\nmarkers =\n    e2e: explicit live API opt-in\n")
    return pytester


@pytest.mark.parametrize(
    ("arguments", "passed", "skipped", "deselected"),
    [([], 1, 1, 0), (["-m", "e2e"], 0, 1, 1), (["--run-e2e", "-m", "e2e"], 1, 0, 1)],
)
def test_e2e_requires_explicit_flag_even_when_selected_by_marker(
    isolated_suite: pytest.Pytester,
    arguments: list[str],
    passed: int,
    skipped: int,
    deselected: int,
) -> None:
    isolated_suite.makepyfile("""
import pytest

def test_unit():
    assert True

@pytest.mark.e2e
def test_live_placeholder(request):
    # No credentials or HTTP: this represents entry into a live test body.
    assert request.config.getoption("--run-e2e", default=False)
""")
    result = isolated_suite.runpytest_subprocess("-q", *arguments, timeout=30)
    result.assert_outcomes(passed=passed, skipped=skipped, deselected=deselected)


@pytest.mark.parametrize("arguments", [[], ["--run-e2e"]])
def test_unmarked_tests_never_reach_real_http_transports(
    isolated_suite: pytest.Pytester,
    arguments: list[str],
) -> None:
    isolated_suite.makepyfile("""
import asyncio
import httpx
import pytest

def test_sync_guard(monkeypatch):
    # The pool sentinel ensures even the pre-fix/red run cannot touch the network.
    def backend(*args, **kwargs):
        raise AssertionError("Network backend was reached")
    with httpx.Client(trust_env=False) as client:
        monkeypatch.setattr(client._transport._pool, "handle_request", backend)
        with pytest.raises(RuntimeError, match="Live HTTP is disabled"):
            client.get("https://api.test/prices")

def test_async_guard(monkeypatch):
    async def backend(*args, **kwargs):
        raise AssertionError("Network backend was reached")
    async def run():
        async with httpx.AsyncClient(trust_env=False) as client:
            monkeypatch.setattr(client._transport._pool, "handle_async_request", backend)
            with pytest.raises(RuntimeError, match="Live HTTP is disabled"):
                await client.get("https://api.test/prices")
    asyncio.run(run())

def test_mock_still_works():
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200))) as client:
        assert client.get("https://api.test/prices").status_code == 200

@pytest.mark.e2e
def test_marked_http_is_enabled_only_after_opt_in(monkeypatch):
    # Even the opt-in path uses a sentinel, not an actual socket or credential.
    def backend(*args, **kwargs):
        raise RuntimeError("opt-in sentinel reached")
    with httpx.Client(trust_env=False) as client:
        monkeypatch.setattr(client._transport._pool, "handle_request", backend)
        with pytest.raises(RuntimeError, match="opt-in sentinel reached"):
            client.get("https://api.test/prices")
""")
    result = isolated_suite.runpytest_subprocess("-q", *arguments, timeout=30)
    result.assert_outcomes(passed=4 if arguments else 3, skipped=0 if arguments else 1)
