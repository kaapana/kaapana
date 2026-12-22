import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, List, Optional

from app import crud, models, schemas
from app.adapters import WorkflowEngineAdapter, get_workflow_engine
from app.api.v1.services.errors import (
    ConflictError,
    DependencyError,
    InternalError,
    NotFoundError,
    ValidationError,
)
from app.api.v1.services.utils import run_in_background_with_retries
from app.dependencies import get_async_db
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


def _workflow_run_to_schema(db_run: models.WorkflowRun) -> schemas.WorkflowRun:
    """Map `WorkflowRun` row into the `WorkflowRun` response schema."""
    rev = db_run.workflow_revision
    workflow_ref = schemas.WorkflowRef(id=rev.workflow_id, title=rev.workflow.title, increment=rev.increment)
    task_runs = [
        schemas.TaskRun(
            id=tr.id,
            workflow_run_id=db_run.id,
            external_id=tr.external_id,
            lifecycle_status=tr.lifecycle_status,
            task_id=tr.task_id,
            task_title=tr.task.title if tr.task else "",
        )
        for tr in (db_run.task_runs or [])
    ]
    return schemas.WorkflowRun(
        id=db_run.id,
        workflow=workflow_ref,
        labels=[schemas.Label(key=label.key, value=label.value) for label in (db_run.labels or [])],
        workflow_parameters=db_run.workflow_parameters or [],
        external_id=db_run.external_id,
        created_at=db_run.created_at,
        updated_at=db_run.updated_at,
        lifecycle_status=db_run.lifecycle_status,
        cleanup_policy=db_run.cleanup_policy,
        cleanup_status=db_run.cleanup_status,
        cleaned_at=db_run.cleaned_at,
        task_runs=task_runs,
    )


TERMINAL_STATES = {
    schemas.WorkflowRunStatus.COMPLETED,
    schemas.WorkflowRunStatus.ERROR,
    schemas.WorkflowRunStatus.CANCELED,
}

RETRYABLE_STATES = {
    schemas.WorkflowRunStatus.ERROR,
    schemas.WorkflowRunStatus.CANCELED,
}

RUN_LOCK_TIMEOUT = "30s"
LOCK_NOT_AVAILABLE = "55P03"


async def _lock_run(db: AsyncSession, workflow_run_id: int) -> models.WorkflowRun:
    """Load a workflow run and lock it until the caller commits.

    Raises NotFoundError if the run does not exist, and ConflictError if
    another request holds the lock for longer than RUN_LOCK_TIMEOUT.
    """
    try:
        db_run = await crud.lock_workflow_run(db, workflow_run_id, RUN_LOCK_TIMEOUT)
    except DBAPIError as e:
        await db.rollback()
        if getattr(e.orig, "sqlstate", None) == LOCK_NOT_AVAILABLE:
            raise ConflictError("Another request is changing this workflow run. Try again in a moment.") from e
        raise
    if db_run is None:
        raise NotFoundError("Workflow run not found")
    return db_run


async def _reload_run(db: AsyncSession, workflow_run_id: int) -> models.WorkflowRun:
    """Read a workflow run again after a write. Raises NotFoundError if it was deleted meanwhile."""
    db_run = await crud.get_workflow_run(db, filters={"id": workflow_run_id})
    if db_run is None:
        raise NotFoundError("Workflow run not found")
    return db_run


def _require_external_id(db_run: models.WorkflowRun) -> str:
    """Return the engine ID of a run that left CREATED. Raises InternalError if it is missing."""
    if db_run.external_id is None:
        raise InternalError(
            f"Workflow run {db_run.id} is {db_run.lifecycle_status.value} but has no run in the workflow engine."
        )
    return db_run.external_id


def _should_clean(policy: schemas.CleanupPolicy, status: schemas.WorkflowRunStatus) -> bool:
    """Decide whether a workflow run in `status` is eligible for cleanup under `policy`."""
    if policy == schemas.CleanupPolicy.NEVER:
        return False
    if policy == schemas.CleanupPolicy.ALWAYS:
        return status in TERMINAL_STATES
    # ON_SUCCESS
    return status == schemas.WorkflowRunStatus.COMPLETED


