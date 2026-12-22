from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from pydantic_core import SchemaError

# Helm reads the numbers of a values file as floats. A float holds every integer exactly only up to this limit.
MAX_INTEGER = 2**53 - 1


class Strict(BaseModel):
    # Without strict mode pydantic converts values, so "8" would pass as the integer 8.
    model_config = ConfigDict(extra="forbid", strict=True)


# Every type of a parameter holds its rules in two methods. `value_type` returns the type that a value must have. The
# default of the parameter and the value of a request are checked with it, so both follow the same rules.
# `rule_problem` returns why the rules themselves cannot be used, or None if they can.
class StringType(Strict):
    type: Literal["string"]
    pattern: str | None = Field(
        None,
        description="Regular expression that the whole value must match, without lookarounds and backreferences.",
    )

    def value_type(self) -> Any:
        return str if self.pattern is None else Annotated[str, Field(pattern=f"^(?:{self.pattern})$")]

    def rule_problem(self) -> str | None:
        # A pattern such as `a)|(b` is valid only inside the group that `value_type` puts around it. It would then
        # accept a value that matches only in part.
        try:
            TypeAdapter(Annotated[str, Field(pattern=self.pattern)])
            TypeAdapter(self.value_type())
        except SchemaError:
            return "The pattern is not a regular expression that can be used."
        return None


class IntegerType(Strict):
    type: Literal["integer"]
    minimum: int | None = None
    maximum: int | None = None

    def value_type(self) -> Any:
        lowest, highest = self._limits()
        return Annotated[int, Field(ge=lowest, le=highest)]

    def rule_problem(self) -> str | None:
        lowest, highest = self._limits()
        return "The minimum and the maximum allow no value." if lowest > highest else None

    def _limits(self) -> tuple[int, int]:
        lowest = -MAX_INTEGER if self.minimum is None else max(self.minimum, -MAX_INTEGER)
        highest = MAX_INTEGER if self.maximum is None else min(self.maximum, MAX_INTEGER)
        return lowest, highest


class BooleanType(Strict):
    type: Literal["boolean"]

    def value_type(self) -> Any:
        return bool

    def rule_problem(self) -> str | None:
        return None


class Choice(Strict):
    value: str
    label: str


class ChoiceType(Strict):
    type: Literal["choice"]
    choices: list[Choice] = Field(min_length=1)

    def value_type(self) -> Any:
        return Literal[tuple(choice.value for choice in self.choices)]

    def rule_problem(self) -> str | None:
        values = {choice.value for choice in self.choices}
        return "Several choices have the same value." if len(values) < len(self.choices) else None


class ParameterBase(Strict):
    key: str
    label: str
    description: str = ""
    required: bool = Field(
        False,
        description="A required parameter needs a value. A text can be empty only if a pattern allows it, and a list "
        "needs at least one entry.",
    )
    chart_value: str = Field(
        description="Dotted path of the chart value that receives the parameter. It must exist in the values.yaml of "
        "the chart. It cannot be a chart value whose own name contains a dot."
    )


class StringParameter(StringType, ParameterBase):
    default: str | None = None

    def value_type(self) -> Any:
        if self.required and self.pattern is None:
            return Annotated[str, Field(min_length=1)]
        return super().value_type()


class IntegerParameter(IntegerType, ParameterBase):
    default: int | None = None


class BooleanParameter(BooleanType, ParameterBase):
    default: bool | None = None


class ChoiceParameter(ChoiceType, ParameterBase):
    default: str | None = None


ItemType = Annotated[StringType | IntegerType | BooleanType | ChoiceType, Field(discriminator="type")]
ItemValue = str | int | bool


class ListParameter(ParameterBase):
    """The value of the user replaces the whole list in the chart value."""

    type: Literal["list"]
    items: ItemType = Field(description="The type of every entry, with its rules.")
    default: list[ItemValue] | None = None

    def value_type(self) -> Any:
        return Annotated[list[self.items.value_type()], Field(min_length=1 if self.required else 0)]

    def rule_problem(self) -> str | None:
        return self.items.rule_problem()


ParameterDeclaration = Annotated[
    StringParameter | IntegerParameter | BooleanParameter | ChoiceParameter | ListParameter,
    Field(discriminator="type"),
]
