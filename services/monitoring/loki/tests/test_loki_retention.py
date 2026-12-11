"""
Guards the Loki log retention (kaapana#2531): login and access logs of Keycloak and
oauth2-proxy are kept 90 days, every other log 7 days, both periods are chart values.

Renders the Loki chart with `helm template` (skipped when helm is not on PATH) and
reads the Loki config from it. No cluster required.

Run from anywhere:
    pytest services/monitoring/loki/tests/test_loki_retention.py
"""

import re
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
LOKI_CHART = ROOT / "services/monitoring/loki/loki-chart"
LIBRARY_CHART = ROOT / "services/utils/kaapana-library-chart"
ADMIN_CHARTS = ROOT / "services/kaapana-admin"

BASE_VALUES = [
    "global.registry_url=r",
    "global.kaapana_build_version=0",
    "global.services_namespace=services",
    "global.admin_namespace=admin",
]


def _helm_template(tmp_path: Path, *extra: str, base=BASE_VALUES):
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("helm not on PATH")
    # The build adds the library chart; a copy keeps the source tree free of charts/.
    chart = tmp_path / "loki-chart"
    shutil.copytree(LOKI_CHART, chart)
    shutil.copytree(LIBRARY_CHART, chart / "charts" / LIBRARY_CHART.name)
    cmd = [helm, "template", "t", str(chart)]
    for value in base:
        cmd += ["--set", value]
    cmd += extra
    return subprocess.run(cmd, capture_output=True, text=True)


def _render_limits(tmp_path: Path, *extra: str) -> dict:
    result = _helm_template(tmp_path, *extra)
    assert result.returncode == 0, result.stderr
    for doc in yaml.safe_load_all(result.stdout):
        if doc and doc["kind"] == "ConfigMap":
            if doc["metadata"]["name"] == "loki-config":
                config = yaml.safe_load(doc["data"]["local-config.yaml"])
                return config["limits_config"]
    raise AssertionError("loki-config ConfigMap not rendered")


def test_defaults_keep_auth_logs_90_days_and_all_else_7(tmp_path):
    limits = _render_limits(tmp_path)
    assert limits["retention_period"] == "7d"
    assert limits["retention_stream"] == [
        {
            "selector": '{namespace=~"admin", app=~"keycloak|oauth2-proxy"}',
            "priority": 1,
            "period": "90d",
        }
    ]


def test_search_may_span_the_whole_retention(tmp_path):
    # Loki's default max_query_length (30d1h) refuses a 90-day search.
    assert _render_limits(tmp_path)["max_query_length"] == 0


def test_platform_reverse_proxy_namespace_is_selected(tmp_path):
    limits = _render_limits(
        tmp_path,
        "--set",
        "global.include_reverse_proxy=true,global.helm_namespace=uid-services",
    )
    selector = limits["retention_stream"][0]["selector"]
    assert selector.startswith('{namespace=~"admin|uid-services",')


def test_missing_admin_namespace_fails_the_render(tmp_path):
    # An empty namespace would match no stream and silently keep 7 days.
    base = [v for v in BASE_VALUES if not v.startswith("global.admin_namespace=")]
    result = _helm_template(tmp_path, base=base)
    assert result.returncode != 0
    assert "global.admin_namespace is required" in result.stderr


def test_periods_are_chart_values(tmp_path):
    limits = _render_limits(
        tmp_path,
        "--set",
        "loki.retention_period=14d,loki.auth_log_retention.period=180d",
    )
    assert limits["retention_period"] == "14d"
    assert [rule["period"] for rule in limits["retention_stream"]] == ["180d"]


def test_no_apps_means_no_stream_rule(tmp_path):
    limits = _render_limits(tmp_path, "--set-json", "loki.auth_log_retention.apps=[]")
    assert "retention_stream" not in limits


def test_selected_apps_exist_as_pod_labels():
    # Promtail's "app" label comes from the pod label app.kubernetes.io/name; a renamed
    # label would silently drop the app's logs back to the default period.
    values = yaml.safe_load((LOKI_CHART / "values.yaml").read_text(encoding="utf-8"))
    labels = set()
    for template in ADMIN_CHARTS.glob("**/templates/*.yaml"):
        text = template.read_text(encoding="utf-8")
        labels.update(re.findall(r"app\.kubernetes\.io/name:\s*\"?([\w.-]+)", text))
    for app in values["loki"]["auth_log_retention"]["apps"]:
        assert app in labels, f"no pod in services/kaapana-admin is labelled {app}"