def _project_id_from_run(run: models.WorkflowRun) -> Optional[str]:
    """Read the immutable project_id label pinned to the run at creation time.

    Cleanup needs it to locate the project's data volume (the actual run data
    lives in a project-namespace PVC, reachable only via that project's
    runtime). Returns None if the label is absent — cleanup is then impossible.
    """
    for label in run.labels or []:
        if label.key == crud.PROJECT_ID_LABEL_KEY:
            return label.value
    return None


async def _apply_engine_status(
    db: AsyncSession,
    run: models.WorkflowRun,
    new_status: schemas.WorkflowRunStatus,
) -> None:
    """Persist a lifecycle_status transition and, if policy says so, claim
    cleanup atomically with the same commit.

    Both writes land in one transaction — there is no window in which a run
    is terminal but cleanup_status=NOT_REQUIRED with cleanup undispatched
    (the periodic sync skips terminal runs, so a partial write would
    strand the run).
    """
    if new_status in TERMINAL_STATES and _should_clean(run.cleanup_policy, new_status):
        claimed = await crud.transition_lifecycle_and_claim_cleanup(db, run.id, new_status)
        # The raw UPDATE bypasses the ORM identity map — refresh the in-memory
        # object so callers reading `run.lifecycle_status` / `run.cleanup_status`
        # don't see stale values.
        await db.refresh(run)
        if claimed:
            asyncio.create_task(_run_cleanup(run.id))
        return

    await crud.update_workflow_run(
        db=db,
        run_id=run.id,
        workflow_run_update=schemas.WorkflowRunUpdate(lifecycle_status=new_status),
    )


async def _run_cleanup(workflow_run_id: int) -> None:
    """Execute the cleanup for a single workflow run.

    Runs in its own AsyncSession (cleanup may be slow; we don't want to hold
    the calling session). All failure modes flip cleanup_status to FAILED;
    we never let an exception escape into the asyncio task background.
    """
    try:
        async for db in get_async_db():
            run = await crud.get_workflow_run(db, filters={"id": workflow_run_id})
            if run is None:
                logger.error(f"_run_cleanup: workflow run {workflow_run_id} not found")
                return

            # External_id may be None if the run never reached the engine
            # (e.g. submission failure). In that case there's literally
            # nothing to delete — mark CLEANED and exit.
            if run.external_id is None:
                await crud.update_workflow_run_cleanup_state(
                    db,
                    run_id=workflow_run_id,
                    status=schemas.CleanupStatus.CLEANED,
                    cleaned_at=datetime.now(timezone.utc),
                )
                return

            # Cleanup must reach the project's data volume; resolve the project
            # from the immutable label pinned at creation. No label => we cannot
            # locate the data and must not guess: mark FAILED and stop.
            project_id = _project_id_from_run(run)
            if project_id is None:
                logger.error(
                    f"_run_cleanup: workflow run {workflow_run_id} has no "
                    f"'{crud.PROJECT_ID_LABEL_KEY}' label; cannot resolve its "
                    f"project data volume. Marking cleanup FAILED."
                )
                await crud.update_workflow_run_cleanup_state(db, workflow_run_id, schemas.CleanupStatus.FAILED)
                return

            await crud.update_workflow_run_cleanup_state(db, workflow_run_id, schemas.CleanupStatus.RUNNING)
            engine = get_workflow_engine(run.workflow_revision.workflow.workflow_engine)
            try:
                await engine.clean_workflow_run_data(run.external_id, project_id)
                verified = await engine.is_workflow_run_data_clean(run.external_id, project_id)
                if not verified:
                    raise RuntimeError(f"Cleanup verification failed for run {workflow_run_id}")
                await crud.update_workflow_run_cleanup_state(
                    db,
                    workflow_run_id,
                    schemas.CleanupStatus.CLEANED,
                    cleaned_at=datetime.now(timezone.utc),
                )
                logger.info(f"Workflow run {workflow_run_id} cleaned successfully.")
            except Exception:
                logger.exception(f"Cleanup failed for workflow run {workflow_run_id}")
                await crud.update_workflow_run_cleanup_state(db, workflow_run_id, schemas.CleanupStatus.FAILED)
            return
    except Exception:
        logger.exception(f"Unexpected error while opening session for cleanup of run {workflow_run_id}")


