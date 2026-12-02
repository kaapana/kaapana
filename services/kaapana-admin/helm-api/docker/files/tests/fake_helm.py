#!/usr/bin/env python3
"""This script stands in for `helm` in the tests, which have no cluster.

It refuses `--set`, so a test fails if values do not go in as a file. Its output and error texts are those of helm 4.
"""

import json
import os
import re
import sys
import time
from pathlib import Path

STATE = Path(os.environ["FAKE_HELM_STATE"])


def fail(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def lint(chart: Path) -> None:
    if re.search(r"^version:\s*\S", (chart / "Chart.yaml").read_text(), re.MULTILINE):
        return
    print(
        f"==> Linting {chart}\n"
        "[ERROR] Chart.yaml: version is required\n"
        "[WARNING] Chart.yaml: version '' is not a valid SemVerV2\n"
        "[ERROR] templates/: validation: chart.metadata.version is required\n"
        "[ERROR] : unable to load chart\n"
        "\tvalidation: chart.metadata.version is required\n"
    )
    fail("1 chart(s) linted, 1 chart(s) failed")


def main() -> None:
    if sys.argv[1] == "lint":
        lint(Path(next(argument for argument in sys.argv[2:] if not argument.startswith("--"))))
        return
    command, release, *rest = sys.argv[1:]
    if any(argument.startswith("--set") for argument in rest):
        fail("the fake helm accepts values only as a file")
    if os.environ.get("FAKE_HELM_UNREACHABLE"):
        fail("Kubernetes cluster unreachable")
    if os.environ.get("FAKE_HELM_HANGS"):
        time.sleep(600)
    if "FAKE_HELM_OUTPUT" in os.environ:
        print(os.environ["FAKE_HELM_OUTPUT"])
        return
    releases = json.loads(STATE.read_text()) if STATE.exists() else {}
    key = f"{rest[rest.index('--namespace') + 1]}/{release}"

    if command in ("install", "upgrade"):
        message = "default"
        if "--values" in rest:
            values = Path(rest[rest.index("--values") + 1]).read_text()
            message = values.removeprefix("message: ").strip()
        existing = releases.get(key)
        if command == "install" and existing:
            fail("INSTALLATION FAILED: cannot reuse a name that is still in use")
        if command == "upgrade" and "--reset-values" not in rest and "--values" not in rest:
            message = existing["message"] if existing else message
        if command == "upgrade" and not existing:
            fail(f'UPGRADE FAILED: "{release}" has no deployed releases')
        dry_run = "--dry-run=server" in rest
        result = {
            "info": {"status": "pending-install" if dry_run else "deployed"},
            "version": existing["version"] + 1 if existing else 1,
            "message": message,
            "manifest": f"kind: ConfigMap\nmetadata:\n  name: {release}\ndata:\n  message: {message}\n",
        }
        if not dry_run:
            releases[key] = result
        print(json.dumps(result))
    elif command == "uninstall":
        if key not in releases and "--ignore-not-found" not in rest:
            fail(f"uninstall: Release not loaded: {release}: release: not found")
        releases.pop(key, None)
    elif command == "status":
        if key not in releases:
            fail("release: not found")
        print(json.dumps(releases[key]))
    STATE.write_text(json.dumps(releases))


if __name__ == "__main__":
    main()
