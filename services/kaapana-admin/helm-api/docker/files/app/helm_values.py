from pydantic import Field

from app.config import settings
from app.schemas import ParameterValue, Strict

# Every namespace in which charts create pods has this secret.
IMAGE_PULL_SECRET = "registry-secret"


class ReleaseValues(Strict):
    id: str
    name: str = Field(
        description="The label that the user gave the release. It is not unique and can hold any printable character."
    )


class ChartValues(Strict):
    id: str
    version: str


class ProjectValues(Strict):
    id: str
    short_id: str
    namespace: str
    bucket: str


class NamespaceValues(Strict):
    services: str
    admin: str


class PlatformValues(Strict):
    """The values that every chart gets under `global.kaapana`.

    Charts of other developers read them, so a field must not be renamed or removed.
    """

    release: ReleaseValues
    chart: ChartValues
    project: ProjectValues
    namespaces: NamespaceValues
    url_path: str = Field(description="The path under which the release serves its web interface.")
    hostname: str
    registry_url: str
    build_version: str
    pull_policy: str
    image_pull_secret: str
    platform_prefix: str
    internal_cidrs: list[str]


def get_platform_values(
    release: ReleaseValues, helm_release_name: str, chart: ChartValues, project: ProjectValues
) -> PlatformValues:
    return PlatformValues(
        release=release,
        chart=chart,
        project=project,
        namespaces=NamespaceValues(services=settings.SERVICES_NAMESPACE, admin=settings.ADMIN_NAMESPACE),
        # Several releases can have the same label, so the path contains the name of the helm release, which is unique.
        url_path=f"/applications/project/{project.id}/release/{helm_release_name}",
        hostname=settings.PLATFORM_HOSTNAME,
        registry_url=settings.REGISTRY_URL,
        build_version=settings.BUILD_VERSION,
        pull_policy=settings.PULL_POLICY,
        image_pull_secret=IMAGE_PULL_SECRET,
        platform_prefix=settings.PLATFORM_PREFIX,
        internal_cidrs=settings.INTERNAL_CIDRS,
    )


def build_values(chart_values: dict[str, ParameterValue], platform_values: PlatformValues) -> dict:
    """Build the values that helm puts over the values.yaml of the chart.

    The keys of `chart_values` are dotted paths. No path overlaps with another one or with the values of the
    platform, because the registration of a chart refuses such parameters.
    """
    values: dict = {}
    for dotted_path, value in chart_values.items():
        *parents, key = dotted_path.split(".")
        node = values
        for parent in parents:
            node = node.setdefault(parent, {})
        node[key] = value
    values.setdefault("global", {})["kaapana"] = platform_values.model_dump()
    return values