async def require_run_in_project(db: AsyncSession, workflow_run_id: int, project_id: str) -> None:
    """Raise NotFoundError if the run does not exist or belongs to another project."""
    if not await crud.workflow_run_belongs_to_project(db, workflow_run_id, project_id):
        raise NotFoundError("Workflow run not found")


async def get_workflow_runs(
    db: AsyncSession,
    project_id: str,
    workflow_id: Optional[uuid.UUID],
    workflow_increment: Optional[int],
    lifecycle_status: Optional[str] = None,
    cleanup_status: Optional[str] = None,
) -> List[schemas.WorkflowRun]:
    """List the workflow runs of a project, optionally filtered by source workflow id and/or revision increment."""
    filters: dict[str, Any] = {}
    if workflow_id:
        filters["workflow_revision.workflow_id"] = workflow_id
    if workflow_increment:
        filters["workflow_revision.increment"] = workflow_increment
    if lifecycle_status:
        filters["lifecycle_status"] = schemas.WorkflowRunStatus[lifecycle_status]
    if cleanup_status:
        filters["cleanup_status"] = schemas.CleanupStatus(cleanup_status)

    db_runs: List[models.WorkflowRun] = await crud.get_workflow_runs(db, project_id, filters=filters)
    if not db_runs:
        logger.warning(f"No workflow runs found for {filters=}")
        return []

    res: List[models.WorkflowRun] = []
    for db_run in db_runs:
        if db_run.lifecycle_status in [
            schemas.WorkflowRunStatus.COMPLETED,
            schemas.WorkflowRunStatus.ERROR,
            schemas.WorkflowRunStatus.CANCELED,
            schemas.WorkflowRunStatus.CREATED,
        ]:
            res.append(db_run)
            continue

        external_id = _require_external_id(db_run)

        engine = get_workflow_engine(db_run.workflow_revision.workflow.workflow_engine)
        status = await engine.get_workflow_run_status(external_id)
        if status != db_run.lifecycle_status:
            await _apply_engine_status(db, db_run, status)

        task_run_updates = await engine.get_workflow_run_task_runs(external_id)
        for t in task_run_updates:
            asyncio.create_task(
                run_in_background_with_retries(
                    crud.create_or_update_task_run,
                    db=None,
                    task_run_update=t,
                    workflow_run_id=db_run.id,
                )
            )
        res.append(db_run)
    return [_workflow_run_to_schema(r) for r in res]


async def create_workflow_run(
    db: AsyncSession,
    workflow_run: schemas.WorkflowRunCreate,
    project_id: str,
) -> schemas.WorkflowRun:
    """
    Create a workflow run for a specific revision and submit it to the engine in the background.
    Resolves the `(workflow_id, increment)` reference on the incoming `WorkflowRunCreate` to the matching `WorkflowRevision`.
    """
    logger.debug(f"Creating workflow run for {workflow_run=}")

    # Pin the run to its project via an immutable label. Authoritative: drop any
    # client-supplied value and set it from the request's project_id. Cleanup
    # later reads this label to locate the project's data volume.
    workflow_run.labels = [label for label in (workflow_run.labels or []) if label.key != crud.PROJECT_ID_LABEL_KEY]
    workflow_run.labels.append(schemas.Label(key=crud.PROJECT_ID_LABEL_KEY, value=project_id))

    db_revision = await crud.get_workflow_revision(
        db,
        workflow_id=workflow_run.workflow.id,
        increment=workflow_run.workflow.increment,
    )
    if not db_revision or db_revision.workflow.removed:
        logger.error(f"Workflow revision of {workflow_run=} not found")
        raise NotFoundError("Workflow revision not found")

    db_workflow_run = await crud.create_workflow_run(db, workflow_run, db_revision.id)
    if not db_workflow_run:
        logger.error(f"Failed to create workflow run for {workflow_run=}")
        raise InternalError("Failed to create workflow run")

    # eager-reload to ensure the workflow_revision relationship is loaded for serialization
    await db.refresh(db_workflow_run, attribute_names=["workflow_revision"])

    engine = get_workflow_engine(db_revision.workflow.workflow_engine)
    asyncio.create_task(
        run_in_background_with_retries(
            _submit_workflow_run_to_engine,
            db=db,
            workflow_run=_workflow_run_to_schema(db_workflow_run),
            workflow_engine=engine,
            project_id=project_id,
        )
    )

    return _workflow_run_to_schema(db_workflow_run)


