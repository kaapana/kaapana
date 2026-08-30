from datetime import timedelta
import requests

from airflow.models import DAG
from airflow.operators.empty import EmptyOperator
from airflow.utils.dates import days_ago
from airflow.utils.log.logging_mixin import LoggingMixin
from kaapana.operators.DcmSendOperator import DcmSendOperator
from kaapana.operators.GetInputOperator import GetInputOperator
from kaapana.operators.LocalWorkflowCleanerOperator import LocalWorkflowCleanerOperator
from kaapanapy.settings import KaapanaSettings

SERVICES_NAMESPACE = KaapanaSettings().services_namespace
log = LoggingMixin().log


def _get_projects():
    """
    Return the projects the access-information-point database

    Raises:
        HttpException: If the response from the access-information code has status code >= 400.
    """
    response = requests.get(
        f"http://aii-service.{SERVICES_NAMESPACE}.svc:8080/projects"
    )
    response.raise_for_status()
    return response.json()


existing_projects = _get_projects()
existing_project_names = sorted(
    {project["name"] for project in existing_projects if not project.get("is_archived")}
)

ui_forms = {
    "documentation_form": {
        "path": "/user_guide/system/airflow.html#send-dicom",
    },
    "workflow_form": {
        "type": "object",
        "properties": {
            "pacs_host": {
                "title": "Receiver host",
                "description": "Specify the url/IP of the DICOM receiver. If not specified will send to the platform itself.",
                "type": "string",
                "default": "",
            },
            "pacs_port": {
                "title": "Receiver port",
                "description": "Specify the port of the DICOM receiver.",
                "type": "integer",
                "required": True,
                "default": 11112,
            },
            "calling_ae_title_scu": {
                "title": "Calling AE Title (SCU)",
                "description": "Specify the local Calling AE Title (AET). If not set, the workflow name will be used. When sending data to external Kaapana instances.",
                "type": "string",
            },
            "called_ae_title_scp": {
                "title": "Called AE Title (SCP)",
                "description": "Specify the remote Called AE Title (AET).",
                "type": "string",
            },
            "project_id": {
                "type": "string",
                "title": "Target project (writes its study shortcode into 0012,0020 Clinical Trial Protocol ID)",
                "description": "The project's external ID (RACOON study shortcode) is written into the DICOMs; the project's short ID is used if no external ID is set. Defaults to the current project.",
                "enum": existing_project_names,
            },
            "single_execution": {
                "title": "single execution",
                "description": "Should each series be processed separately?",
                "type": "boolean",
                "default": False,
                "readOnly": False,
            },
        },
    },
}

args = {
    "ui_visible": True,
    "ui_forms": ui_forms,
    "owner": "kaapana",
    "start_date": days_ago(0),
    "retries": 0,
    "retry_delay": timedelta(seconds=30),
}

dag = DAG(
    dag_id="send-dicom",
    default_args=args,
    concurrency=10,
    max_active_runs=10,
    schedule_interval=None,
)

get_input = GetInputOperator(dag=dag)
dcm_send = DcmSendOperator(
    dag=dag,
    input_operator=get_input,
    level="element",
    enable_proxy=True,
    no_proxy=".svc,.svc.cluster,.svc.cluster.local",
    labels={"network-access-external-ips": "true"},
)

clean = LocalWorkflowCleanerOperator(dag=dag, clean_workflow_dir=True)


check_success = EmptyOperator(task_id="check-success", dag=dag, trigger_rule="none_failed")
get_input >> dcm_send >> [clean, check_success]
