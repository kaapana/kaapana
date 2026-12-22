"""These tests run the real helm binary. They need no cluster."""

import base64
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from app.helm import Helm, HelmError
from app.helm_values import write_values_file

from tests.helpers import CHART

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(shutil.which("helm") is None, reason="The helm binary is not installed."),
]


@pytest.fixture
def chart(tmp_path):
    return shutil.copytree(CHART, tmp_path / "chart")


@pytest.fixture
def values_file(tmp_path):
    path = tmp_path / "values.yaml"
    path.write_text("data:\n  projectFolder: /data\n")
    return path


@pytest.fixture
def no_cluster(monkeypatch, tmp_path):
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("")
    monkeypatch.setenv("KUBECONFIG", str(kubeconfig))
    monkeypatch.setenv("HELM_KUBEAPISERVER", "https://127.0.0.1:1")


async def test_lint_passes_the_test_chart(chart):
    result = await Helm().lint(chart)

    assert result.ok
    assert result.message == ""


async def test_lint_does_not_read_a_chart_path_that_starts_with_a_dash_as_a_flag():
    result = await Helm().lint(Path("--help"))

    assert not result.ok
    assert "stat --help/Chart.yaml" in result.message


async def test_lint_reads_the_values_file(chart, tmp_path):
    template = chart / "templates/configmap.yaml"
    template.write_text(template.read_text() + "  host: {{ .Values.server.host | quote }}\n")
    values_file = tmp_path / "values.yaml"
    values_file.write_text("server:\n  host: example.org\n")

    assert not (await Helm().lint(chart)).ok
    assert (await Helm().lint(chart, values_file=values_file)).ok


async def test_lint_reports_a_broken_template_with_its_file(chart):
    (chart / "templates/broken.yaml").write_text("data:\n  broken: {{ .Values.data.projectFolder\n")

    result = await Helm().lint(chart)

    assert not result.ok
    assert "templates/broken.yaml" in result.message
    assert "unclosed action" in result.message
    assert "==> Linting" not in result.message
    assert "[INFO]" not in result.message


async def test_lint_fails_for_a_missing_dependency(chart):
    with (chart / "Chart.yaml").open("a") as chart_file:
        chart_file.write("dependencies:\n  - name: redis\n    version: 1.0.0\n    repository: https://example.org\n")

    result = await Helm().lint(chart)

    assert not result.ok
    assert "missing these dependencies: redis" in result.message


async def test_a_lint_that_takes_too_long_is_stopped(chart):
    template = chart / "templates/configmap.yaml"
    loops = "{{ range until 10000 }}{{ range until 10000 }}{{ range until 10000 }}x{{ end }}{{ end }}{{ end }}"
    template.write_text(template.read_text() + f"  slow: {loops}\n")

    with pytest.raises(HelmError, match="did not finish"):
        await Helm().lint(chart, timeout_s=2)


# Helm checks its flags before it contacts the cluster. A call that reaches the cluster therefore proves that
# helm accepts all flags of the call.
@pytest.mark.usefixtures("no_cluster")
@pytest.mark.parametrize(
    "call",
    [
        lambda helm, chart, values_file: helm.install("demo", chart, "default", values_file=values_file, timeout_s=5),
        lambda helm, chart, values_file: helm.upgrade("demo", chart, "default", values_file=values_file, timeout_s=5),
        lambda helm, chart, values_file: helm.dry_run("demo", chart, "default", values_file=values_file, timeout_s=5),
        lambda helm, chart, values_file: helm.uninstall("demo", "default", timeout_s=5),
    ],
    ids=["install", "upgrade", "dry_run", "uninstall"],
)
async def test_a_call_reports_a_cluster_that_does_not_answer(chart, values_file, call):
    result = await call(Helm(), chart, values_file)

    assert not result.ok
    assert "cluster unreachable" in result.message
    assert result.manifest is None


@pytest.mark.usefixtures("no_cluster")
async def test_status_raises_for_a_cluster_that_does_not_answer():
    with pytest.raises(HelmError, match="cluster unreachable"):
        await Helm().status("demo", "default")


@pytest.mark.parametrize(
    "text",
    ["1e3", "12345e7", "0o17", "0123", "n", "yes", "null", "", "2026-12-22", "a: b # c", "a\nb\n", "\x85", "é"],
)
async def test_a_text_reaches_the_chart_unchanged(chart, tmp_path, text):
    (chart / "templates/configmap.yaml").write_text("value: {{ .Values.value | toJson | b64enc }}\n")
    values_file = write_values_file(tmp_path, {"value": text})

    command = ["helm", "template", "demo", str(chart), "--values", str(values_file)]
    output = subprocess.run(command, capture_output=True, text=True, check=True).stdout

    assert json.loads(base64.b64decode(output.split("value: ")[1])) == text
