import io
import tarfile

import pytest
from kubernetes import client as k8sclient
from remote_compute_contract import JobState
from task_api.processing_container import pc_models, task_models
from task_api.runners.ChannelStore import ProjectRuntimeChannelStore

from .fake_project_runtime import FakeProjectRuntime
from .test_remote_runner import CONTEXT, IMAGE, RUN_CONTEXT, make_template

CLAIM = "workflow-data-pv-claim"


def pvc_volume(name, sub_path):
    return task_models.IOVolume(
        name=name,
        sub_path=sub_path,
        volume_source=k8sclient.V1Volume(
            name="workflow-data",
            persistent_volume_claim=k8sclient.V1PersistentVolumeClaimVolumeSource(claim_name=CLAIM),
        ),
    )


@pytest.fixture
def project(tmp_path):
    """
    The workflow-data volume of the project namespace, which only project-runtime can open.
    """
    project = tmp_path / "project-volume"
    (project / "run-1/produce/data/sub").mkdir(parents=True)
    (project / "run-1/produce/data/a.txt").write_text("alpha")
    (project / "run-1/produce/data/sub/b.txt").write_text("beta")
    return project


@pytest.fixture
def store(project):
    return ProjectRuntimeChannelStore("kaapana-project-admin", transport=FakeProjectRuntime(project).transport)


@pytest.fixture
def task():
    env = [pc_models.BaseEnv(name=k, value=v) for k, v in RUN_CONTEXT.items()]
    return task_models.Task(
        name="run-1-checksum",
        image=IMAGE,
        taskTemplate=make_template(),
        inputs=[pvc_volume("data", "run-1/produce/data")],
        outputs=[pvc_volume("result", "run-1/checksum/result")],
        env=env,
        config=task_models.RemoteExecutionConfig(backend_id="fake"),
    )


def staged_files(gateway, staging_id, channel):
    with tarfile.open(fileobj=io.BytesIO(gateway.stagings[staging_id][channel])) as tar:
        return sorted(m.name for m in tar.getmembers() if m.isfile())


def test_inputs_come_from_the_project_volume(runner, gateway, store, task):
    task_run = runner.run(task, CONTEXT, store, "run-1-checksum")
    assert staged_files(gateway, task_run.staging_id, "data") == ["a.txt", "sub/b.txt"]


def test_outputs_land_in_the_project_volume(runner, gateway, project, store, task):
    task_run = runner.run(task, CONTEXT, store, "run-1-checksum")
    for _ in range(5):
        if runner.status(task_run).state.is_terminal:
            break

    manifest = runner.fetch_outputs(task_run, store)

    checksums = (project / "run-1/checksum/result/checksums.txt").read_text()
    assert "data/a.txt" in checksums and "data/sub/b.txt" in checksums
    assert (project / "run-1/checksum/remote_manifest.json").read_text() == manifest.model_dump_json(indent=2)


def test_followed_job_finishes_with_outputs_in_the_project_volume(runner, gateway, project, store, task):
    task_run = runner.run(task, CONTEXT, store, "run-1-checksum")

    runner.logs(task_run, follow=True, startup_timeout=60, log_timeout=60)
    manifest = runner.fetch_outputs(task_run, store)

    assert manifest.state == JobState.SUCCEEDED
    assert (project / "run-1/checksum/result/checksums.txt").is_file()
