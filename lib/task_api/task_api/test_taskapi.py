import pytest
from task_api.processing_container import task_models
from task_api.processing_container import pc_models
from pathlib import Path
import os
from task_api.runners.DockerRunner import DockerRunner
from task_api.processing_container import common
import re
from types import SimpleNamespace
from urllib3.exceptions import ProtocolError

from conftest import LOCAL_REGISTRY, TASK_DIR, MODULE_PATH, k8s_cluster_available


def is_valid_pod_name(name: str) -> bool:
    pod_name_regex = re.compile(
        r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$"
    )
    """Check if a string is a valid Kubernetes pod name."""
    if not isinstance(name, str):
        return False
    if len(name) > 63:
        return False
    return pod_name_regex.match(name) is not None


@pytest.mark.skipif(
    condition=not (
        k8s_cluster_available()
        and os.getenv("REGISTRY_URL")
        and os.getenv("REGISTRY_USER")
        and os.getenv("REGISTRY_PASSWORD")
    ),
    reason="Kubernetes cluster not available",
)
@pytest.mark.parametrize(
    "input_name",
    [
        "validname",
        "valid-name-123",
        "evaluate-segmentations-250922070517319578-put-eval-metrics-to-",
        "a" * 63,
    ],
)
def test_pod_name(input_name):
    from task_api.runners.KubernetesRunner import generate_pod_name

    pod_name = generate_pod_name(input_name)
    assert is_valid_pod_name(pod_name), f"Invalid pod name: {pod_name}"


@pytest.mark.parametrize(
    "bad_name",
    [
        "InvalidUpper",
        "-startswithdash",
        "endswithdash-",
        "contains_underscore",
        "a" * 64,
    ],
)
def test_invalid_examples(bad_name):
    assert not is_valid_pod_name(bad_name)


def test_wait_for_task_status_polls_named_pod(monkeypatch):
    from kubernetes import config

    monkeypatch.setattr(config, "load_config", lambda: None)
    from task_api.runners import KubernetesRunner as runner

    phases = iter(["Pending", "Running"])
    calls = []

    def read_namespaced_pod(name, namespace):
        calls.append((name, namespace))
        return SimpleNamespace(status=SimpleNamespace(phase=next(phases)))

    # Only a GET of the named pod is offered: a list watch would fail here.
    monkeypatch.setattr(
        runner.KubernetesRunner,
        "api",
        SimpleNamespace(read_namespaced_pod=read_namespaced_pod),
    )
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    task_run = SimpleNamespace(id="task-pod", config=SimpleNamespace(namespace="default"))

    phase = runner.KubernetesRunner.wait_for_task_status(
        task_run, states=[runner.PodPhase.RUNNING], timeout=5
    )

    assert phase == runner.PodPhase.RUNNING
    assert calls == [("task-pod", "default")] * 2


class FakeKubernetes:
    """Serves one log stream after the other, on a clock that only moves when told to.

    A stream is a list of log chunks; a number in it lets that many seconds pass, an
    exception breaks the connection. The pod is in final_phase from pod_end on, by
    default once all streams are served.
    """

    START = 1000.0

    def __init__(
        self, monkeypatch, streams, final_phase="Succeeded", pod_end=None
    ):
        from kubernetes import config

        monkeypatch.setattr(config, "load_config", lambda: None)
        from task_api.runners import KubernetesRunner as runner

        self.now = self.START
        self.streams = list(streams)
        self.final_phase = final_phase
        self.pod_end = pod_end
        self.requests = []
        self.lines = []
        clock = SimpleNamespace(
            time=lambda: self.now, monotonic=lambda: self.now, sleep=self.sleep
        )
        monkeypatch.setattr(runner, "time", clock)
        monkeypatch.setattr(runner.KubernetesRunner, "api", self)
        self.logger = SimpleNamespace(
            debug=lambda _: None,
            info=self.lines.append,
            warning=lambda _: None,
            error=lambda _: None,
        )
        monkeypatch.setattr(runner.KubernetesRunner, "_logger", self.logger)
        self.runner = runner.KubernetesRunner
        self.task_run = SimpleNamespace(
            id="task-pod", config=SimpleNamespace(namespace="default")
        )

    def sleep(self, seconds):
        self.now += seconds

    def read_namespaced_pod(self, name, namespace):
        if self.pod_end is None:
            ended = not self.streams
        else:
            ended = self.now >= self.START + self.pod_end
        phase = self.final_phase if ended else "Running"
        return SimpleNamespace(status=SimpleNamespace(phase=phase))

    def read_namespaced_pod_log(self, **kwargs):
        from kubernetes import client

        self.requests.append((self.now, kwargs))
        if not self.streams:
            raise client.ApiException(status=404)
        return self._stream(self.streams.pop(0))

    def _stream(self, items):
        for item in items:
            if isinstance(item, Exception):
                raise item
            if isinstance(item, bytes):
                yield item
            else:
                self.sleep(item)


