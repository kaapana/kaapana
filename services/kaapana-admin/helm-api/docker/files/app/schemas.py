from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    # Without strict mode pydantic converts values, so "8" would pass as the integer 8.
    model_config = ConfigDict(extra="forbid", strict=True)


class StringType(Strict):
    type: Literal["string"]
    pattern: str | None = Field(
        None,
        description="Regular expression that the whole value must match, without lookarounds and backreferences.",
    )


class IntegerType(Strict):
    type: Literal["integer"]
    minimum: int | None = None
    maximum: int | None = None


class BooleanType(Strict):
    type: Literal["boolean"]


class Choice(Strict):
    value: str
    label: str


class ChoiceType(Strict):
    type: Literal["choice"]
    choices: list[Choice] = Field(min_length=1)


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


ParameterDeclaration = Annotated[
    StringParameter | IntegerParameter | BooleanParameter | ChoiceParameter | ListParameter,
    Field(discriminator="type"),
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


ParameterValue = ItemValue | list[ItemValue]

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


class ReleaseStatus(StrEnum):
    """The status of a release in the cluster.

    - `pending`: helm installs or changes the release.
    - `deployed`: the cluster accepted the objects of the release. Its pods can still fail to start.
    - `failed`: the install or the last change of the release failed or was interrupted.
    - `uninstalling`: helm removes the release, or the uninstall was interrupted.
    - `missing`: helm does not know the release. Its install was interrupted, or it was removed without the Helm API.
    - `unknown`: helm cannot tell the status.
    """

    PENDING = "pending"
    DEPLOYED = "deployed"
    FAILED = "failed"
    UNINSTALLING = "uninstalling"
    MISSING = "missing"
    UNKNOWN = "unknown"


class ReleaseState(Strict):
    status: ReleaseStatus