async def get_workflow_run_by_id(db: AsyncSession, workflow_run_id: int) -> schemas.WorkflowRun:
    """
    Get a single workflow run by id.
    For non-terminal runs, sync lifecycle status from the engine first so the returned schema reflects current state.
    """
    db_run = await crud.get_workflow_run(db, filters={"id": workflow_run_id})
    if not db_run:
        logger.error(f"No workflow runs found by id {workflow_run_id}")
        raise NotFoundError("Workflow run not found")

    # if a run is in a terminal state, no need to sync with engine, as well as if it was just created and not yet recognized by engine
    if db_run.lifecycle_status in [
        schemas.WorkflowRunStatus.COMPLETED,
        schemas.WorkflowRunStatus.ERROR,
        schemas.WorkflowRunStatus.CANCELED,
        schemas.WorkflowRunStatus.CREATED,
    ]:
        return _workflow_run_to_schema(db_run)

    external_id = _require_external_id(db_run)

    engine = get_workflow_engine(db_run.workflow_revision.workflow.workflow_engine)
    status = await engine.get_workflow_run_status(external_id)
    if status != db_run.lifecycle_status:
        await _apply_engine_status(db, db_run, status)
        db_run = await _reload_run(db, workflow_run_id)
    return _workflow_run_to_schema(db_run)


async def cancel_workflow_run(db: AsyncSession, workflow_run_id: int) -> schemas.WorkflowRun:
    """
    Cancel a workflow run and persist the CANCELED state.
    A run still in CREATED has not reached the engine; it is canceled in the
    database only, and the background submission skips it. A cancel during
    the submission waits for it and then cancels the run in the engine.
    Raises ConflictError if the run is already finished.
    """
    db_run = await _lock_run(db, workflow_run_id)

    if db_run.lifecycle_status in TERMINAL_STATES:
        raise ConflictError(f"Only active workflow runs can be canceled. This run is {db_run.lifecycle_status.value}.")

    if db_run.lifecycle_status == schemas.WorkflowRunStatus.CREATED:
        db_run.lifecycle_status = schemas.WorkflowRunStatus.CANCELED
        await db.commit()
        return _workflow_run_to_schema(db_run)

    external_id = _require_external_id(db_run)
    engine = get_workflow_engine(db_run.workflow_revision.workflow.workflow_engine)
    canceled = await engine.cancel_workflow_run(external_id)
    if not canceled:
        logger.error(f"Failed to cancel workflow run in engine {workflow_run_id}")
        raise InternalError("Failed to cancel workflow run in engine")
    await _apply_engine_status(db, db_run, schemas.WorkflowRunStatus.CANCELED)
    return _workflow_run_to_schema(await _reload_run(db, workflow_run_id))