BROKEN = ProtocolError("Response ended prematurely")


@pytest.mark.parametrize("silence", [0, 600])
# The client returns a line without a line break only when the connection ends; the cut
# can be within a character.
@pytest.mark.parametrize("end", [b"50%|\xe2\x96", BROKEN])
def test_logs_reconnects_while_pod_is_running(monkeypatch, silence, end):
    first = [4 * 3600, b"epoch 1\n", silence, end]
    k8s = FakeKubernetes(monkeypatch, [first, [b"epoch 2\n", b"done\n"]])

    k8s.runner.logs(k8s.task_run, log_timeout=5 * 3600)

    lines = [line for line in k8s.lines if line in ("epoch 1", "epoch 2", "done")]
    assert lines == ["epoch 1", "epoch 2", "done"]
    (_, first_request), (second_start, second_request) = k8s.requests
    assert first_request.get("since_seconds") is None
    # Reaches back to the last whole line, not only to the end of the connection.
    since_last_line = second_start - (k8s.START + 4 * 3600)
    assert since_last_line < second_request["since_seconds"] <= since_last_line + 3


@pytest.mark.parametrize(
    "first, pod_end", [([b"epoch 1\n"], 20), ([b"epoch 1\n", BROKEN], 0)]
)
def test_logs_reads_what_container_wrote_after_the_cut(monkeypatch, first, pod_end):
    k8s = FakeKubernetes(
        monkeypatch, [first, [b"Traceback\n"]], final_phase="Failed", pod_end=pod_end
    )

    k8s.runner.logs(k8s.task_run)

    assert k8s.lines == ["epoch 1", "Traceback"]
    assert len(k8s.requests) == 2


def test_logs_of_finished_pod_may_be_gone(monkeypatch):
    k8s = FakeKubernetes(monkeypatch, [[b"epoch 1\n"]], pod_end=20)

    k8s.runner.logs(k8s.task_run)

    assert k8s.lines == ["epoch 1"]
    assert len(k8s.requests) == 2


# Kubernetes reports the end of a pod a few seconds after the end of its container.
@pytest.mark.parametrize("pod_end", [0, 3])
def test_logs_requests_finished_container_once(monkeypatch, pod_end):
    k8s = FakeKubernetes(
        monkeypatch, [[b"done\n"]], final_phase="Failed", pod_end=pod_end
    )

    k8s.runner.logs(k8s.task_run)

    assert k8s.lines == ["done"]
    assert len(k8s.requests) == 1
    assert k8s.requests[0][1].get("since_seconds") is None


def test_logs_keeps_time_limit_over_connections(monkeypatch):
    k8s = FakeKubernetes(monkeypatch, [[]] * 1000)

    with pytest.raises(TimeoutError, match="Log streaming exceeded timeout of 100s"):
        k8s.runner.logs(k8s.task_run, log_timeout=100)

    assert 100 <= k8s.now - k8s.START <= 101
    assert len(k8s.requests) > 1


def test_logs_ends_when_pod_was_deleted(monkeypatch):
    from kubernetes import client

    k8s = FakeKubernetes(monkeypatch, [[b"line\n"]], final_phase=None)

    with pytest.raises(client.ApiException):
        k8s.runner.logs(k8s.task_run)

    assert len(k8s.requests) == 2


def test_logs_without_follow_requests_once(monkeypatch):
    k8s = FakeKubernetes(monkeypatch, [[b"line\n"], [b"never read\n"]])

    k8s.runner.logs(k8s.task_run, follow=False)

    assert k8s.lines == ["line"]
    assert len(k8s.requests) == 1
    assert k8s.now == k8s.START


def test_merge_env():
    pc_env = [
        pc_models.TaskTemplateEnv(name="VAR1", value="0"),
        pc_models.TaskTemplateEnv(name="VAR2", value="0"),
    ]
    task_env = [
        pc_models.BaseEnv(name="VAR1", value="1"),
        pc_models.BaseEnv(name="VAR3", value="1"),
    ]
    expected_name_value_pairs = {"VAR1": "1", "VAR2": "0", "VAR3": "1"}
    merged_env = common.merge_env(pc_env, task_env)
    for env in merged_env:
        for name, value in expected_name_value_pairs.items():
            if env.name == name:
                assert (env.name, env.value) == (name, value)


