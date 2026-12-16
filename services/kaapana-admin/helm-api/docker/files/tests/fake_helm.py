#!/usr/bin/env python3
"""This script stands in for `helm` in the tests, which have no cluster.

It refuses `--set`, so a test fails if values do not go in as a file. It refuses a call without `--` before the
release. It also refuses install, upgrade and status without `--output json`, because helm would print text there.
Its error texts are shorter than those of helm 4. They keep the words that the tests check for.

FAKE_HELM_HANGS names a file. The script writes its process id there and then does not finish.
FAKE_HELM_SIGNAL makes the script end itself with a signal, as if the system had killed it.
"""

import json
import os
import signal
import sys
import time
from pathlib import Path

STATE = Path(os.environ["FAKE_HELM_STATE"])


def fail(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def main() -> None:
    command, *arguments = sys.argv[1:]
    if "--" not in arguments:
        fail("the fake helm expects -- before the release and the chart")
    rest, positional = arguments[: arguments.index("--")], arguments[arguments.index("--") + 1 :]
    if any(argument.startswith("--set") for argument in rest):
        fail("the fake helm accepts values only as a file")
    if command in ("install", "upgrade", "status") and "--output json" not in " ".join(rest):
        fail("the fake helm prints only JSON")
    release = positional[0]
    if os.environ.get("FAKE_HELM_UNREACHABLE"):
        fail("kubernetes cluster unreachable")
    if os.environ.get("FAKE_HELM_SIGNAL"):
        os.kill(os.getpid(), signal.SIGKILL)
    if "FAKE_HELM_HANGS" in os.environ:
        pid_file = Path(os.environ["FAKE_HELM_HANGS"])
        # Rename the finished file into place, so that a test never reads a half-written process id.
        pid_file.with_suffix(".tmp").write_text(str(os.getpid()))
        pid_file.with_suffix(".tmp").replace(pid_file)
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
        dry_run = "--dry-run=server" in rest
        # Helm accepts a dry run of a release name that is in use. Only the install itself refuses it.
        if command == "install" and existing and not dry_run:
            fail("INSTALLATION FAILED: cannot reuse a name that is still in use")
        if command == "upgrade" and "--reset-values" not in rest and "--values" not in rest:
            message = existing["message"] if existing else message
        if command == "upgrade" and not existing:
            fail(f'UPGRADE FAILED: "{release}" has no deployed releases')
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
        if key not in releases:
            fail(f"uninstall: Release not loaded: {release}: release: not found")
        releases.pop(key, None)
    elif command == "status":
        if key not in releases:
            fail("release: not found")
        print(json.dumps(releases[key]))
    else:
        fail(f"the fake helm does not know the command {command}")
    STATE.write_text(json.dumps(releases))


if __name__ == "__main__":
    main()
