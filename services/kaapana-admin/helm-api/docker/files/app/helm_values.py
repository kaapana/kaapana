from pathlib import Path
from typing import Any
from uuid import UUID

import yaml
from pydantic import Field

from app.config import settings
from app.schemas import ParameterValue, Strict

# Every namespace in which charts create pods has this secret.
IMAGE_PULL_SECRET = "registry-secret"
VALUES_FILE_NAME = "release-values.yaml"
EXAMPLE_ID = str(UUID(int=0))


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


def build_values(
    chart_values: dict[str, ParameterValue],
    release: ReleaseValues,
    helm_release_name: str,
    chart: ChartValues,
    project: ProjectValues,
    project_name: str,
) -> dict:
    """Build the values that helm puts over the values.yaml of the chart.

    A later entry takes precedence over an earlier one:

    1. The values.yaml of the chart. Helm merges it with the result of this function.
    2. `chart_values`, by their dotted path. Each one is the value of the user, or else the default of the parameter.
       A parameter with neither is left out, so the values.yaml of the chart applies.
    3. The values of the platform under their old names, directly under `global`.
    4. The values of the platform under `global.kaapana`.

    The registration of a chart refuses parameters that overlap with each other or with the values of the platform.
    """
    values: dict = {}
    for dotted_path, value in chart_values.items():
        *parents, key = dotted_path.split(".")
        node = values
        for parent in parents:
            node = node.setdefault(parent, {})
        node[key] = value
    global_values = values.setdefault("global", {})
    global_values.update(_get_legacy_values(project, project_name))
    global_values["kaapana"] = _get_platform_values(release, helm_release_name, chart, project).model_dump()
    return values


def build_example_values(content_name: str, content_version: str, chart_values: dict[str, ParameterValue]) -> dict:
    """Build values like those of an install, for the check of a chart that has no release yet."""
    short_id = EXAMPLE_ID[:8]
    project = ProjectValues(
        id=EXAMPLE_ID,
        short_id=short_id,
        namespace=f"{settings.PLATFORM_PREFIX}-project-{short_id}",
        bucket=f"project-{short_id}",
    )
    return build_values(
        chart_values,
        ReleaseValues(id=EXAMPLE_ID, name="example"),
        f"{content_name}-{short_id}",
        ChartValues(id=content_name, version=content_version),
        project,
        "example",
    )


def get_platform_paths() -> list[str]:
    """Return the paths of the chart values that only the platform sets."""
    example_global = build_example_values("example", "1", {})["global"]
    return [f"global.{key}" for key in example_global]


def _get_platform_values(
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


def _get_legacy_values(project: ProjectValues, project_name: str) -> dict[str, Any]:
    """Return the values of the platform under their old names, for charts that do not read `global.kaapana` yet."""
    return {
        **settings.LEGACY_GLOBAL,
        "project_id": project.id,
        "project_name": project_name,
        "project_short_id": project.short_id,
        "project_namespace": project.namespace,
    }


class _ValuesDumper(yaml.SafeDumper):
    """Quote every text.

    PyYAML writes texts such as `1e3` or `n` without quotes, and helm would read them as a number or a boolean.
    """


_ValuesDumper.add_representer(
    str, lambda dumper, text: dumper.represent_scalar("tag:yaml.org,2002:str", text, style='"')
)


def write_values_file(folder: Path, values: dict) -> Path:
    values_file = folder / VALUES_FILE_NAME
    values_file.write_text(yaml.dump(values, Dumper=_ValuesDumper))
    return values_file
