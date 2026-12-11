from airflow.models import DAG
from kaapana.blueprints.kaapana_global_variables import (
    DEFAULT_REGISTRY,
    KAAPANA_BUILD_VERSION,
)
from task_api.processing_container.task_models import RemoteExecutionConfig, RemoteResources
from task_api_operators.KaapanaTaskOperator import KaapanaTaskOperator

args = {
    "ui_visible": True,
    "owner": "kaapana",
}


with DAG("{{ dag_id }}", default_args=args) as dag:
    hello = KaapanaTaskOperator(
        task_id="hello",
        image=f"{DEFAULT_REGISTRY}/remote-hello:{KAAPANA_BUILD_VERSION}",
        taskTemplate="hello",
        remote_config=RemoteExecutionConfig(
            backend_id="hpc",
            profile="cpu-default",
            resources=RemoteResources(cpus=1, memory_mib=512, walltime_s=600),
        ),
    )
