import re

from app.api.v1.services.errors import InvalidReleaseError
from app.schemas import (
    BooleanParameter,
    ChoiceParameter,
    HelmChartContent,
    IntegerParameter,
    ParameterDeclaration,
    ParameterValue,
    StringParameter,
)


def validate_parameters(content: HelmChartContent, values: dict[str, ParameterValue]) -> dict[str, ParameterValue]:
    """Check the values against the parameters of the chart and return the chart values that they set.

    The result maps the dotted path of each chart value to its value. A parameter without a value gets its
    default. The first problem raises InvalidReleaseError.
    """
    declared = {parameter.key: parameter for parameter in content.parameters}

    undeclared = [key for key in values if key not in declared]
    if undeclared:
        raise InvalidReleaseError(f"The chart does not declare the parameters: {', '.join(sorted(undeclared))}.")

    for parameter in content.parameters:
        if parameter.required and _is_empty(values.get(parameter.key, parameter.default)):
            raise InvalidReleaseError(f"The parameter '{parameter.key}' is required and has no value.")

    chart_values: dict[str, ParameterValue] = {}
    for parameter in content.parameters:
        value = values.get(parameter.key, parameter.default)
        if value is None:
            continue
        _check_value(parameter, value)
        chart_values[parameter.chart_value] = value
    return chart_values


def _is_empty(value: ParameterValue | None) -> bool:
    return value is None or value == ""


def _check_value(parameter: ParameterDeclaration, value: ParameterValue) -> None:
    if isinstance(parameter, StringParameter):
        _check_string(parameter, value)
    elif isinstance(parameter, IntegerParameter):
        _check_integer(parameter, value)
    elif isinstance(parameter, BooleanParameter):
        if not isinstance(value, bool):
            raise _does_not_fit(parameter, "a boolean")
    elif isinstance(parameter, ChoiceParameter):
        _check_choice(parameter, value)


def _check_string(parameter: StringParameter, value: ParameterValue) -> None:
    if not isinstance(value, str):
        raise _does_not_fit(parameter, "a string")
    if parameter.pattern is None:
        return
    try:
        matches = re.fullmatch(parameter.pattern, value) is not None
    except re.error:
        raise InvalidReleaseError(
            f"The pattern of the parameter '{parameter.key}' is not a valid regular expression."
        ) from None
    if not matches:
        raise InvalidReleaseError(f"The value of the parameter '{parameter.key}' does not match {parameter.pattern}.")


def _check_integer(parameter: IntegerParameter, value: ParameterValue) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _does_not_fit(parameter, "an integer")
    if parameter.minimum is not None and value < parameter.minimum:
        raise InvalidReleaseError(f"The value of the parameter '{parameter.key}' is below {parameter.minimum}.")
    if parameter.maximum is not None and value > parameter.maximum:
        raise InvalidReleaseError(f"The value of the parameter '{parameter.key}' is above {parameter.maximum}.")


def _check_choice(parameter: ChoiceParameter, value: ParameterValue) -> None:
    choices = [choice.value for choice in parameter.choices]
    if value not in choices:
        raise InvalidReleaseError(
            f"The value of the parameter '{parameter.key}' is none of the choices: {', '.join(choices)}."
        )


def _does_not_fit(parameter: ParameterDeclaration, expected: str) -> InvalidReleaseError:
    return InvalidReleaseError(f"The value of the parameter '{parameter.key}' is not {expected}.")
