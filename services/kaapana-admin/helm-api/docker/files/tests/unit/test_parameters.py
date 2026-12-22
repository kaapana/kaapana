import pytest
from app.parameter_types import MAX_INTEGER
from app.parameters import InvalidParametersError, check_declarations, check_values
from app.schemas import HelmChartContent

CHART_VALUES = {"text": "/", "number": 8, "empty": None, "group": {"a": 1, "b": 2}, "items": ["x"]}
PLATFORM_PATHS = ["global.kaapana", "global.registry_url"]
CHOICES = [{"value": "small", "label": "Small"}, {"value": "large", "label": "Large"}]


def content(*parameters):
    declarations = [
        {"key": f"p{number}", "label": "Parameter", "chart_value": "text", **parameter}
        for number, parameter in enumerate(parameters)
    ]
    return HelmChartContent(name="demo", version="1", display_name="Demo", description="", parameters=declarations)


def declaration_problems(*parameters):
    try:
        check_declarations(content(*parameters), CHART_VALUES, PLATFORM_PATHS)
    except InvalidParametersError as error:
        return str(error).splitlines()
    return []


def accepts(parameter, value):
    try:
        chart_values = check_values(content(parameter), {"p0": value})
    except InvalidParametersError:
        return False
    assert chart_values == {"text": value}
    return True


@pytest.mark.parametrize(
    "parameter",
    [
        {"type": "string", "pattern": "[a-z]+", "default": "abc"},
        {"type": "string", "pattern": "([a-z]+)?", "default": "", "required": True},
        {"type": "string", "chart_value": "empty"},
        {"type": "integer", "minimum": 2, "maximum": 2, "default": 2, "chart_value": "group.a"},
        {"type": "boolean", "default": False},
        {"type": "choice", "choices": CHOICES, "default": "large"},
        {"type": "list", "items": {"type": "choice", "choices": CHOICES}, "default": ["large"], "chart_value": "items"},
        {"type": "list", "items": {"type": "integer"}, "default": [], "chart_value": "empty"},
    ],
)
def test_a_declaration_that_can_be_used_is_accepted(parameter):
    assert declaration_problems(parameter) == []


@pytest.mark.parametrize(
    ("parameter", "problem"),
    [
        ({"type": "string", "chart_value": "missing"}, "does not exist"),
        ({"type": "string", "chart_value": "text.below"}, "does not exist"),
        ({"type": "string", "chart_value": "group"}, "is not a single value"),
        ({"type": "string", "chart_value": "items"}, "is not a single value"),
        ({"type": "string", "chart_value": "global"}, "the platform sets"),
        ({"type": "string", "chart_value": "global.kaapana"}, "the platform sets"),
        ({"type": "string", "chart_value": "global.kaapana.release.name"}, "the platform sets"),
        ({"type": "string", "chart_value": "global.registry_url"}, "the platform sets"),
        ({"type": "string", "pattern": "("}, "The pattern"),
        ({"type": "string", "pattern": "a)|(b"}, "The pattern"),
        ({"type": "string", "pattern": "(?x)a # b"}, "The pattern"),
        ({"type": "string", "pattern": "(?=a)a"}, "The pattern"),
        ({"type": "string", "pattern": "a{99999999999}"}, "The pattern"),
        ({"type": "string", "pattern": "[a-z]+", "default": "1"}, "The default"),
        ({"type": "string", "required": True, "default": ""}, "The default"),
        ({"type": "integer", "minimum": 5, "maximum": 1}, "The minimum"),
        ({"type": "integer", "minimum": MAX_INTEGER + 1}, "The minimum"),
        ({"type": "integer", "maximum": 64, "default": 65}, "The default"),
        ({"type": "integer", "default": MAX_INTEGER + 1}, "The default"),
        ({"type": "choice", "choices": CHOICES, "default": "medium"}, "The default"),
        ({"type": "choice", "choices": [CHOICES[0], CHOICES[0]]}, "Several choices"),
        ({"type": "list", "items": {"type": "string"}}, "is not a list"),
        ({"type": "list", "items": {"type": "string"}, "chart_value": "group"}, "is not a list"),
        ({"type": "list", "items": {"type": "string", "pattern": "("}, "chart_value": "items"}, "The pattern"),
        ({"type": "list", "items": {"type": "integer"}, "default": ["1"], "chart_value": "items"}, "The default"),
        (
            {"type": "list", "items": {"type": "string"}, "required": True, "default": [], "chart_value": "items"},
            "The default",
        ),
    ],
)
def test_a_declaration_that_cannot_be_used_is_refused(parameter, problem):
    [found] = declaration_problems(parameter)

    assert problem in found
    assert "'p0'" in found


def test_two_parameters_cannot_share_a_key_or_a_chart_value():
    first = {"type": "string", "key": "same"}

    assert declaration_problems(first, {**first, "chart_value": "number"}) == [
        "Several parameters have the key 'same'."
    ]
    assert declaration_problems(first, {**first, "key": "other"}) == ["Several parameters set the chart value 'text'."]


