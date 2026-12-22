from collections import Counter
from collections.abc import Iterable

from pydantic import TypeAdapter, ValidationError
from pydantic_core import ErrorDetails

from app.parameter_types import ListParameter, ParameterDeclaration
from app.schemas import HelmChartContent, ParameterValue


class InvalidParametersError(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("\n".join(problems))


# Pydantic does not run these rules as validators, for two reasons. It would stop before the checks that need the
# values.yaml, so the developer would not see all problems at once. It would also apply these rules to a stored
# chart at every read, so a stricter rule could make an old chart unreadable.
def check_declarations(content: HelmChartContent, values_yaml: object, platform_paths: list[str]) -> None:
    """Refuse parameters that no user of the chart could set correctly.

    The platform overwrites the chart values at `platform_paths`, so the value of a user would be lost there.

    Raises InvalidParametersError with the problems of all parameters, so that the developer can fix them together.
    """
    problems = [
        f"Several parameters have the key '{key}'." for key in _duplicates(p.key for p in content.parameters)
    ] + [
        f"Several parameters set the chart value '{path}'."
        for path in _duplicates(p.chart_value for p in content.parameters)
    ]
    for parameter in content.parameters:
        problems += _chart_value_problems(parameter, values_yaml, platform_paths)
        if rule_problem := parameter.rule_problem():
            problems.append(f"The parameter '{parameter.key}' is not valid: {rule_problem}")
        elif parameter.default is not None:
            problems += _value_problems(parameter, parameter.default, "default")
    if problems:
        raise InvalidParametersError(problems)


def get_defaults(content: HelmChartContent) -> dict[str, ParameterValue]:
    """Return the chart values that the defaults of the parameters set, by their dotted path."""
    return {
        parameter.chart_value: parameter.default for parameter in content.parameters if parameter.default is not None
    }


def check_values(content: HelmChartContent, values: dict[str, ParameterValue]) -> dict[str, ParameterValue]:
    """Check the values of a request and return the chart values that they set, by their dotted path.

    A parameter without a value gets its default. Raises InvalidParametersError with all problems.
    """
    declared = {parameter.key for parameter in content.parameters}
    problems = [f"The chart does not declare the parameter '{key}'." for key in values if key not in declared]
    chart_values: dict[str, ParameterValue] = {}
    for parameter in content.parameters:
        value = values.get(parameter.key, parameter.default)
        if value is not None:
            problems += _value_problems(parameter, value, "value")
            chart_values[parameter.chart_value] = value
        elif parameter.required:
            problems.append(f"The parameter '{parameter.key}' is required and has no value.")
    if problems:
        raise InvalidParametersError(problems)
    return chart_values


def _value_problems(parameter: ParameterDeclaration, value: ParameterValue, name: str) -> list[str]:
    try:
        TypeAdapter(parameter.value_type()).validate_python(value, strict=True)
    except ValidationError as error:
        return [
            f"The {name} of the parameter '{parameter.key}' is not valid{_entry(field_error)}: {field_error['msg']}."
            for field_error in error.errors()
        ]
    return []


def _entry(field_error: ErrorDetails) -> str:
    return f" at entry {field_error['loc'][0] + 1}" if field_error["loc"] else ""


def _chart_value_problems(parameter: ParameterDeclaration, values_yaml: object, platform_paths: list[str]) -> list[str]:
    subject = f"The parameter '{parameter.key}' sets the chart value '{parameter.chart_value}', which"
    if any(_overlap(parameter.chart_value, path) for path in platform_paths):
        return [f"{subject} the platform sets."]

    value = values_yaml
    for key in parameter.chart_value.split("."):
        if not isinstance(value, dict) or key not in value:
            return [f"{subject} does not exist in the values.yaml of the chart."]
        value = value[key]
    # Helm does not compare the type of a new value with the type in the values.yaml. A template that expects a list
    # would fail on a single value, and the other way round. An empty value has no type, so it is allowed.
    if isinstance(parameter, ListParameter):
        if value is not None and not isinstance(value, list):
            return [f"{subject} is not a list in the values.yaml of the chart."]
    elif isinstance(value, dict | list):
        return [f"{subject} is not a single value in the values.yaml of the chart."]
    return []


def _overlap(path: str, other_path: str) -> bool:
    return f"{path}.".startswith(f"{other_path}.") or f"{other_path}.".startswith(f"{path}.")


def _duplicates(texts: Iterable[str]) -> list[str]:
    return [text for text, count in Counter(texts).items() if count > 1]
