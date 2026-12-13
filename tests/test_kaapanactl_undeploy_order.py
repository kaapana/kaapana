"""kaapanactl's undeploy keeps the "New Registry" logins until all other releases are gone."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

KAAPANACTL = Path(__file__).resolve().parents[1] / "kaapanactl.sh"
FUNCTIONS = (
    "delete_deployment",
    "stop_platform_installer",
    "list_uninstalling_releases",
    "init_colors",
)
# Named unlike its chart: the undeploy must recognise a registry login by its chart.
REGISTRY = "registry-login-c3a1"

# A release is a file $STATE/<namespace>/<name> holding "<chart> <status>". The delete hook of
# every release but the registry login pulls its image with that login; the hook fails if the
# login is gone or the release is $BROKEN, and helm then leaves the release 'uninstalling'.
HELM = r"""#!/bin/bash
ns="" cmd="" name="" json=false short=false all=false
while [ $# -gt 0 ]; do
  case "$1" in
    -n) ns="$2"; shift ;;
    -o) [ "$2" = json ] && json=true; shift ;;
    --timeout) shift ;;
    --short) short=true ;;
    --deployed) all=true ;;
    --help) echo "--ignore-not-found"; exit 0 ;;
    ls|uninstall) cmd="$1" ;;
    -*) ;;
    *) name="$1" ;;
  esac
  shift
done
if [ "$cmd" = ls ]; then
  items=()
  $json || $short || echo "NAME NAMESPACE REVISION UPDATED STATUS CHART"
  for release in "$STATE/$ns"/*; do
    [ -f "$release" ] || continue
    read -r chart status < "$release"
    $all || [ "$status" = uninstalling ] || continue
    r=${release##*/}
    if $json; then
      item="{\"name\":\"$r\",\"namespace\":\"$ns\","
      items+=("$item\"chart\":\"$chart\",\"status\":\"$status\"}")
    elif $short; then echo "$r"
    else echo "$r $ns 1 2026-12-13 10:00:00 +0000 UTC $status $chart"; fi
  done
  if $json; then (IFS=,; echo "[${items[*]}]"); fi
  exit 0
fi
release="$STATE/$ns/$name"
[ -f "$release" ] || exit 0
read -r chart status < "$release"
echo "begin $ns/$name" >> "$LOG"
if [[ $chart != custom-registry-chart-* ]]; then
  command -p sleep 0.5
  if [ ! -f "$STATE/admin/$REGISTRY" ] || [ "$name" = "$BROKEN" ]; then
    echo "$chart uninstalling" > "$release"
    echo "end $ns/$name failed" >> "$LOG"
    echo "Error: pre-delete hook failed" >&2
    exit 1
  fi
fi
rm "$release"
echo "end $ns/$name" >> "$LOG"
"""


def undeploy(tmp_path, broken=""):
    # kaapanactl.sh runs main on load, so only the functions under test are sourced.
    functions = re.findall(
        rf"^function (?:{'|'.join(FUNCTIONS)}) \{{.*?^\}}",
        KAAPANACTL.read_text(),
        re.S | re.M,
    )
    assert len(functions) == len(FUNCTIONS), "a function under test is missing"
    for name, body in {
        "helm": HELM,
        "microk8s.kubectl": "#!/bin/bash\n",
        "kubectl": "#!/bin/bash\n",
        "sleep": "#!/bin/bash\n",
    }.items():
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)
    releases = {
        "admin/dag-example": "dag-example-0.1.0",
        f"admin/{REGISTRY}": "custom-registry-chart-0.7.1",
        "default/kaapana-platform-chart": "kaapana-platform-chart-0.7.1",
    }
    for release, chart in releases.items():
        (tmp_path / "state" / release).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "state" / release).write_text(f"{chart} deployed\n")
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "STATE": str(tmp_path / "state"),
        "LOG": str(tmp_path / "uninstall.log"),
        "REGISTRY": REGISTRY,
        "BROKEN": broken,
        "HELM_EXECUTABLE": str(tmp_path / "helm"),
        "KUBECTL_EXECUTABLE": str(tmp_path / "microk8s.kubectl"),
        "ADMIN_NAMESPACE": "admin",
        "HELM_NAMESPACE": "default",
        "SERVICES_NAMESPACE": "services",
        "PLATFORM_PREFIX": "kaapana",
        "NO_HOOKS": "",
        "AUTO_NO_HOOKS": "false",
    }
    script = "\n".join(
        [
            "set -euf -o pipefail",
            *functions,
            "function require_microk8s_kubeconfig { :; }",
            "init_colors",
            "delete_deployment",
        ]
    )
    result = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True
    )
    return result, (tmp_path / "uninstall.log").read_text().splitlines()


@pytest.mark.skipif(shutil.which("jq") is None, reason="kaapanactl's undeploy needs jq")
def test_registry_logins_are_uninstalled_after_all_other_releases(tmp_path):
    result, log = undeploy(tmp_path)
    assert log == [
        "begin admin/dag-example",
        "end admin/dag-example",
        "begin default/kaapana-platform-chart",
        "end default/kaapana-platform-chart",
        f"begin admin/{REGISTRY}",
        f"end admin/{REGISTRY}",
    ], result.stdout + result.stderr
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("jq") is None, reason="kaapanactl's undeploy needs jq")
def test_a_failed_uninstall_keeps_the_registry_logins_for_the_rerun(tmp_path):
    result, log = undeploy(tmp_path, broken="dag-example")
    assert f"begin admin/{REGISTRY}" not in log, result.stdout + result.stderr
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"admin/{REGISTRY} (deployed)" in result.stdout