def test_a_chart_value_beside_the_platform_values_can_be_set():
    chart_values = {"global": {"kaapana_color": "blue"}}

    check_declarations(content({"type": "string", "chart_value": "global.kaapana_color"}), chart_values, PLATFORM_PATHS)


def test_all_problems_of_the_declarations_are_reported():
    problems = declaration_problems(
        {"type": "string", "chart_value": "missing", "pattern": "("}, {"type": "integer", "minimum": 5, "maximum": 1}
    )

    assert len(problems) == 3


@pytest.mark.parametrize(
    ("parameter", "value", "accepted"),
    [
        ({"type": "string"}, "abc", True),
        ({"type": "string"}, "", True),
        ({"type": "string"}, 3, False),
        ({"type": "string", "required": True}, "", False),
        ({"type": "string", "pattern": "[a-z]+"}, "abc", True),
        ({"type": "string", "pattern": "[a-z]+"}, "abc1", False),
        ({"type": "string", "pattern": "[a-z]+"}, "abc\n", False),
        ({"type": "string", "pattern": "[a-z]+"}, "", False),
        ({"type": "string", "pattern": "a|b"}, "ax", False),
        ({"type": "string", "pattern": "([a-z]+)?"}, "", True),
        ({"type": "string", "pattern": "([a-z]+)?", "required": True}, "", True),
        ({"type": "integer"}, -3, True),
        ({"type": "integer"}, MAX_INTEGER, True),
        ({"type": "integer"}, MAX_INTEGER + 1, False),
        ({"type": "integer"}, "8", False),
        ({"type": "integer"}, True, False),
        ({"type": "integer", "minimum": 2, "maximum": 64}, 2, True),
        ({"type": "integer", "minimum": 2, "maximum": 64}, 1, False),
        ({"type": "integer", "minimum": 2, "maximum": 64}, 65, False),
        ({"type": "boolean"}, False, True),
        ({"type": "boolean"}, "true", False),
        ({"type": "boolean"}, 1, False),
        ({"type": "choice", "choices": CHOICES}, "small", True),
        ({"type": "choice", "choices": CHOICES}, "medium", False),
        ({"type": "choice", "choices": CHOICES}, ["small"], False),
        ({"type": "list", "items": {"type": "string"}}, ["b", "a", "b"], True),
        ({"type": "list", "items": {"type": "string"}}, [], True),
        ({"type": "list", "items": {"type": "string"}, "required": True}, [], False),
        ({"type": "list", "items": {"type": "string"}}, "a", False),
        ({"type": "list", "items": {"type": "string"}}, ["a", 1], False),
        ({"type": "list", "items": {"type": "string", "pattern": "[a-z]+"}}, ["a", "1"], False),
        ({"type": "list", "items": {"type": "integer", "maximum": 3}}, [1, 3], True),
        ({"type": "list", "items": {"type": "integer", "maximum": 3}}, [1, 4], False),
        ({"type": "list", "items": {"type": "integer"}}, [True], False),
        ({"type": "list", "items": {"type": "boolean"}}, [True, False], True),
        ({"type": "list", "items": {"type": "choice", "choices": CHOICES}}, ["small", "large"], True),
        ({"type": "list", "items": {"type": "choice", "choices": CHOICES}}, ["small", "medium"], False),
    ],
)
def test_a_value_must_follow_the_rules_of_its_parameter(parameter, value, accepted):
    assert accepts(parameter, value) is accepted


def test_a_pattern_cannot_block_the_service():
    # A regex engine with backtracking needs exponential time for this value.
    assert not accepts({"type": "string", "pattern": "(a+)+b"}, "a" * 5000)


def test_a_parameter_without_a_value_gets_its_default():
    parameters = content(
        {"type": "string", "default": "/data"},
        {"type": "integer", "chart_value": "number"},
        {"type": "boolean", "default": False, "chart_value": "empty"},
    )

    assert check_values(parameters, {}) == {"text": "/data", "empty": False}


def test_an_empty_text_replaces_the_default():
    assert check_values(content({"type": "string", "default": "/data"}), {"p0": ""}) == {"text": ""}


def test_all_problems_of_the_values_are_reported():
    parameters = content(
        {"type": "string", "required": True}, {"type": "integer", "maximum": 64, "chart_value": "number"}
    )

    with pytest.raises(InvalidParametersError) as error:
        check_values(parameters, {"p1": 65, "other": 1})

    assert str(error.value).splitlines() == [
        "The chart does not declare the parameter 'other'.",
        "The parameter 'p0' is required and has no value.",
        "The value of the parameter 'p1' is not valid: Input should be less than or equal to 64.",
    ]


def test_a_wrong_entry_of_a_list_is_named():
    parameters = content({"type": "list", "items": {"type": "integer"}, "chart_value": "items"})

    with pytest.raises(InvalidParametersError, match="at entry 2: Input should be a valid integer"):
        check_values(parameters, {"p0": [1, "2"]})


@pytest.mark.parametrize("key", ["model_config", "_private", "model_dump", "with space"])
def test_every_key_can_be_used(key):
    assert check_values(content({"type": "string", "key": key}), {key: "a"}) == {"text": "a"}
