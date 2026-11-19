import os
import sys
from pathlib import Path

import pytest

# Make `app` importable whatever directory pytest is invoked from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _skips(config: pytest.Config) -> list:
    return config.pluginmanager.get_plugin("terminalreporter").stats.get("skipped", [])


def pytest_sessionfinish(session: pytest.Session) -> None:
    # CI installs every requirement, so a skip there (the suite importorskips) means one went missing.
    if os.environ.get("CI") and session.exitstatus == pytest.ExitCode.OK and _skips(session.config):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.hookimpl(trylast=True)
def pytest_terminal_summary(terminalreporter, config: pytest.Config) -> None:
    if os.environ.get("CI") and (skips := _skips(config)):
        reasons = "; ".join(sorted({report.longrepr[-1].removeprefix("Skipped: ") for report in skips}))
        terminalreporter.write_line(f"CI fails on skips: {len(skips)} skipped ({reasons})", red=True)
