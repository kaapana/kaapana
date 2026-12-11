import json
import os
import subprocess

import pytest
from app.providers.base import InvalidCursor, ProviderError
from app.providers.docker import DockerProvider
from conftest import IMAGE, make_spec
from remote_compute_contract import FailureReason, JobSpec, JobState


class FakeDocker:
    def __init__(self, returncode=0, stdout="", stderr="", **subcommands):
        self.calls = []
        self.default = subprocess.CompletedProcess([], returncode, stdout, stderr)
        self.subcommands = subcommands

    def __call__(self, args, **kwargs):
        assert isinstance(args, list), "docker must be called with an argument list"
        assert not kwargs.get("shell")
        self.calls.append(args)
        result = self.subcommands.get(args[1], self.default)
        if isinstance(result, BaseException):
            raise result
        if not kwargs.get("text") and isinstance(result.stdout, str):
            return subprocess.CompletedProcess(result.args, result.returncode, result.stdout.encode(), result.stderr)
        return result


def spec(**overrides):
    return JobSpec(**make_spec("stg_1", **overrides))


def run_call(docker):
    return next(call for call in docker.calls if call[1] == "run")


def test_run_arguments(tmp_path):
    for channel in ("inputs/data", "outputs/result"):
        (tmp_path / channel).mkdir(parents=True)
    docker = FakeDocker(stdout="container-id\n")
    provider = DockerProvider(runner=docker)
    external_id = provider.submit(spec(), tmp_path, "kc-0123456789ab")

    assert external_id == "kc-0123456789ab"
    args = run_call(docker)
    assert args[:4] == ["docker", "run", "--detach", "--name"]
    assert args[args.index("--network") + 1] == "none"
    assert args[args.index("--cpus") + 1] == "1"
    assert args[args.index("--memory") + 1] == "512m"
    assert f"type=bind,source={tmp_path}/inputs/data,target=/home/checksum/data,readonly" in args
    assert f"type=bind,source={tmp_path}/outputs/result,target=/home/checksum/result" in args
    assert args[args.index("--env-file") + 1] == f"{tmp_path}/env" and "--env" not in args
    assert (tmp_path / "env").read_text() == "HASH_ALGO=sha256\n"
    assert (tmp_path / "env").stat().st_mode & 0o777 == 0o600
    assert args[args.index("--pull") + 1] == "never"
    assert args[-6:] == ["--entrypoint", "python3", "--", IMAGE, "-u", "checksum.py"]
    assert args[args.index("--security-opt") + 1] == "no-new-privileges"
    assert args[args.index("--cap-drop") + 1] == "ALL"
    assert args[args.index("--pids-limit") + 1] == "1024"
    assert (tmp_path / "outputs/result").stat().st_mode & 0o777 == 0o777


def test_values_are_single_arguments_not_shell(tmp_path):
    for channel in ("inputs/data", "outputs/result"):
        (tmp_path / channel).mkdir(parents=True)
    docker = FakeDocker()
    hostile = "x; rm -rf / $(whoami)"
    DockerProvider(runner=docker).submit(spec(env=[{"name": "NOTE", "value": hostile}]), tmp_path, "kc-1")
    assert (tmp_path / "env").read_text() == f"NOTE={hostile}\n"
    assert not any(hostile in argument for call in docker.calls for argument in call)


def test_env_values_with_line_breaks_are_refused():
    with pytest.raises(ProviderError, match="line breaks"):
        DockerProvider(runner=FakeDocker()).validate(spec(env=[{"name": "NOTE", "value": "a\nB=b"}]))


def test_without_command_the_image_entrypoint_runs(tmp_path):
    for channel in ("inputs/data", "outputs/result"):
        (tmp_path / channel).mkdir(parents=True)
    docker = FakeDocker()
    DockerProvider(runner=docker).submit(spec(command=None), tmp_path, "kc-1")
    args = run_call(docker)
    assert "--entrypoint" not in args and args[-2:] == ["--", IMAGE]


def test_missing_image_is_pulled_first_with_its_own_timeout(tmp_path):
    for channel in ("inputs/data", "outputs/result"):
        (tmp_path / channel).mkdir(parents=True)
    timeouts = []
    docker = FakeDocker(image=subprocess.CompletedProcess([], 1, "", "No such image"))

    def runner(args, **kwargs):
        timeouts.append((args[1], kwargs["timeout"]))
        return docker(args, **kwargs)

    DockerProvider(runner=runner, pull_timeout_s=7200).submit(spec(), tmp_path, "kc-1")
    assert [call[1] for call in docker.calls] == ["image", "pull", "run"]
    assert docker.calls[1][-1] == IMAGE
    assert timeouts == [("image", 120), ("pull", 7200), ("run", 120)]


