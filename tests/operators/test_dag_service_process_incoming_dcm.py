"""The ingest DAG as Airflow's DagBag loads it, in a process of its own so that its imports stay out of the other
tests."""

import json
import os
import subprocess
import sys

import pytest

from .utils import DICOM_TAG_DICT, KAAPANA_DIR

DAG_FILE = (
    KAAPANA_DIR / "data-processing/kaapana-plugin/extension/docker/files/dags/dag_service_process_incoming_dcm.py"
)

_LOAD = r"""
import importlib.machinery
import json
import sys
import types
from unittest.mock import MagicMock

import airflow  # noqa: F401  # loaded while requests is still real: mock_modules() replaces it
from airflow.models import DagBag

sys.path.insert(0, sys.argv[1])
from tests.operators.utils import PLUGIN_DIR, mock_modules

sys.path.insert(0, str(PLUGIN_DIR))
mock_modules()
sys.modules["kaapana.blueprints.kaapana_global_variables"].DEV_MODE = False
sys.modules["data_api"] = types.SimpleNamespace(DataClient=None, StorageClient=None)


class Stubs:
    # The services' client packages the DAG's operators import, which the operator tests stub as they need them.
    packages = ("kaapanapy", "opensearchpy", "minio")

    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in self.packages and name not in sys.modules:
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
        return None

    def create_module(self, spec):
        module = MagicMock()
        module.__path__, module.__spec__ = [], spec
        return module

    def exec_module(self, module):
        pass


sys.meta_path.insert(0, Stubs())
for name in ("kaapanapy", "kaapanapy.helper", "kaapanapy.services"):
    sys.modules[name].__path__ = []
    sys.modules[name].__spec__ = importlib.machinery.ModuleSpec(name, None, is_package=True)

bag = DagBag(dag_folder=sys.argv[2], include_examples=False)
dag = bag.dags.get("service-process-incoming-dcm")
tasks = {
    task.task_id: {
        "trigger_rule": str(task.trigger_rule),
        "upstream": sorted(task.upstream_task_ids),
        "in": getattr(task, "operator_in_dir", None),
        "out": getattr(task, "operator_out_dir", None),
        "dicom_dir": getattr(task, "dicom_dir", None),
    }
    for task in (dag.tasks if dag else [])
}
print(json.dumps({"errors": {path: str(error) for path, error in bag.import_errors.items()}, "tasks": tasks}))
"""


@pytest.fixture(scope="module")
def tasks(tmp_path_factory) -> dict:
    home = tmp_path_factory.mktemp("airflow-home")
    env = {
        **os.environ,
        "AIRFLOW_HOME": str(home),
        "AIRFLOW__CORE__LOAD_EXAMPLES": "False",
        # As the platform's airflow.cfg has it; a task's executor must be one of them.
        "AIRFLOW__CORE__EXECUTOR": "LocalExecutor,KubernetesExecutor",
        "AIRFLOW_VAR_ENABLE_JOB_SCHEDULER": "True",
        "DICT_PATH": str(DICOM_TAG_DICT),
        # What the Airflow pods set and the operators read when the DAG is built.
        **{
            f"{name}_URL": f"http://{name.lower()}"
            for name in (
                "AII",
                "DICOM_WEB_FILTER",
                "KAAPANA_BACKEND",
                "KEYCLOAK",
                "KUBE_HELM",
                "MINIO",
                "NOTIFICATION",
                "OPENSEARCH",
            )
        },
    }
    loaded = subprocess.run(
        [sys.executable, "-c", _LOAD, str(KAAPANA_DIR), str(DAG_FILE)],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert loaded.returncode == 0, loaded.stderr[-3000:]
    answer = json.loads(loaded.stdout.strip().splitlines()[-1])
    assert answer["errors"] == {}
    return answer["tasks"]


def test_the_entry_runs_after_the_upload_also_when_it_failed(tasks) -> None:
    entry, upload = tasks["add-dicomweb-entry"], tasks["upload-series-to-data-api"]

    assert (entry["trigger_rule"], entry["upstream"]) == ("all_done", ["upload-series-to-data-api"])
    assert (entry["in"], entry["dicom_dir"]) == (upload["out"], tasks["get-input-data"]["out"])


def test_a_failed_upload_still_fails_the_run_and_the_workflow_dir_outlives_the_entry(tasks) -> None:
    check = tasks["check-success"]

    assert check["trigger_rule"] == "none_failed"
    assert {"upload-series-to-data-api", "add-dicomweb-entry"} <= set(check["upstream"])
    assert "add-dicomweb-entry" in tasks["workflow-cleaner"]["upstream"]