def test_resources():
    from task_api.processing_container.resources import (
        human_readable_size,
        calculate_bytes,
        compute_memory_requirement,
    )

    sizes = [2342, 2346437, 87648, 1231, 0, 69234006234, 23423.4564]
    for size in sizes:
        assert abs(calculate_bytes(human_readable_size(size)) - size) <= int(size / 10)
    sr = pc_models.ScaleRule(
        target_dir=".",
        target_glob="*.dcm",
        target_regex=".*",
        mode="sum",
        scale_factor=1,
        type="limit",
    )
    io = task_models.IOVolume(
        name="test-scale-rule",
        volume_source=task_models.HostPathVolume(host_path=f"{TASK_DIR}/dummy/files"),
        scale_rule=sr,
    )
    compute_memory_requirement(io=io)


def test_task_template():
    task_template = common.get_task_template(
        image=f"{LOCAL_REGISTRY}/dummy:latest",
        task_identifier="upstream",
        mode="docker",
    )
    os.environ["registryUrl"] = str(LOCAL_REGISTRY)

    task = common.parse_task(
        file=f"{TASK_DIR}/dummy/tasks/upstream-task.json",
    )
    task_instance = common.create_task_instance(task_template, task)


def test_docker_runner(tmp_output_dir):
    os.environ["registryUrl"] = str(LOCAL_REGISTRY)
    os.environ["output_dir"] = str(tmp_output_dir)

    task = common.parse_task(file=f"{TASK_DIR}/dummy/tasks/upstream-task.json")
    task_run = DockerRunner.run(task=task)
    DockerRunner.logs(task_run, follow=True)
    DockerRunner.check_status(task_run=task_run, follow=True)
    output = tmp_output_dir / "task_test_docker_runner"
    DockerRunner.dump(task_run, output=output)

    assert Path(tmp_output_dir, "dummy/channel1/dummy.txt").exists()
    assert Path(tmp_output_dir, "dummy/channel2/dummy.txt").exists()
    assert Path(output).exists()

    task = common.parse_task(file=f"{TASK_DIR}/dummy/tasks/downstream-task.json")
    task_run = DockerRunner.run(task=task)
    DockerRunner.monitor_memory(task_run)


@pytest.mark.skipif(
    condition=not (
        k8s_cluster_available()
        and os.getenv("REGISTRY_URL")
        and os.getenv("REGISTRY_USER")
        and os.getenv("REGISTRY_PASSWORD")
    ),
    reason="Kubernetes cluster not available",
)
@pytest.mark.usefixtures("push_to_registry")
def test_kubernetes_runner(tmp_output_dir):
    from task_api.runners.KubernetesRunner import KubernetesRunner

    os.environ["output_dir"] = str(tmp_output_dir)
    os.environ["registryUrl"] = os.getenv("REGISTRY_URL")
    os.environ["registryUsername"] = os.getenv("REGISTRY_USER")
    os.environ["registryPassword"] = os.getenv("REGISTRY_PASSWORD")
    os.environ["namespace"] = "default"
    task = common.parse_task(
        file=f"{TASK_DIR}/dummy/tasks/upstream-task.json",
    )
    KubernetesRunner.run(task)


def test_cli_run(tmp_output_dir):
    from task_api import cli

    os.environ["registryUrl"] = str(LOCAL_REGISTRY)
    os.environ["output_dir"] = str(tmp_output_dir)

    output = tmp_output_dir / "task_test_cli_run_upstream.json"
    cli.run(
        input=Path(f"{TASK_DIR}/dummy/tasks/upstream-task.json"),
        mode=cli.Modes.docker,
        watch=True,
        output=output,
        monitor_memory=False,
    )
    cli.logs(output)
    cli.check_task_run(output)

    assert Path(tmp_output_dir, "dummy/channel1/dummy.txt").exists()
    assert Path(tmp_output_dir, "dummy/channel2/dummy.txt").exists()
    assert Path(output).exists()

    output = tmp_output_dir / "task_test_cli_run_downstream.json"
    cli.run(
        input=Path(f"{TASK_DIR}/dummy/tasks/downstream-task.json"),
        mode=cli.Modes.docker,
        monitor_memory=True,
        watch=False,
        output=output,
    )

    assert Path(output).exists()


def test_cli_processing_container(tmp_output_dir):
    from task_api import cli

    cli.processing_container(
        image=f"{LOCAL_REGISTRY}/dummy:latest", mode=cli.Modes.docker
    )
