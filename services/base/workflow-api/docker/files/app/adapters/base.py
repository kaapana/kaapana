import logging
from abc import ABC, abstractmethod
from datetime import datetime
from typing import List

from app import schemas


class WorkflowEngineAdapter(ABC):
    """Abstract base class for workflow engine adapters"""

    workflow_engine = "base"

    def __init__(self):
        self.logger = logging.getLogger(self.__class__.__name__)

    async def generate_run_id(self, dag_id: str) -> str:
        run_id = datetime.now().strftime("%y%m%d%H%M%S%f")
        return f"{dag_id}-{run_id}"

    @abstractmethod
    async def validate_definition(self, definition: str) -> None:
        """
        Raise ValueError if the engine would not accept the definition
        """
        pass

    @abstractmethod
    async def submit_workflow_revision(self, revision: schemas.WorkflowRevision) -> schemas.WorkflowRevision:
        """
        Create a workflow revision in the engine
        """
        pass

    @abstractmethod
    async def get_workflow_tasks(
        self,
        revision: "schemas.WorkflowRevision | schemas.WorkflowRef",
    ) -> List[schemas.TaskCreate]:
        """
        Get tasks with task-to-downstream mappings by task titles
        """
        pass

    @abstractmethod
    async def submit_workflow_run(
        self,
        workflow_run: schemas.WorkflowRun,
        project_id: str,
    ) -> schemas.WorkflowRunUpdate:
        """
        Submit a workflow to the external engine

        Args:
            workflow_run (schemas.WorkflowRun): The workflow run to submit
            project_id (str): project_id extracted from the Project header

        Returns:
            schemas.WorkflowRunUpdate: externa_id and lifecycle_status of the submitted workflow run
        """
        pass

    @abstractmethod
    async def get_workflow_run_task_runs(self, workflow_run_external_id: str) -> List[schemas.TaskRunUpdate]:
        """
        Get tasks for a workflow run from the external engine.

        Args:
            workflow_run_external_id (id): The id of the workflow run.

        Returns:
            List[schemas.TaskRunUpdate]: A list of TaskRunUpdate objects.
        """
        pass

    @abstractmethod
    async def get_workflow_run_status(self, workflow_run_external_id: str) -> schemas.WorkflowRunStatus:
        """
        Get the current status of a workflow from the external engine

        Args:
            workflow_run_external_id (str): The external ID of the workflow run in the engine.

        Returns:
            schemas.WorkflowRun: The WorkflowRun object with updated status.
        """
        pass

    @abstractmethod
    async def cancel_workflow_run(self, workflow_run_external_id: str) -> schemas.WorkflowRunStatus:
        """
        Cancels a running workflow run in the engine.

        Args:
            workflow_run_external_id (str): The ID of the workflow run in the engine.

        Returns:
            WorkflowRunStatus: The updated status of the workflow run as canceled.
        """
        pass

    @abstractmethod
    async def retry_workflow_run(self, workflow_run_external_id: str) -> schemas.WorkflowRunStatus:
        """
        Retries a failed or canceled workflow run in the engine.

        Only the tasks that did not complete run again; completed tasks keep
        their results. The run keeps its external ID.

        Args:
            workflow_run_external_id (str): The ID of the workflow run in the engine.

        Returns:
            WorkflowRunStatus: The updated status of the workflow run.
        """
        pass

    @abstractmethod
    async def delete_workflow_run(self, workflow_run_external_id: str) -> None:
        """
        Deletes a finished workflow run and its history from the engine.

        Must be idempotent: a no-op if the engine no longer knows the run.

        Args:
            workflow_run_external_id (str): The ID of the workflow run in the engine.
        """
        pass

    @abstractmethod
    async def get_task_run_logs(self, task_run_external_id: str) -> list[schemas.LogLine]:
        """
        Gets the parsed, structured logs of a task run from the engine.

        How the engine's raw log format is fetched and parsed is an
        implementation detail of the concrete adapter.

        Args:
            task_run_external_id (str): The ID of the task run in the engine.
        Returns:
            list[LogLine]: Parsed and normalized log lines.
        """
        pass

    @abstractmethod
    async def clean_workflow_run_data(self, workflow_run_external_id: str, project_id: str) -> None:
        """
        Delete all on-disk data associated with a workflow run.

        A run's data may live in more than one store (e.g. the engine's local
        scheduler/pkl folder *and* a project-scoped data volume reachable only
        from inside the project namespace). Implementations must remove every
        store. `project_id` identifies the project whose runtime/volume holds
        the data.

        Must be idempotent: a no-op if the data has already been removed.
        Raises on any other failure.

        Args:
            workflow_run_external_id (str): The external ID of the workflow run.
            project_id (str): The project that owns the run's data.
        """
        pass

    @abstractmethod
    async def is_workflow_run_data_clean(self, workflow_run_external_id: str, project_id: str) -> bool:
        """
        Verify that the workflow run's data has been removed (or is empty)
        in every store the run writes to.

        Args:
            workflow_run_external_id (str): The external ID of the workflow run.
            project_id (str): The project that owns the run's data.

        Returns:
            bool: True if no data remains, False otherwise.
        """
        pass