async def retry_workflow_run(db: AsyncSession, workflow_run_id: int) -> schemas.WorkflowRun:
    """
    Retry a failed or canceled workflow run in the engine and persist the new lifecycle status.
    The engine re-runs only the tasks that did not complete, so the run's data must still exist.
    Raises ConflictError for every other state, for a run that never reached the engine,
    and for a run whose data was cleaned or is being cleaned.
    """
    db_run = await _lock_run(db, workflow_run_id)

    if db_run.lifecycle_status not in RETRYABLE_STATES:
        raise ConflictError(
            f"Only failed or canceled workflow runs can be retried. This run is {db_run.lifecycle_status.value}."
        )
    if db_run.external_id is None:
        raise ConflictError("This workflow run was canceled before it started, so there is nothing to retry.")
    if db_run.cleanup_status in {
        schemas.CleanupStatus.PENDING,
        schemas.CleanupStatus.RUNNING,
        schemas.CleanupStatus.CLEANED,
    }:
        raise ConflictError("The data of this workflow run was cleaned or is being cleaned, so it cannot be retried.")

    engine = get_workflow_engine(db_run.workflow_revision.workflow.workflow_engine)
    new_run_status = await engine.retry_workflow_run(db_run.external_id)
    updated_run = await crud.update_workflow_run(
        db,
        run_id=workflow_run_id,
        workflow_run_update=schemas.WorkflowRunUpdate(
            lifecycle_status=new_run_status,
            external_id=db_run.external_id,
        ),
    )
    await db.refresh(updated_run, attribute_names=["workflow_revision", "task_runs", "labels"])
    return _workflow_run_to_schema(updated_run)


async def get_workflow_run_task_runs(
    db: AsyncSession,
    workflow_run_id: int,
    task_title: Optional[str],
) -> List[schemas.TaskRun]:
    """
    List the task runs of a workflow run, optionally filtered by task title.
    For non-terminal runs, syncs task run state from the engine first so the returned list reflects the current state.
    """
    db_run = await crud.get_workflow_run(db, filters={"id": workflow_run_id})
    if not db_run:
        logger.error(f"No workflow run found for id {workflow_run_id}")
        raise NotFoundError("Workflow run not found")

    # get task runs from the engine adapter if the workflow run is not in a terminal state
    if db_run.lifecycle_status not in [
        schemas.WorkflowRunStatus.COMPLETED,
        schemas.WorkflowRunStatus.ERROR,
        schemas.WorkflowRunStatus.CANCELED,
        schemas.WorkflowRunStatus.CREATED,
    ]:
        external_id = _require_external_id(db_run)
        engine = get_workflow_engine(db_run.workflow_revision.workflow.workflow_engine)
        task_run_updates = await engine.get_workflow_run_task_runs(external_id)
        logger.info(f"Got {len(task_run_updates)} task runs from the engine")

        for t in task_run_updates:
            await crud.create_or_update_task_run(db, t, workflow_run_id)

    filters: dict[str, Any] = {"workflow_run_id": workflow_run_id}
    if task_title:
        filters["task.title"] = task_title

    # get task runs
    db_task_runs = await crud.get_task_runs(db, filters=filters)
    if not db_task_runs:
        logger.error(f"No task runs found for {workflow_run_id=} and {task_title=}")
        raise NotFoundError("No task runs found")

    return [
        schemas.TaskRun(
            id=tr.id,
            workflow_run_id=workflow_run_id,
            external_id=tr.external_id,
            lifecycle_status=tr.lifecycle_status,
            task_id=tr.task_id,
            task_title=tr.task.title,
        )
        for tr in db_task_runs
    ]


async def get_task_run(db: AsyncSession, workflow_run_id: int, task_run_id: int) -> schemas.TaskRun:
    """
    Get a single task run scoped to a workflow run.
    """
    task_run = await crud.get_task_run(db, filters={"id": task_run_id, "workflow_run_id": workflow_run_id})
    if not task_run:
        logger.error(f"Task run not found for {workflow_run_id=} and {task_run_id=}")
        raise NotFoundError("Task run not found")
    return schemas.TaskRun(
        id=task_run.id,
        workflow_run_id=workflow_run_id,
        external_id=task_run.external_id,
        lifecycle_status=task_run.lifecycle_status,
        task_id=task_run.task_id,
        task_title=task_run.task.title,
    )