def test_present_image_is_not_pulled(tmp_path):
    for channel in ("inputs/data", "outputs/result"):
        (tmp_path / channel).mkdir(parents=True)
    docker = FakeDocker()
    DockerProvider(runner=docker).submit(spec(), tmp_path, "kc-1")
    assert [call[1] for call in docker.calls] == ["image", "run"]


def test_submit_failure_raises(tmp_path):
    for channel in ("inputs/data", "outputs/result"):
        (tmp_path / channel).mkdir(parents=True)
    with pytest.raises(ProviderError, match="pull access denied"):
        DockerProvider(runner=FakeDocker(returncode=125, stderr="pull access denied")).submit(spec(), tmp_path, "kc-1")


def test_gpus_are_rejected():
    with pytest.raises(ProviderError, match="GPU"):
        DockerProvider(runner=FakeDocker()).validate(
            spec(resources={"cpus": 1, "memory_mib": 1, "walltime_s": 1, "gpus": 1})
        )


@pytest.mark.parametrize(
    "docker_state, state, reason, exit_code",
    [
        ({"Status": "created"}, JobState.QUEUED, None, None),
        ({"Status": "running"}, JobState.RUNNING, None, None),
        ({"Status": "exited", "ExitCode": 0}, JobState.SUCCEEDED, None, 0),
        ({"Status": "exited", "ExitCode": 3}, JobState.FAILED, FailureReason.NONZERO_EXIT, 3),
        ({"Status": "exited", "ExitCode": 137, "OOMKilled": True}, JobState.FAILED, FailureReason.OUT_OF_MEMORY, 137),
        ({"Status": "dead", "Error": "boom"}, JobState.FAILED, FailureReason.PROVIDER_ERROR, None),
    ],
)
def test_status_mapping(docker_state, state, reason, exit_code):
    status = DockerProvider(runner=FakeDocker(stdout=json.dumps(docker_state))).status("kc-1")
    assert status.state == state
    assert status.failure_reason == reason
    assert status.exit_code == exit_code


def test_unknown_container_is_unknown():
    status = DockerProvider(runner=FakeDocker(returncode=1, stderr="No such object")).status("kc-1")
    assert status.state == JobState.UNKNOWN


def test_logs_are_paged():
    exited = subprocess.CompletedProcess([], 0, json.dumps({"Status": "exited", "ExitCode": 0}), "")
    docker = FakeDocker(stdout="0123456789", inspect=exited)
    provider = DockerProvider(runner=docker)
    first = provider.logs("kc-1", None, 4)
    assert first.data == "0123" and first.next_cursor == "4" and not first.eof
    second = provider.logs("kc-1", first.next_cursor, 100, finished=True)
    assert second.data == "456789" and second.eof


def test_log_chunks_never_split_a_character():
    exited = subprocess.CompletedProcess([], 0, json.dumps({"Status": "exited", "ExitCode": 0}), "")
    provider = DockerProvider(runner=FakeDocker(stdout="aä€😀b", inspect=exited))
    text, cursor = "", None
    for _ in range(20):
        chunk = provider.logs("kc-1", cursor, 3, finished=True)
        assert "\ufffd" not in chunk.data
        text, cursor = text + chunk.data, chunk.next_cursor
        if chunk.eof:
            break
    assert text == "aä€😀b"


def test_non_utf8_logs_are_readable():
    exited = subprocess.CompletedProcess([], 0, json.dumps({"Status": "exited", "ExitCode": 0}), "")
    docker = FakeDocker(logs=subprocess.CompletedProcess([], 0, b"ok \xff\xfe end", ""), inspect=exited)
    assert DockerProvider(runner=docker).logs("kc-1", None, 100).data.startswith("ok ")


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("docker", 120), FileNotFoundError("docker")])
def test_docker_that_hangs_or_is_missing_is_a_provider_error(tmp_path, error):
    for channel in ("inputs/data", "outputs/result"):
        (tmp_path / channel).mkdir(parents=True)
    provider = DockerProvider(runner=FakeDocker(run=error, inspect=error, logs=error))
    with pytest.raises(ProviderError):
        provider.submit(spec(), tmp_path, "kc-1")
    with pytest.raises(ProviderError):
        provider.status("kc-1")
    with pytest.raises(ProviderError):
        provider.logs("kc-1", None, 10)


