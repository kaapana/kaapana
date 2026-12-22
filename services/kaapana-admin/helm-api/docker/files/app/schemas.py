from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import Field

from app.parameter_types import ItemValue, ParameterDeclaration, Strict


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
