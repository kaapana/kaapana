from pathlib import Path

import yaml

from app.schemas import ParameterValue, Strict

VALUES_FILE_NAME = "release-values.yaml"


class ReleaseValues(Strict):
    id: str
    name: str


class ProjectValues(Strict):
    id: str
    namespace: str


def build_values(chart_values: dict[str, ParameterValue], release: ReleaseValues, project: ProjectValues) -> dict:
    """Build the values that helm puts over the values.yaml of the chart.

    A later entry takes precedence over an earlier one:

    1. The values.yaml of the chart. Helm merges it with the result of this function.
    2. `chart_values`, by their dotted path. Each one is the value of the user, or else the default of the parameter.
       A parameter with neither is left out, so the values.yaml of the chart applies.
       If one path contains another, such as `a` and `a.b`, the later one replaces the earlier one.
    3. The values of the platform under `global.kaapana`. A chart cannot replace them.
    """
    values: dict = {}
    for dotted_path, value in chart_values.items():
        *parents, key = dotted_path.split(".")
        node = values
        for parent in parents:
            if not isinstance(node.get(parent), dict):
                node[parent] = {}
            node = node[parent]
        node[key] = value

    platform_values = {"release": release.model_dump(), "project": project.model_dump()}
    values["global"] = {
        **(values["global"] if isinstance(values.get("global"), dict) else {}),
        "kaapana": platform_values,
    }
    return values


def write_values_file(folder: Path, values: dict) -> Path:
    values_file = folder / VALUES_FILE_NAME
    values_file.write_text(yaml.safe_dump(values))
    return values_file
