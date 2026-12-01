"""Verify pytest's opt-in boundary in disposable subprocess test suites, never live APIs."""

from pathlib import Path

import pytest

pytest_plugins = ["pytester"]


@pytest.fixture
def isolated_suite(pytester: pytest.Pytester) -> pytest.Pytester:
    source = Path(__file__).with_name("conftest.py")
    if source.exists():
        pytester.makeconftest(source.read_text(encoding="utf-8"))
    pytester.makeini(
        "[pytest]\nasyncio_default_fixture_loop_scope = function\n"
        "markers =\n    e2e: explicit live API opt-in\n"
    )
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
import httpx2
import pytest

def test_sync_guard(monkeypatch):
    # The pool sentinel ensures even the pre-fix/red run cannot touch the network.
    def backend(*args, **kwargs):
        raise AssertionError("Network backend was reached")
    with httpx2.Client(trust_env=False) as client:
        monkeypatch.setattr(client._transport._pool, "handle_request", backend)
        with pytest.raises(RuntimeError, match="Live HTTP is disabled"):
            client.get("https://api.test/prices")

def test_async_guard(monkeypatch):
    async def backend(*args, **kwargs):
        raise AssertionError("Network backend was reached")
    async def run():
        async with httpx2.AsyncClient(trust_env=False) as client:
            monkeypatch.setattr(client._transport._pool, "handle_async_request", backend)
            with pytest.raises(RuntimeError, match="Live HTTP is disabled"):
                await client.get("https://api.test/prices")
    asyncio.run(run())

def test_mock_still_works():
    with httpx2.Client(transport=httpx2.MockTransport(lambda request: httpx2.Response(200))) as client:
        assert client.get("https://api.test/prices").status_code == 200

@pytest.mark.e2e
def test_marked_http_is_enabled_only_after_opt_in(monkeypatch):
    # Even the opt-in path uses a sentinel, not an actual socket or credential.
    def backend(*args, **kwargs):
        raise RuntimeError("opt-in sentinel reached")
    with httpx2.Client(trust_env=False) as client:
        monkeypatch.setattr(client._transport._pool, "handle_request", backend)
        with pytest.raises(RuntimeError, match="opt-in sentinel reached"):
            client.get("https://api.test/prices")
""")
    result = isolated_suite.runpytest_subprocess("-q", *arguments, timeout=30)
    result.assert_outcomes(passed=4 if arguments else 3, skipped=0 if arguments else 1)


def test_offline_settings_ignore_ambient_environment_and_dotenv(
    isolated_suite: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = isolated_suite.path / "ambient-cache.db"
    monkeypatch.setenv("TOSS_CACHE_DB_PATH", str(sentinel))
    monkeypatch.setenv("TOSS_ENABLE_TRADING", "true")
    monkeypatch.setenv(
        "TOSS_TOKEN_CACHE_PATH", str(isolated_suite.path / "ambient-token.db")
    )
    (isolated_suite.path / ".env").write_text("TOSS_DEFAULT_ACCOUNT_SEQ=999\n")
    isolated_suite.makepyfile("""
from tossinvest_mcp.config import Settings

def test_isolated():
    settings = Settings(client_id='fake', client_secret='fake')
    assert settings.cache_db_path is None
    assert settings.token_cache_path is None
    assert settings.enable_trading is False
    assert settings.default_account_seq is None
""")
    result = isolated_suite.runpytest_subprocess("-q", timeout=30)
    result.assert_outcomes(passed=1)
    assert not sentinel.exists()


def test_opted_in_e2e_retains_explicit_environment(
    isolated_suite: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TOSS_DEFAULT_ACCOUNT_SEQ", "123")
    isolated_suite.makepyfile("""
import pytest
from tossinvest_mcp.config import Settings

@pytest.mark.e2e
def test_settings_only():
    assert Settings(_env_file=None, client_id='fake', client_secret='fake').default_account_seq == 123
""")
    result = isolated_suite.runpytest_subprocess(
        "-q", "--run-e2e", "-m", "e2e", timeout=30
    )
    result.assert_outcomes(passed=1)
