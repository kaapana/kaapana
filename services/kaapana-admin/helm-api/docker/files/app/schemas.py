from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    # Without strict mode pydantic converts values, so "8" would pass as the integer 8.
    model_config = ConfigDict(extra="forbid", strict=True)


class ParameterBase(Strict):
    key: str
    label: str
    description: str = ""
    required: bool = Field(
        False, description="A required parameter needs a value. It can be empty only if a pattern allows it."
    )
    chart_value: str = Field(
        description="Dotted path of the chart value that receives the parameter. It must exist in the values.yaml of "
        "the chart. It cannot be a chart value whose own name contains a dot."
    )


class StringParameter(ParameterBase):
    type: Literal["string"]
    default: str | None = None
    pattern: str | None = Field(
        None,
        description="Regular expression that the whole value must match, without lookarounds and backreferences.",
    )


class IntegerParameter(ParameterBase):
    type: Literal["integer"]
    default: int | None = None
    minimum: int | None = None
    maximum: int | None = None


class BooleanParameter(ParameterBase):
    type: Literal["boolean"]
    default: bool | None = None


class Choice(Strict):
    value: str
    label: str


class ChoiceParameter(ParameterBase):
    type: Literal["choice"]
    default: str | None = None
    choices: list[Choice] = Field(min_length=1)


ParameterDeclaration = Annotated[
    StringParameter | IntegerParameter | BooleanParameter | ChoiceParameter, Field(discriminator="type")
]


class HelmChartContent(Strict):
    """The part of a helm-chart content that the Helm API reads.

    Chart developers write it as `helm-chart-content.json`, next to the folder of the helm chart.
    """

    name: str = Field(
        pattern=r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$",
        description="The name consists of lowercase letters, digits and single hyphens, and starts with a letter.",
    )
    version: str
    display_name: str
    description: str
    multi_deployable: bool = False
    parameters: list[ParameterDeclaration] = []


class RegisteredChart(Strict):
    id: str
    version: str
    content: HelmChartContent


class ErrorDetail(Strict):
    detail: str


ParameterValue = str | int | bool

ChartId = Annotated[str, Field(max_length=253, pattern=r"^[a-z0-9][a-z0-9._-]*$")]


class ReleaseCreate(Strict):
    chart_id: ChartId
    name: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
        description="A label for the user, without control characters. Several releases can have the same name.",
    )
    project_id: UUID = Field(strict=False, description="The project that gets the release.")
    parameters: dict[str, ParameterValue] = Field(
        {}, description="The values of the parameters that the chart declares, by their key."
    )


class Release(Strict):
    id: UUID
    chart_id: str
    name: str
    helm_release_name: str = Field(description="The name of the release in the cluster.")
    namespace: str
    parameters: dict[str, ParameterValue]
    installed_at: datetime = Field(description="The time of the install request.")
    project_id: UUID
