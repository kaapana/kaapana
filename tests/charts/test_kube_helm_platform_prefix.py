"""
Every container that runs the kube-helm image gets PLATFORM_PREFIX. kube-helm's
settings require it, so a container without it fails on start: the init jobs did,
which left the platform chart uninstalled. Skipped without the helm binary.
"""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "platforms").is_dir() and (parent / "services").is_dir():
            return parent
    raise RuntimeError("repo root not found")


ROOT = _repo_root()
KUBE_HELM_CHART = ROOT / "services/kaapana-admin/kube-helm/kube-helm-chart"
LIBRARY_CHART = ROOT / "services/utils/kaapana-library-chart"
VALUES = {
    "global.registry_url": "registry.example/kaapana",
    "global.kaapana_build_version": "0.0.0",
    "global.admin_namespace": "admin",
    "global.helm_namespace": "admin",
    "global.storage_node": "storage",
    "global.platform_prefix": "kaapana",
    # Renders the optional prefetch-extensions container as well.
    "global.prefetch_extensions": "true",
}


def render(tmp_path: Path, values: dict[str, str]) -> subprocess.CompletedProcess:
    chart = tmp_path / "kube-helm-chart"
    shutil.copytree(KUBE_HELM_CHART, chart)
    shutil.copytree(LIBRARY_CHART, chart / "charts" / LIBRARY_CHART.name)
    sets = [arg for key, value in values.items() for arg in ("--set", f"{key}={value}")]
    return subprocess.run(
        ["helm", "template", "t", str(chart), *sets], capture_output=True, text=True
    )


def kube_helm_containers(manifests: str) -> list[dict]:
    containers = []
    for doc in yaml.safe_load_all(manifests):
        spec = ((doc or {}).get("spec") or {}).get("template", {}).get("spec", {})
        containers += [
            c for c in spec.get("containers", []) if "/kube-helm:" in c.get("image", "")
        ]
    return containers


@pytest.mark.skipif(shutil.which("helm") is None, reason="needs the helm binary")
def test_every_kube_helm_container_gets_the_platform_prefix(tmp_path):
    result = render(tmp_path, VALUES)
    assert result.returncode == 0, result.stderr
    containers = kube_helm_containers(result.stdout)
    # the deployment, init-collections, preinstall-extensions and prefetch-extensions
    assert len(containers) == 4, [c["name"] for c in containers]
    missing = [
        c["name"]
        for c in containers
        if {"name": "PLATFORM_PREFIX", "value": "kaapana"} not in c.get("env", [])
    ]
    assert not missing, f"containers without PLATFORM_PREFIX: {missing}"


@pytest.mark.skipif(shutil.which("helm") is None, reason="needs the helm binary")
def test_the_chart_refuses_to_render_without_a_platform_prefix(tmp_path):
    values = {
        key: value for key, value in VALUES.items() if key != "global.platform_prefix"
    }
    result = render(tmp_path, values)
    assert result.returncode != 0
    assert "global.platform_prefix is required" in result.stderr
