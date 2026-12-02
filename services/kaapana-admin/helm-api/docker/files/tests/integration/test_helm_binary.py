import shutil

import pytest
import yaml
from app import helm
from app.charts import PLATFORM_VALUE_PLACEHOLDERS, validate_chart
from app.errors import InvalidRequestError

from tests.helpers import CHART, register

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(shutil.which("helm") is None, reason="The helm binary is not installed."),
]


@pytest.fixture
def chart(tmp_path):
    return shutil.copytree(CHART, tmp_path / "chart")


async def test_the_test_chart_passes_helm_lint(chart):
    assert (await helm.lint(chart)).ok


async def test_a_chart_that_reads_a_platform_value_passes_with_the_placeholders(chart, tmp_path):
    template = chart / "templates/configmap.yaml"
    template.write_text(template.read_text() + "  host: {{ .Values.global.kaapana.hostname | quote }}\n")
    values_file = tmp_path / "platform-values.yaml"
    values_file.write_text(yaml.safe_dump({"global": {"kaapana": PLATFORM_VALUE_PLACEHOLDERS}}))

    assert not (await helm.lint(chart)).ok
    assert (await helm.lint(chart, values_file)).ok


async def test_a_refused_chart_is_not_named_by_its_directory(chart):
    (chart / "Chart.yaml").unlink()

    with pytest.raises(InvalidRequestError) as refused:
        await validate_chart(chart, [])

    assert "helm lint rejects the chart" in str(refused.value)
    assert str(chart) not in str(refused.value)


async def test_a_lint_that_takes_too_long_is_stopped(chart):
    template = chart / "templates/configmap.yaml"
    loops = "{{ range until 10000 }}{{ range until 10000 }}{{ range until 10000 }}x{{ end }}{{ end }}{{ end }}"
    template.write_text(template.read_text() + f"  slow: {loops}\n")

    result = await helm.lint(chart, timeout_s=2)

    assert not result.ok
    assert "did not finish" in result.message


async def test_the_example_extension_is_registered(client):
    response = await register(client)

    assert response.status_code == 201


async def test_a_chart_with_a_broken_template_is_refused_with_the_problem(client, chart):
    (chart / "templates/broken.yaml").write_text("data:\n  broken: {{ .Values.data.projectFolder\n")

    response = await register(client, chart=chart)

    assert response.status_code == 400
    assert "templates/broken.yaml" in response.json()["detail"]
    assert "unclosed action" in response.json()["detail"]