def test_cancel_cleanup_and_abandon_tolerate_missing_containers():
    docker = FakeDocker(returncode=1, stderr="Error response from daemon: No such container: kc-1")
    provider = DockerProvider(runner=docker)
    provider.cancel("kc-1")
    provider.cleanup("kc-1")
    provider.abandon("kc-0123456789ab")
    assert [call[1:] for call in docker.calls] == [
        ["stop", "--time", "10", "kc-1"],
        ["rm", "--force", "kc-1"],
        ["rm", "--force", "kc-0123456789ab"],
    ]


def test_cleanup_and_abandon_fail_if_the_container_may_still_be_there():
    provider = DockerProvider(runner=FakeDocker(returncode=1, stderr="Cannot connect to the Docker daemon"))
    with pytest.raises(ProviderError, match="Cannot connect"):
        provider.cleanup("kc-1")
    with pytest.raises(ProviderError, match="Cannot connect"):
        provider.abandon("kc-0123456789ab")


def test_workdir_is_passed_to_docker(tmp_path):
    for channel in ("inputs/data", "outputs/result"):
        (tmp_path / channel).mkdir(parents=True)
    docker = FakeDocker()
    workdir_spec = spec(runtime={"type": "container", "image": IMAGE, "workdir": "/kaapana/app"})
    DockerProvider(runner=docker).submit(workdir_spec, tmp_path, "kc-0123456789ab")
    args = run_call(docker)
    assert args[args.index("--workdir") + 1] == "/kaapana/app"
    docker.calls.clear()
    DockerProvider(runner=docker).submit(spec(), tmp_path, "kc-0123456789ac")
    assert "--workdir" not in run_call(docker)


def test_containers_run_as_the_gateway_user(tmp_path):
    for channel in ("inputs/data", "outputs/result"):
        (tmp_path / channel).mkdir(parents=True)
    docker = FakeDocker()
    DockerProvider(runner=docker).submit(spec(), tmp_path, "kc-0123456789ab")
    DockerProvider(runner=docker, user="1234:1234").submit(spec(), tmp_path, "kc-0123456789ac")
    first, second = [call for call in docker.calls if call[1] == "run"]
    assert first[first.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert second[second.index("--user") + 1] == "1234:1234"


class TimestampedDocker:
    """
    docker logs --timestamps [--since T]: every entry at or after T, including entries Docker split at 16 KiB.
    """

    def __init__(self, entries):
        self.entries = entries
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        since = args[args.index("--since") + 1] if "--since" in args else ""
        out = b"".join(f"{stamp} ".encode() + message for stamp, message in self.entries if stamp >= since)
        return subprocess.CompletedProcess(args, 0, out, b"")


def test_logs_continue_from_the_last_timestamp():
    long_line = b"x" * 20_000 + b"\n"
    entries = [
        ("2026-11-19T10:00:00.000000001Z", b"first\n"),
        ("2026-11-19T10:00:00.000000002Z", b"same \xe2\x82\xac\n"),
        ("2026-11-19T10:00:00.000000002Z", b"stamp\n"),
        ("2026-11-19T10:00:00.000000003Z", long_line[:16384]),
        ("2026-11-19T10:00:00.000000004Z", long_line[16384:]),
        ("2026-11-19T10:00:00.000000005Z", b"no newline"),
    ]
    docker = TimestampedDocker(entries[:3])
    provider = DockerProvider(runner=docker)
    text, cursor = b"", None
    for _ in range(10_000):
        chunk = provider.logs("kc-1", cursor, 7, finished=docker.entries == entries)
        assert "�" not in chunk.data
        text, cursor = text + chunk.data.encode(), chunk.next_cursor
        if not chunk.data:
            docker.entries = entries
        if chunk.eof:
            break
    assert text == b"".join(message for _, message in entries)
    assert all("--timestamps" in call for call in docker.calls)
    assert docker.calls[-1][docker.calls[-1].index("--since") + 1] == "2026-11-19T10:00:00.000000005Z"


@pytest.mark.parametrize("cursor", ["abc", "-1", "5@yesterday", "5@2026-11-19T10:00:00Z; rm -rf /"])
def test_invalid_docker_log_cursor_is_refused(cursor):
    docker = FakeDocker()
    with pytest.raises(InvalidCursor):
        DockerProvider(runner=docker).logs("kc-1", cursor, 10)
    assert docker.calls == []


@pytest.mark.parametrize("error", [FileNotFoundError("docker"), subprocess.TimeoutExpired("docker", 30)])
def test_unreachable_docker_is_unhealthy(error):
    assert DockerProvider(runner=FakeDocker(version=error)).healthy() is False
