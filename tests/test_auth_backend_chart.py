"""Renders auth-backend-chart with helm to check that a restart of auth-backend keeps
a ready pod serving forward auth until the new one serves the OPA bundle."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

SERVICES = Path(__file__).resolve().parents[1] / "services"
AUTH_BACKEND_CHART = SERVICES / "kaapana-admin/auth-backend/auth-backend-chart"
LIBRARY_CHART = SERVICES / "utils/kaapana-library-chart"

needs_helm = pytest.mark.skipif(shutil.which("helm") is None, reason="no helm")


def render_deployment(tmp_path, *extra_set):
    # The chart's requirements.yaml names kaapana-library-chart without a repository,
    # so helm only renders a copy that carries the library chart in charts/.
    chart = tmp_path / "auth-backend-chart"
    shutil.copytree(AUTH_BACKEND_CHART, chart)
    shutil.copytree(LIBRARY_CHART, chart / "charts" / LIBRARY_CHART.name)
    settings = ["global.helm_namespace=admin", "global.admin_namespace=admin"]
    rendered = subprocess.run(
        ["helm", "template", "auth-backend", str(chart)]
        + [arg for s in [*settings, *extra_set] for arg in ("--set", s)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    (deployment,) = [
        doc
        for doc in yaml.safe_load_all(rendered)
        if doc and doc["kind"] == "Deployment"
    ]
    assert deployment["metadata"]["name"] == "auth-backend"
    return deployment


@needs_helm
@pytest.mark.parametrize(
    "extra_set", [(), ("global.dev_files=true",)], ids=["default", "dev_files"]
)
def test_restart_keeps_the_old_pod_until_a_new_one_is_ready(tmp_path, extra_set):
    strategy = render_deployment(tmp_path, *extra_set)["spec"]["strategy"]
    assert strategy["type"] == "RollingUpdate"
    assert strategy["rollingUpdate"]["maxUnavailable"] == 0


@needs_helm
def test_pod_is_ready_once_it_serves_the_bundle_and_drains_before_stopping(tmp_path):
    pod = render_deployment(tmp_path)["spec"]["template"]["spec"]
    (auth_backend,) = [c for c in pod["containers"] if c["name"] == "auth-backend"]
    probe = auth_backend["readinessProbe"]["httpGet"]
    assert probe["path"] == "/opa-bundles/authz/endpoints.tar.gz"
    assert probe["port"] == 5000
    assert "preStop" in auth_backend.get("lifecycle", {})
