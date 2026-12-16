import importlib.util
import sys
from unittest.mock import MagicMock

from airflow.operators.empty import EmptyOperator

from ..operators.utils import KAAPANA_DIR

DAG_FILE = (
    KAAPANA_DIR / "data-processing/kaapana-plugin/extension/docker/files/dags"
    "/dag_service_process_incoming_dcm.py"
)
OPERATORS = [
    "DcmValidatorOperator",
    "GenerateThumbnailOperator",
    "KaapanaPythonBaseOperator",
    "LocalAddToDatasetOperator",
    "LocalAssignDataToProjectOperator",
    "LocalAutoTriggerOperator",
    "LocalDcm2JsonOperator",
    "LocalDcmBranchingOperator",
    "LocalDicomSendOperator",
    "LocalGetInputDataOperator",
    "LocalGetRefSeriesOperator",
    "LocalJson2MetaOperator",
    "LocalMinioOperator",
    "LocalRemoveDicomTagsOperator",
    "LocalValidationResult2MetaOperator",
    "LocalWorkflowCleanerOperator",
]


def _stand_in(class_name):
    def create(dag, name=None, **kwargs):
        task = EmptyOperator(task_id=name or class_name, dag=dag)
        task.operator_out_dir = task.task_id
        task.created_with = kwargs
        return task

    return create


def test_rules_for_imported_data_run_after_index_and_project_assignment(monkeypatch):
    for module in [
        "kaapana",
        "kaapana.blueprints",
        "kaapana.blueprints.kaapana_global_variables",
        "kaapana.operators",
        "kaapana.operators.HelperThumbnails",
        "kaapanapy",
        "kaapanapy.helper",
        "kaapanapy.helper.HelperOpensearch",
        "kaapanapy.settings",
    ]:
        monkeypatch.setitem(sys.modules, module, MagicMock())
    for class_name in OPERATORS:
        module = MagicMock(**{class_name: _stand_in(class_name)})
        monkeypatch.setitem(sys.modules, f"kaapana.operators.{class_name}", module)
    spec = importlib.util.spec_from_file_location("dag_incoming", DAG_FILE)
    dag_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dag_module)

    task = dag_module.dag.get_task("auto-dag-trigger-after-import")
    assert task.upstream_task_ids == {
        "LocalJson2MetaOperator",
        "LocalAssignDataToProjectOperator",
    }
    # the cleaner removes the files the task reads
    assert task.downstream_task_ids == {"LocalWorkflowCleanerOperator", "check-success"}
    assert task.created_with["after_import"] is True
    assert task.created_with["metadata_operator"] is dag_module.extract_metadata

    at_arrival = dag_module.dag.get_task("LocalAutoTriggerOperator")
    assert at_arrival.upstream_task_ids == {"LocalGetInputDataOperator"}
    assert "after_import" not in at_arrival.created_with
