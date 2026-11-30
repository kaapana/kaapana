"""What the data-api suite runs, by environment.

- No variable set: the unit tests.
- ``DATA_API_TEST_DATABASE_URL``, a migrated Postgres whose role may create databases: the database tests.
- ``DATA_API_LIVE_URL``, a running API ending in ``/v1``: the tests in files named ``*_live.py``. A test that
  needs the running API must live in such a file: CI runs them in a second pass, against a server it starts on
  the ``DATA_API_TEST_DATABASE_URL`` database after the first pass, and collects no other file there. That
  server trusts the provider ``tests/tokens.py`` serves, whose key ``DATA_API_LIVE_SIGNING_KEY`` names.
- ``CI`` set: a skipped test fails the run.
"""

import os
import sys
from pathlib import Path

import pytest

# Make `app` importable whatever directory pytest is invoked from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tokens  # noqa: E402
from app.auth import get_token_verifier  # noqa: E402
from app.config import get_settings  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def openid_provider() -> str:
    """The discovery URL the in-process app, and every server a test starts, verifies tokens against."""
    with tokens.serve() as url:
        get_settings().OPENID_CONFIG_URL = url
        get_token_verifier.cache_clear()
        yield url


def _skips(config: pytest.Config) -> list:
    return config.pluginmanager.get_plugin("terminalreporter").stats.get("skipped", [])


def pytest_sessionfinish(session: pytest.Session) -> None:
    # CI installs every requirement and sets every variable, so a skip there means one went missing.
    if os.environ.get("CI") and session.exitstatus == pytest.ExitCode.OK and _skips(session.config):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.hookimpl(trylast=True)
def pytest_terminal_summary(terminalreporter, config: pytest.Config) -> None:
    if os.environ.get("CI") and (skips := _skips(config)):
        reasons = "; ".join(sorted({report.longrepr[-1].removeprefix("Skipped: ") for report in skips}))
        terminalreporter.write_line(f"CI fails on skips: {len(skips)} skipped ({reasons})", red=True)
