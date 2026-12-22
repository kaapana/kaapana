import json

import pytest
from app.parameter_types import IntegerParameter, StringParameter
from app.schemas import HelmChartContent
from pydantic import ValidationError

from tests.helpers import EXAMPLE_DIR


def _content(**changes):
    return {**json.loads((EXAMPLE_DIR / "helm-chart-content.json").read_text()), **changes}


def _parameter(**changes):
    return {"key": "memory", "label": "Memory", "type": "integer", "chart_value": "resources.memory", **changes}


def test_the_example_is_a_valid_content():
    content = HelmChartContent.model_validate(_content())

    assert content.name == "jupyterlab"
    assert [type(parameter) for parameter in content.parameters] == [StringParameter, IntegerParameter]


def test_a_content_without_parameters_is_valid():
    content = _content()
    del content["parameters"]

    assert HelmChartContent.model_validate(content).parameters == []


@pytest.mark.parametrize(
    "changes",
    [
        {"unknown": 1},
        {"name": "JupyterLab"},
        {"name": "jupyter--lab"},
        {"display_name": None},
        {"parameters": [_parameter(type="date")]},
        {"parameters": [{"key": "memory", "label": "Memory", "chart_value": "resources.memory"}]},
        {"parameters": [_parameter(unknown=1)]},
        {"parameters": [_parameter(default="8")]},
        {"parameters": [_parameter(default=True)]},
        {"parameters": [_parameter(required="no")]},
        {"parameters": [_parameter(type="choice", choices=[])]},
        {"parameters": [_parameter(type="list")]},
        {"parameters": [_parameter(type="list", items={"type": "list", "items": {"type": "string"}})]},
        {"parameters": [_parameter(type="list", items={"type": "string", "key": "a"})]},
    ],
    ids=[
        "unknown field",
        "name in upper case",
        "name with a double hyphen",
        "no display name",
        "unknown parameter type",
        "parameter without a type",
        "unknown field in a parameter",
        "integer default as text",
        "integer default as a boolean",
        "required as text",
        "choice without choices",
        "list without a type for its entries",
        "list of lists",
        "unknown field in the type of the entries",
    ],
)
def test_a_content_that_breaks_the_format_is_rejected(changes):
    with pytest.raises(ValidationError):
        HelmChartContent.model_validate(_content(**changes))
