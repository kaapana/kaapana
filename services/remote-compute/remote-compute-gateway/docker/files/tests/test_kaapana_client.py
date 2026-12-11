import hashlib

import pytest
from conftest import IMAGE, TOKEN, refresh

remote_runner = pytest.importorskip("task_api.runners.RemoteRunner")
from remote_compute_contract import KaapanaContext  # noqa: E402
from task_api.processing_container import pc_models, task_models  # noqa: E402
from task_api.runners.ChannelStore import LocalChannelStore  # noqa: E402

CONTEXT = KaapanaContext(workflow_run_id="run-1", dag_id="remote-hello-demo", task_id="checksum")


@pytest.fixture
def runner(tmp_path, client, monkeypatch):
    runner = remote_runner.RemoteRunner
    token_file = tmp_path / "client.token"
    token_file.write_text(TOKEN)
    backends = tmp_path / "backends.yaml"
    backends.write_text(
        f"backends:\n  fake:\n    url: http://testserver\n    token_file: {token_file}\n    allow_insecure_http: true\n"
    )
    monkeypatch.setattr(runner, "backends_file", backends)
    monkeypatch.setattr(runner, "transport", client._transport)
    return runner


def test_kaapana_runner_against_the_real_gateway(tmp_path, client, runner):
    data = tmp_path / "workflow" / "produce" / "data"
    data.mkdir(parents=True)
    (data / "synthetic-000.bin").write_bytes(b"\x00" * 64)
    result = tmp_path / "workflow" / "checksum" / "result"
    result.mkdir(parents=True)
    template = pc_models.TaskTemplate(
        identifier="checksum",
        description="Hash every input file",
        command=["python3", "-u", "checksum.py"],
        inputs=[pc_models.IOMount(name="data", mounted_path="/home/checksum/data")],
        outputs=[pc_models.IOMount(name="result", mounted_path="/home/checksum/result")],
        env=[pc_models.TaskTemplateEnv(name="HASH_ALGO", value="sha256")],
    )
    task = task_models.Task(
        name="remote-hello-demo-run-1-checksum",
        image=IMAGE,
        taskTemplate=template,
        inputs=[task_models.IOVolume(name="data", volume_source=task_models.HostPathVolume(host_path=str(data)))],
        outputs=[task_models.IOVolume(name="result", volume_source=task_models.HostPathVolume(host_path=str(result)))],
        config=task_models.RemoteExecutionConfig(backend_id="fake"),
    )

    task_run = runner.run(task, CONTEXT, LocalChannelStore(), task.name)
    for _ in range(5):
        refresh(client)
        if runner.status(task_run).state.is_terminal:
            break
    manifest = runner.fetch_outputs(task_run, LocalChannelStore())
    runner.cleanup(task_run)

    assert manifest.state.value == "SUCCEEDED"
    assert "data/synthetic-000.bin" in (result / "checksums.txt").read_text()
    assert (result.parent / "remote_manifest.json").is_file()


def test_task_without_channels(client, runner):
    template = pc_models.TaskTemplate(
        identifier="hello",
        description="Only writes to its log",
        command=["python3", "-u", "hello.py"],
        inputs=[],
        outputs=[],
        env=[pc_models.TaskTemplateEnv(name="SLEEP_SECONDS", value="1")],
    )
    task = task_models.Task(
        name="remote-hello-demo-run-1-hello",
        image=IMAGE,
        taskTemplate=template,
        inputs=[],
        outputs=[],
        config=task_models.RemoteExecutionConfig(backend_id="fake"),
    )

    task_run = runner.run(task, CONTEXT, LocalChannelStore(), task.name)
    for _ in range(5):
        refresh(client)
        if runner.status(task_run).state.is_terminal:
            break
    manifest = runner.fetch_outputs(task_run, LocalChannelStore())
    runner.cleanup(task_run)

    assert manifest.state.value == "SUCCEEDED"
    assert manifest.outputs == []


def test_kaapana_runner_through_lsf_over_ssh(tmp_path, monkeypatch):
    import time

    from app.main import create_app
    from app.providers.lsf import LsfProvider
    from app.providers.ssh import SshTransport
    from conftest import SSH_CONFIG, LoopbackSsh, make_config, make_fake_lsf
    from fastapi.testclient import TestClient

    lsf = make_fake_lsf(tmp_path / "cluster")
    config = make_config(tmp_path, backend_id="lsf", provider={"type": "lsf", "lsf": lsf.model_dump()})
    provider = LsfProvider(config.provider.lsf, runner=LoopbackSsh(), ssh=SshTransport(SSH_CONFIG))
    client = TestClient(create_app(config=config, provider=provider))

    runner = remote_runner.RemoteRunner
    token_file = tmp_path / "client.token"
    token_file.write_text(TOKEN)
    backends = tmp_path / "backends.yaml"
    backends.write_text(
        f"backends:\n  lsf:\n    url: http://testserver\n    token_file: {token_file}\n    allow_insecure_http: true\n"
    )
    monkeypatch.setattr(runner, "backends_file", backends)
    monkeypatch.setattr(runner, "transport", client._transport)

    data = tmp_path / "workflow" / "produce" / "data"
    (data / "nested").mkdir(parents=True)
    (data / "synthetic-000.bin").write_bytes(b"\x00" * 64)
    (data / "nested" / "synthetic-001.bin").write_bytes(b"\x01" * 4096)
    result = tmp_path / "workflow" / "checksum" / "result"
    result.mkdir(parents=True)
    template = pc_models.TaskTemplate(
        identifier="checksum",
        description="Hash every input file",
        command=[
            "sh",
            "-c",
            "cd /home/checksum/data && find . -type f | sort | xargs sha256sum > /home/checksum/result/checksums.txt"
            ' && echo "hashed with $HASH_ALGO"',
        ],
        inputs=[pc_models.IOMount(name="data", mounted_path="/home/checksum/data")],
        outputs=[pc_models.IOMount(name="result", mounted_path="/home/checksum/result")],
        env=[pc_models.TaskTemplateEnv(name="HASH_ALGO", value="sha256")],
    )
    task = task_models.Task(
        name="remote-hello-demo-run-1-checksum",
        image=IMAGE,
        taskTemplate=template,
        inputs=[task_models.IOVolume(name="data", volume_source=task_models.HostPathVolume(host_path=str(data)))],
        outputs=[task_models.IOVolume(name="result", volume_source=task_models.HostPathVolume(host_path=str(result)))],
        config=task_models.RemoteExecutionConfig(backend_id="lsf"),
    )

    task_run = runner.run(task, CONTEXT, LocalChannelStore(), task.name)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        refresh(client)
        if runner.status(task_run).state.is_terminal:
            break
        time.sleep(0.2)
    manifest = runner.fetch_outputs(task_run, LocalChannelStore())
    runner.cleanup(task_run)

    assert manifest.state.value == "SUCCEEDED"
    lines = (result / "checksums.txt").read_text().splitlines()
    assert [line.split("  ")[1] for line in lines] == ["./nested/synthetic-001.bin", "./synthetic-000.bin"]
    assert lines[1].startswith(hashlib.sha256(b"\x00" * 64).hexdigest())
    assert list((tmp_path / "cluster" / "jobs").iterdir()) == []