async def get_task_run_log_lines(db: AsyncSession, workflow_run_id: int, task_run_id: int) -> list[schemas.LogLine]:
    """
    Fetches and parses the logs of a task run into structured LogLine objects.
    The raw log is retrieved from the engine adapter and parsed by the same adapter.
    Args:
        db (AsyncSession): Database session
        workflow_run_id (int): ID of the workflow run
        task_run_id (int): ID of the task run
    Returns:
        list[LogLine]: Parsed log lines with time, severity, message, and metadata
    Raises:
        NotFoundError: If the task run is not found
    """
    task_run = await crud.get_task_run(db, filters={"id": task_run_id, "workflow_run_id": workflow_run_id})
    if not task_run:
        raise NotFoundError("Task run not found")

    engine = get_workflow_engine(task_run.workflow_run.workflow_revision.workflow.workflow_engine)
    return await engine.get_task_run_logs(task_run.external_id)


async def _submit_workflow_run_to_engine(
    db: AsyncSession,
    workflow_run: schemas.WorkflowRun,
    workflow_engine: WorkflowEngineAdapter,
    project_id: str,
) -> None:
    """Background task that submits a created workflow run to the engine and persists the engine-assigned `external_id` + initial lifecycle status.

    Skips runs that were canceled before submission. The run stays locked
    until the engine run is stored, so a cancel waits for the submission.
    """
    db_run = await crud.lock_workflow_run(db, workflow_run.id, RUN_LOCK_TIMEOUT)
    if db_run is None or db_run.lifecycle_status != schemas.WorkflowRunStatus.CREATED:
        logger.info(f"WorkflowRun {workflow_run.id} is no longer CREATED; not submitting it to the engine.")
        await db.rollback()
        return

    wf_run_update = await workflow_engine.submit_workflow_run(workflow_run, project_id=project_id)
    logger.info(f"Submitted WorkflowRun {workflow_run.id} to engine, received update: {wf_run_update}")
    if wf_run_update.external_id is None:
        logger.error(f"Workflow engine did not return an external_id for workflow run {workflow_run.id}")
        raise InternalError("Workflow engine did not return an external_id")
    await crud.update_workflow_run(db, workflow_run.id, wf_run_update)


async def _sync_single_workflow_run(db: AsyncSession, run: models.WorkflowRun) -> None:
    """
    Pull the latest lifecycle status and task-run states for one run from the engine and persist them.
    Skips runs in terminal/CREATED states.
    """
    if run.lifecycle_status in [
        schemas.WorkflowRunStatus.COMPLETED,
        schemas.WorkflowRunStatus.ERROR,
        schemas.WorkflowRunStatus.CANCELED,
        schemas.WorkflowRunStatus.CREATED,
    ]:
        logger.debug(f"Skipping sync for terminal or CREATED run {run.id}")
        return

    external_id = _require_external_id(run)

    try:
        engine = get_workflow_engine(run.workflow_revision.workflow.workflow_engine)
        # update workflow run status
        status = await engine.get_workflow_run_status(external_id)
        if status != run.lifecycle_status:
            logger.info(f"Syncing Run {run.id}: {run.lifecycle_status} -> {status}")
            await _apply_engine_status(db, run, status)

        # update task runs in the background
        task_run_updates = await engine.get_workflow_run_task_runs(external_id)
        for t in task_run_updates:
            # await here to ensure DB integrity during the sync job
            await crud.create_or_update_task_run(
                db=db,
                task_run_update=t,
                workflow_run_id=run.id,
            )
    except Exception as e:
        logger.error(f"Error syncing workflow run {run.id}: {e}")
        raise InternalError(f"Error syncing workflow run {run.id}: {e}")


