"""Checks that the jupyterlab-reporting image installs the plot packages the report
notebooks import.

Workflows ship their report notebook in an image of their own, but
JupyterlabReportingOperator executes it in jupyterlab-reporting, whose base image
carries no plot packages. Nothing else ties the two together: a missing package only
shows when the report task runs."""

import json
import re
from pathlib import Path

import pytest

DATA_PROCESSING = Path(__file__).resolve().parents[1] / "data-processing"
REPORT_REQUIREMENTS = (
    DATA_PROCESSING
    / "kaapana-plugin/processing-containers/jupyterlab-reporting/files/requirements.txt"
)
NOTEBOOKS = sorted(DATA_PROCESSING.glob("**/analysis-scripts/*.ipynb"))
IMPORT_LINE = re.compile(r"^\s*(?:import|from)\s.*", re.MULTILINE)
PLOT_PACKAGE = re.compile(r"\b(?:matplotlib|seaborn|plotly)\b")


def imported_plot_packages(notebook):
    cells = json.loads(notebook.read_text())["cells"]
    code = "\n".join(
        "".join(cell["source"]) for cell in cells if cell["cell_type"] == "code"
    )
    return set(PLOT_PACKAGE.findall("\n".join(IMPORT_LINE.findall(code))))


def installed_packages():
    names = {
        re.split(r"[^\w.-]", line.strip(), maxsplit=1)[0].lower()
        for line in REPORT_REQUIREMENTS.read_text().splitlines()
    }
    if "seaborn" in names:
        names.add("matplotlib")  # a dependency of seaborn
    return names


def test_every_notebook_the_dags_run_is_checked():
    # Without this, a moved notebook would silently drop out of the test below.
    used = {
        name
        for dag in DATA_PROCESSING.glob("**/dag_*.py")
        for name in re.findall(r'notebook_filename="([^"]+)"', dag.read_text())
    }
    assert used
    assert used <= {notebook.name for notebook in NOTEBOOKS}


@pytest.mark.parametrize("notebook", NOTEBOOKS, ids=lambda path: path.name)
def test_report_image_installs_the_plot_packages(notebook):
    missing = imported_plot_packages(notebook) - installed_packages()
    assert not missing, f"{REPORT_REQUIREMENTS} does not install {sorted(missing)}"