async def trigger_cleanup(db: AsyncSession, workflow_run_id: int) -> schemas.WorkflowRun:
    """Manually trigger cleanup for a workflow run, regardless of policy.

    Idempotency / concurrency:
      - already CLEANED → no-op, return current state (caller renders 200).
      - currently PENDING or RUNNING → raise ConflictError (caller renders 409).
      - NOT_REQUIRED → claim and dispatch.
      - FAILED → claim from FAILED and re-dispatch.
      - The run is locked while it is checked and claimed, so a parallel
        retry or delete cannot change it in between.

    Lifecycle precondition: the run must be in a terminal state OR have a
    null external_id (nothing to clean). Cleaning a still-running run is
    rejected to avoid yanking data out from under the engine.
    """
    db_run = await _lock_run(db, workflow_run_id)

    if db_run.cleanup_status == schemas.CleanupStatus.CLEANED:
        return _workflow_run_to_schema(db_run)
    if db_run.cleanup_status in {
        schemas.CleanupStatus.PENDING,
        schemas.CleanupStatus.RUNNING,
    }:
        raise ConflictError(f"Cleanup already in progress (status={db_run.cleanup_status.value})")

    if db_run.external_id is not None and db_run.lifecycle_status not in TERMINAL_STATES:
        raise ValidationError("Cannot clean a workflow run that is not in a terminal state")

    claimed = await crud.claim_workflow_run_for_cleanup(
        db,
        run_id=workflow_run_id,
        allowed_from=[
            schemas.CleanupStatus.NOT_REQUIRED,
            schemas.CleanupStatus.FAILED,
        ],
    )
    if not claimed:
        # lost the race to another caller; surface as conflict
        raise ConflictError("Cleanup already in progress")

    asyncio.create_task(_run_cleanup(workflow_run_id))

    # Re-read to return the up-to-date row (now PENDING).
    return _workflow_run_to_schema(await _reload_run(db, workflow_run_id))


async def delete_workflow_run(db: AsyncSession, workflow_run_id: int) -> None:
    """
    Permanently delete a finished workflow run: its data, its engine run and its records.

    Raises ConflictError while the run is active or its data is being cleaned.
    The records are removed only after the data and the engine run are gone,
    so a failure leaves a run that can be deleted again. The run stays locked
    until it is deleted, so a parallel cancel, retry or clean waits and then
    finds no run.
    """
    db_run = await _lock_run(db, workflow_run_id)

    if db_run.lifecycle_status not in TERMINAL_STATES:
        raise ConflictError("Only finished workflow runs can be deleted. Cancel the run first.")
    if db_run.cleanup_status in {
        schemas.CleanupStatus.PENDING,
        schemas.CleanupStatus.RUNNING,
    }:
        raise ConflictError("The data of this workflow run is being cleaned. Delete it once the cleanup has finished.")

    if db_run.external_id is not None:
        engine = get_workflow_engine(db_run.workflow_revision.workflow.workflow_engine)
        if db_run.cleanup_status != schemas.CleanupStatus.CLEANED:
            project_id = _project_id_from_run(db_run)
            if project_id is None:
                raise ConflictError(
                    "The data of this workflow run cannot be located because it has no project label. "
                    "It was not deleted."
                )
            try:
                await engine.clean_workflow_run_data(db_run.external_id, project_id)
            except Exception as e:
                logger.exception(f"Deleting the data of workflow run {workflow_run_id} failed")
                raise DependencyError(f"The data of this workflow run could not be deleted: {e}") from e
        try:
            await engine.delete_workflow_run(db_run.external_id)
        except Exception as e:
            logger.exception(f"Deleting workflow run {workflow_run_id} in the engine failed")
            raise DependencyError(f"The workflow run could not be deleted in the workflow engine: {e}") from e

    await crud.delete_workflow_run(db, workflow_run_id)


async def sync_active_runs(db: AsyncSession):
    """
    Periodic sweep over all non-terminal workflow runs.
    Pulls engine state for each and updates lifecycle/task-run rows.
    """
    logger.debug("Starting sync of active workflow runs...")
    active_runs = await crud.get_active_workflow_runs(db)
    if not active_runs:
        logger.debug("No active runs to sync.")
        return
    logger.info(f"Found {len(active_runs)} active runs. Syncing...")
    for run in active_runs:
        await _sync_single_workflow_run(db, run)
    logger.info("Sync of active workflow runs finished.")
