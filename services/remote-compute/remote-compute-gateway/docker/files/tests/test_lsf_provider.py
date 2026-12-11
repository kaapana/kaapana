import os
import shlex
import subprocess
import tarfile
import time
from pathlib import Path

import pytest
from app.config import GatewayConfig, LsfConfig, ProviderConfig, load_gateway_config
from app.providers import build_provider
from app.providers.base import InvalidCursor, ProviderError
from app.providers.lsf import LsfProvider
from app.providers.ssh import SshTransport
from conftest import IMAGE, SSH_CONFIG, LoopbackSsh, lsf_calls, make_config, make_fake_lsf, make_spec, tar_bytes
from pydantic import ValidationError
from remote_compute_contract import FailureReason, JobSpec, JobState
from remote_compute_contract.archive import safe_extract

CHECKSUM = ["sh", "-c", "ls /home/checksum/data > /home/checksum/result/checksums.txt; echo hashed $HASH_ALGO"]


def spec(**overrides):
    return JobSpec(**make_spec("stg_1", **overrides))


def no_channel_spec(**overrides):
    return spec(inputs=[], outputs=[], **overrides)


def staged_workdir(root: Path, files=None) -> Path:
    workdir = root / "stg_1"
    archive = root / "input.tar"
    archive.write_bytes(tar_bytes(files or {"a.txt": b"alpha", "sub/b.txt": b"beta"}))
    safe_extract(archive, workdir / "inputs" / "data")
    (workdir / "outputs" / "result").mkdir(parents=True)
    return workdir


def wait_for(provider, external_id, states, timeout_s=20):
    deadline = time.monotonic() + timeout_s
    while True:
        status = provider.status(external_id)
        if status.state in states or time.monotonic() > deadline:
            return status
        time.sleep(0.1)


TERMINAL = {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELED}


@pytest.fixture(params=["local", "ssh"])
def lsf(request, tmp_path):
    """
    A provider against the fake LSF, once on the submission host and once over (loopback) ssh.
    """

    def build(**settings):
        config = make_fake_lsf(tmp_path / "cluster", **settings)
        if request.param == "ssh":
            return LsfProvider(config, runner=LoopbackSsh(), ssh=SshTransport(SSH_CONFIG))
        return LsfProvider(config)

    return build


class Recorder:
    def __init__(self, stdout=b"", returncode=0, stderr=b""):
        self.calls = []
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr

    def __call__(self, args, **kwargs):
        assert isinstance(args, list) and not kwargs.get("shell")
        self.calls.append((args, kwargs))
        if kwargs.get("stdin") not in (None, subprocess.DEVNULL):
            kwargs["stdin"].read()
        return subprocess.CompletedProcess(args, self.returncode, self.stdout, self.stderr)

    def script(self, call=-1):
        return self.calls[call][0][-1]


def recorded_provider(**recorder):
    config = LsfConfig(
        queues={"cpu-default": "short"}, job_root="/cluster/jobs", profile_script="/opt/lsf/conf/profile.lsf"
    )
    runner = Recorder(**recorder)
    return LsfProvider(config, runner=runner), runner


def test_bsub_arguments_follow_the_profile_and_resources():
    provider, _ = recorded_provider()
    args = provider.bsub_arguments(
        no_channel_spec(resources={"cpus": 2, "memory_mib": 1500, "walltime_s": 61, "gpus": 0}),
        "/cluster/jobs/kc-0123456789ab",
        "kc-0123456789ab",
    )
    assert args[:2] == ["bsub", "-q"] and args[2] == "short"
    assert args[args.index("-J") + 1] == "kc-0123456789ab"
    assert args[args.index("-n") + 1] == "2"
    assert args[args.index("-W") + 1] == "2"
    assert args[args.index("-R") + 1] == "rusage[mem=2G] span[hosts=1]"
    assert args[args.index("-o") + 1] == "/cluster/jobs/kc-0123456789ab/lsf.out"
    assert args[-2:] == ["sh", "/cluster/jobs/kc-0123456789ab/job.sh"]
    assert "-gpu" not in args


@pytest.mark.parametrize(
    "memory_mib, walltime_s, memory, minutes",
    [(1, 1, "1G", "1"), (512, 600, "1G", "10"), (1024, 3600, "1G", "60"), (1025, 3601, "2G", "61")],
)
def test_memory_and_walltime_are_rounded_up(memory_mib, walltime_s, memory, minutes):
    provider, _ = recorded_provider()
    resources = {"cpus": 1, "memory_mib": memory_mib, "walltime_s": walltime_s, "gpus": 0}
    args = provider.bsub_arguments(no_channel_spec(resources=resources), "/j", "kc-0123456789ab")
    assert args[args.index("-R") + 1] == f"rusage[mem={memory}] span[hosts=1]"
    assert args[args.index("-W") + 1] == minutes


def run_line(script):
    return next(line for line in map(shlex.split, script.splitlines()) if line[1:2] in (["exec"], ["run"]))


def build_line(script):
    return next(shlex.split(line) for line in script.splitlines() if " build " in line)


def test_job_script_isolates_the_container_and_binds_only_the_channels():
    provider, _ = recorded_provider()
    script = provider.job_script(spec(), "/cluster/jobs/kc-0123456789ab")
    line = run_line(script)
    assert line[:4] == ["apptainer", "exec", "--containall", "--cleanenv"]
    assert line[4:7] == ["--net", "--network", "none"]
    assert line[line.index("--env-file") + 1] == "/cluster/jobs/kc-0123456789ab/env"
    binds = [line[i + 1] for i, part in enumerate(line) if part == "--bind"]
    assert binds == [
        "/cluster/jobs/kc-0123456789ab/inputs/data:/home/checksum/data:ro",
        "/cluster/jobs/kc-0123456789ab/outputs/result:/home/checksum/result",
    ]
    assert line[line.index("$sif") + 1 :][:3] == ["python3", "-u", "checksum.py"]
    assert line[-3:] == [">>", "/cluster/jobs/kc-0123456789ab/output.log", "2>&1"]
    assert "exit_code" in script and script.rstrip().endswith('exit "$rc"')
    assert "--nv" not in line and "CUDA_VISIBLE_DEVICES" not in script


def test_gpu_job_asks_lsf_for_its_gpus_and_passes_them_to_the_container():
    provider, _ = recorded_provider()
    job = spec(resources={"cpus": 1, "memory_mib": 512, "walltime_s": 60, "gpus": 2})
    args = provider.bsub_arguments(job, "/j", "kc-0123456789ab")
    assert args[args.index("-gpu") + 1] == "num=2"
    script = provider.job_script(job, "/j")
    assert "APPTAINERENV_CUDA_VISIBLE_DEVICES" in script.splitlines()[1]
    assert run_line(script)[:5] == ["apptainer", "exec", "--containall", "--cleanenv", "--nv"]


def test_job_without_command_runs_the_images_default():
    provider, _ = recorded_provider()
    line = run_line(provider.job_script(no_channel_spec(command=None), "/j"))
    assert line[1] == "run" and line[-4] == "$sif"


def test_environment_never_appears_on_a_command_line():
    provider, runner = recorded_provider(stdout=b"Job <42> is submitted to queue <short>.\n")
    secret_like = "value-only-in-the-env-file"
    job = no_channel_spec(env=[{"name": "NOTE", "value": secret_like}])
    provider.submit(job, None, "kc-0123456789ab")
    assert secret_like not in " ".join(runner.calls[0][0])
    assert secret_like not in provider.job_script(job, "/j")
    assert secret_like not in " ".join(provider.bsub_arguments(job, "/j", "kc-0123456789ab"))
    assert f"NOTE={secret_like}" in provider.env_file(job)


def test_submit_sends_one_tar_and_returns_name_and_lsf_id():
    provider, runner = recorded_provider(
        stdout=b"noise from a login script\nJob <55511636> is submitted to queue <short>.\n"
    )
    assert provider.submit(no_channel_spec(), None, "kc-0123456789ab") == "kc-0123456789ab.55511636"
    args, kwargs = runner.calls[0]
    assert args[:2] == ["sh", "-c"]
    script = args[2]
    assert script.startswith(". /opt/lsf/conf/profile.lsf && umask 077 && mkdir -p /cluster/jobs/kc-0123456789ab")
    assert "tar -xf - -C /cluster/jobs/kc-0123456789ab" in script
    assert "rm -rf -- /cluster/jobs/kc-0123456789ab" in script


def test_bundle_contains_env_script_and_channels(tmp_path):
    provider, _ = recorded_provider()
    workdir = staged_workdir(tmp_path)
    bundle = tmp_path / "bundle.tar"
    with bundle.open("wb") as handle:
        provider._bundle(handle, spec(), workdir, "/cluster/jobs/kc-0123456789ab")
    with tarfile.open(bundle) as tar:
        members = {m.name: m for m in tar.getmembers()}
        assert members["env"].mode == 0o600 and members["job.sh"].mode == 0o700
        assert tar.extractfile("inputs/data/sub/b.txt").read() == b"beta"
        assert members["outputs/result"].isdir()
        assert tar.extractfile("env").read() == b"HASH_ALGO=sha256\n"


def test_symlinks_in_inputs_are_not_sent(tmp_path):
    provider, _ = recorded_provider()
    workdir = staged_workdir(tmp_path)
    (workdir / "inputs" / "data" / "link").symlink_to("/etc/passwd")
    with pytest.raises(ProviderError, match="symlink"):
        provider.submit(spec(), workdir, "kc-0123456789ab")


def test_input_swapped_for_a_symlink_after_the_check_is_not_followed(tmp_path, monkeypatch):
    provider, _ = recorded_provider()
    workdir = staged_workdir(tmp_path)
    victim = workdir / "inputs" / "data" / "a.txt"
    real_open = os.open

    def swap_then_open(path, flags, *args, **kwargs):
        if Path(path) == victim and not victim.is_symlink():
            victim.unlink()
            victim.symlink_to("/etc/passwd")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_then_open)
    with pytest.raises(ProviderError, match="symlink"):
        provider.submit(spec(), workdir, "kc-0123456789ab")


def test_hostile_values_stay_single_arguments(tmp_path):
    printer = tmp_path / "print-arguments"
    printer.write_text('#!/bin/sh\n[ "$1" != build ] || { : > "$4"; exit 0; }\nprintf \'%s\\0\' "$@"\n')
    printer.chmod(0o755)
    config = LsfConfig(
        queues={"cpu-default": "short"},
        job_root=str(tmp_path),
        apptainer_binary=str(printer),
        apptainer_cache_dir=str(tmp_path / "cache"),
    )
    provider = LsfProvider(config, runner=Recorder())
    hostile = "x'; rm -rf / $(whoami) `id` \"\n"
    job = no_channel_spec(command=["echo", hostile], env=[{"name": "NOTE", "value": hostile}])
    script = tmp_path / "job.sh"
    script.write_text(provider.job_script(job, str(tmp_path)))
    assert subprocess.run(["sh", str(script)]).returncode == 0
    arguments = (tmp_path / "output.log").read_bytes().decode().split("\0")[:-1]
    assert arguments[-2:] == ["echo", hostile]
    assert (tmp_path / "exit_code").read_text() == "0\n"
    env = tmp_path / "env"
    env.write_text(provider.env_file(job))
    out = subprocess.run(["sh", "-c", 'set -a; . "$0"; printf %s "$NOTE"', str(env)], capture_output=True, text=True)
    assert out.stdout == hostile


def test_apptainer_cache_dir_is_exported_before_apptainer(tmp_path):
    printer = tmp_path / "print-cache"
    printer.write_text('#!/bin/sh\n[ "$1" != build ] || { : > "$4"; exit 0; }\nprintf %s "$APPTAINER_CACHEDIR"\n')
    printer.chmod(0o755)
    cache = str(tmp_path / "apptainer-cache")
    settings = {"queues": {"cpu-default": "short"}, "job_root": str(tmp_path), "apptainer_binary": str(printer)}
    provider = LsfProvider(LsfConfig(**settings, apptainer_cache_dir=cache), runner=Recorder())
    script = tmp_path / "job.sh"
    script.write_text(provider.job_script(no_channel_spec(), str(tmp_path)))
    assert subprocess.run(["sh", str(script)]).returncode == 0
    assert (tmp_path / "output.log").read_text() == cache
    default = LsfProvider(LsfConfig(**settings), runner=Recorder())
    assert "APPTAINER_CACHEDIR" not in default.job_script(no_channel_spec(), str(tmp_path))


@pytest.mark.parametrize("job_name", ["kc-short", "kc-0123456789ab; rm -rf ~", "../kc-0123456789ab"])
def test_unexpected_job_names_are_refused(job_name):
    provider, runner = recorded_provider()
    with pytest.raises(ProviderError, match="job name"):
        provider.submit(no_channel_spec(), None, job_name)
    assert runner.calls == []


def test_bsub_without_job_id_is_an_error():
    provider, _ = recorded_provider(stdout=b"something else\n")
    with pytest.raises(ProviderError, match="no job id"):
        provider.submit(no_channel_spec(), None, "kc-0123456789ab")


def test_failed_ssh_is_an_error_with_its_message():
    provider, _ = recorded_provider(returncode=255, stderr=b"ssh: connect to host worker port 22: No route to host")
    with pytest.raises(ProviderError, match="No route to host"):
        provider.submit(no_channel_spec(), None, "kc-0123456789ab")


def test_failed_ssh_during_cleanup_is_an_error():
    provider, _ = recorded_provider(returncode=255, stderr=b"ssh: connect to host worker port 22: No route to host")
    with pytest.raises(ProviderError, match="No route to host"):
        provider.cleanup("kc-0123456789ab.55511636")
    with pytest.raises(ProviderError, match="No route to host"):
        provider.abandon("kc-0123456789ab")


def test_failed_ssh_during_status_check_is_the_detail_of_unknown():
    provider, _ = recorded_provider(returncode=255, stderr=b"ssh: connect to host worker port 22: No route to host")
    status = provider.statuses(["kc-0123456789ab.55511636"])["kc-0123456789ab.55511636"]
    assert status.state == JobState.UNKNOWN and "No route to host" in status.detail


def test_timeout_is_an_error():
    def slow(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 1)

    provider = LsfProvider(LsfConfig(queues={"cpu-default": "short"}, job_root="/j"), runner=slow)
    with pytest.raises(ProviderError, match="timed out"):
        provider.submit(no_channel_spec(), None, "kc-0123456789ab")
    assert provider.healthy() is False


def test_without_profile_script_commands_run_as_they_are():
    config = LsfConfig(queues={"cpu-default": "short"}, job_root="/j")
    runner = Recorder()
    LsfProvider(config, runner=runner).cancel("kc-0123456789ab.7")
    assert runner.script() == "bkill 7"


def test_commands_over_ssh_are_one_quoted_string():
    runner = Recorder()
    provider = LsfProvider(
        LsfConfig(queues={"cpu-default": "short"}, job_root="/j", profile_script="/opt/lsf/conf/profile.lsf"),
        runner=runner,
        ssh=SshTransport(SSH_CONFIG),
    )
    provider.cancel("kc-0123456789ab.7")
    args = runner.calls[0][0]
    assert args[0] == "ssh" and args[-2] == "kaapana@worker.example"
    assert shlex.split(args[-1]) == ["sh", "-c", ". /opt/lsf/conf/profile.lsf && bkill 7"]


def test_unknown_profiles_are_refused_gpus_and_channels_are_fine():
    provider, _ = recorded_provider()
    provider.validate(spec(resources={"cpus": 1, "memory_mib": 512, "walltime_s": 60, "gpus": 1}))
    with pytest.raises(ProviderError, match="profile gpu-large"):
        provider.validate(spec(profile="gpu-large"))
    provider.validate(spec())


@pytest.mark.parametrize(
    "output, state, exit_code, reason",
    [
        ("exit kc-000000000007=\nbjobs=7|PEND|-|-|-|-|short", JobState.QUEUED, None, None),
        ("exit kc-000000000007=\nbjobs=7|PSUSP|-|-|-|-|short", JobState.QUEUED, None, None),
        ("exit kc-000000000007=\nbjobs=7|RUN|-|-|-|-|short", JobState.RUNNING, None, None),
        ("exit kc-000000000007=\nbjobs=7|SSUSP|-|-|-|-|short", JobState.RUNNING, None, None),
        ("exit kc-000000000007=0\nbjobs=7|DONE|-|-|-|-|short", JobState.SUCCEEDED, 0, None),
        ("exit kc-000000000007=\nbjobs=7|DONE|-|-|-|-|short", JobState.SUCCEEDED, 0, None),
        ("exit kc-000000000007=3\nbjobs=7|EXIT|3|-|-|-|short", JobState.FAILED, 3, FailureReason.NONZERO_EXIT),
        ("exit kc-000000000007=\nbjobs=7|EXIT|3|-|-|-|short", JobState.FAILED, 3, FailureReason.NONZERO_EXIT),
        ("exit kc-000000000007=\nbjobs=7|EXIT|255|-|-|-|short", JobState.FAILED, 255, FailureReason.NONZERO_EXIT),
        ("exit kc-000000000007=\nbjobs=7|EXIT|-|-|-|-|short", JobState.FAILED, None, FailureReason.PROVIDER_ERROR),
        (
            "exit kc-000000000007=\nbjobs=7|EXIT|143|TERM_OWNER: job killed by owner|-|-|short",
            JobState.CANCELED,
            143,
            None,
        ),
        (
            "exit kc-000000000007=\nbjobs=7|EXIT|130|TERM_ADMIN: job killed by root|-|-|short",
            JobState.CANCELED,
            130,
            None,
        ),
        (
            "exit kc-000000000007=\nbjobs=7|EXIT|140|TERM_RUNLIMIT: job killed|-|-|short",
            JobState.FAILED,
            140,
            FailureReason.WALLTIME_EXCEEDED,
        ),
        (
            "exit kc-000000000007=143\nbjobs=7|EXIT|143|TERM_RUNLIMIT: job killed|-|-|short",
            JobState.FAILED,
            143,
            FailureReason.WALLTIME_EXCEEDED,
        ),
        (
            "exit kc-000000000007=\nbjobs=7|EXIT|137|TERM_MEMLIMIT: job killed|-|-|short",
            JobState.FAILED,
            137,
            FailureReason.OUT_OF_MEMORY,
        ),
        ("exit kc-000000000007=0\nbjobs=Job <7> is not found", JobState.SUCCEEDED, 0, None),
        ("exit kc-000000000007=2\nbjobs=Job <7> is not found", JobState.FAILED, 2, FailureReason.NONZERO_EXIT),
        ("exit kc-000000000007=\nbjobs=Job <7> is not found", JobState.FAILED, None, FailureReason.PROVIDER_ERROR),
        ("exit kc-000000000007=0\nbjobs=7|RUN|-|-|-|-|short", JobState.SUCCEEDED, 0, None),
        ("exit kc-000000000007=\nbjobs=7|ZOMBI|-|-|-|-|short", JobState.UNKNOWN, None, None),
        ("", JobState.UNKNOWN, None, None),
        ("module: command not found\nexit kc-000000000007=\nbjobs=7|RUN|-|-|-|-|short", JobState.RUNNING, None, None),
    ],
)
def test_parse_status(output, state, exit_code, reason):
    exit_values, bjobs = LsfProvider.parse_statuses(output)
    status = LsfProvider.job_status(exit_values.get("kc-000000000007", ""), bjobs.get("7"))
    assert status.state == state
    assert status.exit_code == exit_code
    assert status.failure_reason == reason


def test_one_bjobs_answer_covers_several_jobs_with_their_details():
    output = (
        "exit kc-00000000000a=\nexit kc-00000000000b=\nexit kc-00000000000c=0\n"
        "bjobs=11|PEND|-|-|New job is waiting for scheduling;|-|short\n"
        "bjobs=12|RUN|-|-|-|4*cn12|short\n"
        "bjobs=Job <13> is not found\n"
    )
    exit_values, bjobs = LsfProvider.parse_statuses(output)
    pending = LsfProvider.job_status(exit_values["kc-00000000000a"], bjobs.get("11"))
    running = LsfProvider.job_status(exit_values["kc-00000000000b"], bjobs.get("12"))
    finished = LsfProvider.job_status(exit_values["kc-00000000000c"], bjobs.get("13"))
    assert pending.state == JobState.QUEUED and pending.detail == "queue short: New job is waiting for scheduling"
    assert running.state == JobState.RUNNING and running.detail == "on 4*cn12"
    assert finished.state == JobState.SUCCEEDED


def counting(provider):
    calls, runner = [], provider.runner
    provider.runner = lambda args, **kwargs: calls.append(args) or runner(args, **kwargs)
    return calls


def test_status_of_many_jobs_needs_one_command(lsf):
    provider = lsf(pend_s=30)
    external_ids = [provider.submit(no_channel_spec(command=["true"]), None, f"kc-{i:012x}") for i in range(3)]
    calls = counting(provider)
    statuses = provider.statuses([*external_ids, "kc-000000000099.4242", "not-an-id"])
    assert len(calls) == 1
    assert all(statuses[external_id].state == JobState.QUEUED for external_id in external_ids)
    assert statuses[external_ids[0]].detail == "queue short: New job is waiting for scheduling"
    unknown = statuses["kc-000000000099.4242"]
    assert unknown.state == JobState.FAILED and unknown.failure_reason == FailureReason.PROVIDER_ERROR
    assert statuses["not-an-id"].state == JobState.UNKNOWN
    for external_id in external_ids:
        provider.cancel(external_id)


def test_logs_of_many_jobs_need_one_command(lsf):
    provider = lsf()
    commands = {f"kc-{i:012x}": ["sh", "-c", f"echo job {i}; printf 'ü%.0s' $(seq 1 {20 + i})"] for i in range(3)}
    external_ids = {name: provider.submit(no_channel_spec(command=cmd), None, name) for name, cmd in commands.items()}
    for external_id in external_ids.values():
        wait_for(provider, external_id, TERMINAL)
    calls = counting(provider)
    texts = {external_id: "" for external_id in external_ids.values()}
    cursors = {external_id: None for external_id in external_ids.values()}
    for _ in range(50):
        requests = [
            (external_id, cursors[external_id], True) for external_id in texts if cursors[external_id] != "done"
        ]
        if not requests:
            break
        for external_id, chunk in provider.read_logs(requests, 7).items():
            texts[external_id] += chunk.data
            cursors[external_id] = "done" if chunk.eof else chunk.next_cursor
    assert len(calls) <= 50 and all(cursor == "done" for cursor in cursors.values())
    for i, external_id in enumerate(external_ids.values()):
        assert texts[external_id].endswith(f"job {i}\n" + "ü" * (20 + i)) and "\ufffd" not in texts[external_id]
    first_round = calls[0][-1]
    assert all(name in first_round for name in commands)


def test_unknown_ids_are_harmless():
    provider, runner = recorded_provider()
    assert provider.status("kc-does-not-exist").state == JobState.UNKNOWN
    assert provider.logs("container-id", None, 10).eof
    provider.cancel("55511636")
    provider.cleanup("kc-0123456789ab")
    provider.fetch_outputs("nonsense", Path("/nonexistent"), ["result"])
    assert runner.calls == []


def test_success_with_channels(lsf, tmp_path):
    provider = lsf()
    workdir = staged_workdir(tmp_path)
    external_id = provider.submit(spec(command=CHECKSUM), workdir, "kc-0123456789ab")
    status = wait_for(provider, external_id, TERMINAL)
    assert status.state == JobState.SUCCEEDED and status.exit_code == 0

    provider.fetch_outputs(external_id, workdir, ["result"])
    assert (workdir / "outputs" / "result" / "checksums.txt").read_text() == "a.txt\nsub\n"

    log = provider.logs(external_id, None, 10_000, finished=True)
    assert "hashed sha256" in log.data and log.eof

    job_dir = Path(provider.config.job_root) / "kc-0123456789ab"
    assert (job_dir / "env").stat().st_mode & 0o777 == 0o600
    assert (job_dir / "exit_code").read_text() == "0\n"
    provider.cleanup(external_id)
    assert not job_dir.exists()


def test_job_folder_is_private(lsf, tmp_path):
    provider = lsf()
    external_id = provider.submit(no_channel_spec(command=["true"]), None, "kc-0123456789ab")
    wait_for(provider, external_id, TERMINAL)
    job_root = Path(provider.config.job_root)
    assert job_root.stat().st_mode & 0o077 == 0
    assert (job_root / "kc-0123456789ab").stat().st_mode & 0o077 == 0


def test_bsub_sees_resources_but_no_environment(lsf):
    provider = lsf()
    job = no_channel_spec(command=["true"], env=[{"name": "NOTE", "value": "only-in-env-file"}])
    wait_for(provider, provider.submit(job, None, "kc-0123456789ab"), TERMINAL)
    calls = lsf_calls(provider.config)
    bsub = next(call for call in calls if call[0] == "bsub")
    assert "rusage[mem=1G] span[hosts=1]" in bsub and "only-in-env-file" not in " ".join(bsub)
    apptainer = next(call for call in calls if call[0] == "apptainer" and call[1] == "exec")
    assert apptainer[1:7] == ["exec", "--containall", "--cleanenv", "--net", "--network", "none"]


def test_image_is_converted_once_with_bounded_memory(lsf):
    provider = lsf()
    job = no_channel_spec(command=["true"], resources={"cpus": 2, "memory_mib": 2000, "walltime_s": 60, "gpus": 0})
    for name in ("kc-0123456789ab", "kc-0123456789ac"):
        assert wait_for(provider, provider.submit(job, None, name), TERMINAL).state == JobState.SUCCEEDED
    builds = [call for call in lsf_calls(provider.config) if call[:2] == ["apptainer", "build"]]
    assert len(builds) == 1
    assert builds[0][2:4] == ["--mksquashfs-args", "-mem 1000M -processors 2"]
    assert builds[0][-1] == f"docker://{IMAGE}"
    sif = Path(provider.config.apptainer_cache_dir) / "sif" / (IMAGE.rsplit("@", 1)[1].replace(":", "-") + ".sif")
    assert sif.is_file() and not list(sif.parent.glob("*.tmp"))


def test_image_file_lives_in_the_cache_dir_or_the_home():
    provider, _ = recorded_provider()
    line = build_line(provider.job_script(spec(), "/j"))
    assert line[line.index("build") + 3 :][:2] == ["$sif.$$.tmp", f"docker://{IMAGE}"]
    assert provider.image_file(spec()).startswith('"$HOME/.apptainer/sif/sha256-')
    provider.config = provider.config.model_copy(update={"apptainer_cache_dir": "/data/cache/"})
    assert provider.image_file(spec()) == "/data/cache/sif/" + IMAGE.rsplit("@", 1)[1].replace(":", "-") + ".sif"


def test_gpu_job_runs_on_the_gpu_queue_and_sees_its_gpu(lsf):
    provider = lsf()
    job = no_channel_spec(
        profile="gpu-default",
        resources={"cpus": 1, "memory_mib": 512, "walltime_s": 60, "gpus": 1},
        command=["sh", "-c", 'echo "gpu=${CUDA_VISIBLE_DEVICES:-unset}"'],
    )
    external_id = provider.submit(job, None, "kc-0123456789ab")
    assert wait_for(provider, external_id, TERMINAL).state == JobState.SUCCEEDED
    assert "gpu=0" in provider.logs(external_id, None, 10_000).data
    calls = lsf_calls(provider.config)
    bsub = next(call for call in calls if call[0] == "bsub")
    assert bsub[bsub.index("-q") + 1] == "gpu" and bsub[bsub.index("-gpu") + 1] == "num=1"
    assert "--nv" in next(call for call in calls if call[0] == "apptainer" and call[1] == "exec")


def test_cpu_job_sees_no_gpu(lsf):
    provider = lsf()
    job = no_channel_spec(command=["sh", "-c", 'echo "gpu=${CUDA_VISIBLE_DEVICES:-unset}"'])
    external_id = provider.submit(job, None, "kc-0123456789ab")
    wait_for(provider, external_id, TERMINAL)
    assert "gpu=unset" in provider.logs(external_id, None, 10_000).data


def test_environment_reaches_the_container_and_nothing_else(lsf, monkeypatch):
    monkeypatch.setenv("GATEWAY_ONLY", "must-not-leak")
    provider = lsf()
    hostile = "a b'c\"$(id)"
    job = no_channel_spec(
        command=["sh", "-c", 'printf "%s|%s\\n" "$NOTE" "${GATEWAY_ONLY:-unset}"'],
        env=[{"name": "NOTE", "value": hostile}],
    )
    external_id = provider.submit(job, None, "kc-0123456789ab")
    wait_for(provider, external_id, TERMINAL)
    assert f"{hostile}|unset" in provider.logs(external_id, None, 10_000).data


def test_nonzero_exit(lsf):
    provider = lsf()
    external_id = provider.submit(
        no_channel_spec(command=["sh", "-c", "echo failing; exit 3"]), None, "kc-0123456789ab"
    )
    status = wait_for(provider, external_id, TERMINAL)
    assert status.state == JobState.FAILED and status.exit_code == 3
    assert status.failure_reason == FailureReason.NONZERO_EXIT
    assert "failing" in provider.logs(external_id, None, 10_000).data


def test_pending_job_is_queued_until_it_starts(lsf):
    provider = lsf(pend_s=1.5)
    external_id = provider.submit(no_channel_spec(command=["true"]), None, "kc-0123456789ab")
    assert provider.status(external_id).state == JobState.QUEUED
    assert wait_for(provider, external_id, TERMINAL).state == JobState.SUCCEEDED


def test_cancel_running_job(lsf):
    provider = lsf()
    external_id = provider.submit(no_channel_spec(command=["sleep", "300"]), None, "kc-0123456789ab")
    assert wait_for(provider, external_id, {JobState.RUNNING}).state == JobState.RUNNING
    started = time.monotonic()
    provider.cancel(external_id)
    provider.cancel(external_id)
    status = wait_for(provider, external_id, TERMINAL)
    assert status.state == JobState.CANCELED
    assert time.monotonic() - started < 10


def test_cancel_pending_job(lsf):
    provider = lsf(pend_s=1)
    external_id = provider.submit(no_channel_spec(command=["true"]), None, "kc-0123456789ab")
    provider.cancel(external_id)
    assert wait_for(provider, external_id, TERMINAL).state == JobState.CANCELED


def test_lsf_run_limit_is_walltime_exceeded(lsf):
    provider = lsf(runlimit_s=0.5)
    external_id = provider.submit(no_channel_spec(command=["sleep", "300"]), None, "kc-0123456789ab")
    status = wait_for(provider, external_id, TERMINAL)
    assert status.state == JobState.FAILED and status.failure_reason == FailureReason.WALLTIME_EXCEEDED


def test_rejected_submission_leaves_nothing_behind(lsf, monkeypatch):
    provider = lsf()
    monkeypatch.setattr(
        provider, "bsub_arguments", lambda spec, job_dir, job_name: ["bsub", "-q", "short", "-o", "/dev/null", "true"]
    )
    with pytest.raises(ProviderError, match="memory"):
        provider.submit(no_channel_spec(), None, "kc-0123456789ab")
    assert not (Path(provider.config.job_root) / "kc-0123456789ab").exists()


def test_unknown_queue_is_an_error(lsf):
    provider = lsf()
    provider.config.queues["cpu-default"] = "nope"
    with pytest.raises(ProviderError, match="No such queue"):
        provider.submit(no_channel_spec(), None, "kc-0123456789ab")
    assert provider.healthy() is False


def test_healthy(lsf):
    assert lsf().healthy() is True


def test_bad_image_fails_with_apptainers_message(lsf):
    provider = lsf()
    job = no_channel_spec(command=["true"])
    provider.job_script = lambda spec, job_dir: LsfProvider.job_script(provider, spec, job_dir).replace(
        "docker://", "oras://"
    )
    external_id = provider.submit(job, None, "kc-0123456789ab")
    status = wait_for(provider, external_id, TERMINAL)
    assert status.state == JobState.FAILED and status.exit_code == 255
    assert "FATAL" in provider.logs(external_id, None, 10_000).data


def test_logs_page_without_splitting_characters(lsf):
    provider = lsf()
    text = "äöü€ line\n" * 50
    job = no_channel_spec(command=["printf", "%s", text])
    external_id = provider.submit(job, None, "kc-0123456789ab")
    wait_for(provider, external_id, TERMINAL)
    collected, cursor = "", None
    for _ in range(1000):
        chunk = provider.logs(external_id, cursor, 7, finished=True)
        assert len(chunk.data.encode()) <= 7 or len(chunk.data) == 1
        assert "�" not in chunk.data
        collected += chunk.data
        cursor = chunk.next_cursor
        if chunk.eof:
            break
    assert collected.endswith(text)


def test_logs_of_a_running_job_are_not_eof(lsf):
    provider = lsf()
    external_id = provider.submit(
        no_channel_spec(command=["sh", "-c", "echo started; sleep 300"]), None, "kc-0123456789ab"
    )
    wait_for(provider, external_id, {JobState.RUNNING})
    deadline = time.monotonic() + 10
    chunk = provider.logs(external_id, None, 10_000)
    while "started" not in chunk.data and time.monotonic() < deadline:
        time.sleep(0.1)
        chunk = provider.logs(external_id, None, 10_000)
    assert "started" in chunk.data and not chunk.eof
    provider.cancel(external_id)


def run_with_outputs(provider, tmp_path, command):
    workdir = staged_workdir(tmp_path)
    external_id = provider.submit(spec(command=["sh", "-c", command]), workdir, "kc-0123456789ab")
    assert wait_for(provider, external_id, TERMINAL).state == JobState.SUCCEEDED
    return external_id, workdir


def test_outputs_with_subfolders_come_back(lsf, tmp_path):
    provider = lsf()
    external_id, workdir = run_with_outputs(
        provider, tmp_path, "mkdir -p /home/checksum/result/deep/er && echo x > /home/checksum/result/deep/er/f.txt"
    )
    provider.fetch_outputs(external_id, workdir, ["result"])
    assert (workdir / "outputs/result/deep/er/f.txt").read_text() == "x\n"
    assert not list(workdir.glob(".fetch-*"))


def test_symlink_in_outputs_is_refused(lsf, tmp_path):
    provider = lsf()
    external_id, workdir = run_with_outputs(provider, tmp_path, "ln -s /etc/passwd /home/checksum/result/leak")
    with pytest.raises(ProviderError, match="extracted"):
        provider.fetch_outputs(external_id, workdir, ["result"])
    assert not (workdir / "outputs/result/leak").exists()
    assert not list(workdir.glob(".fetch-*"))


def test_outputs_over_the_limit_are_refused(lsf, tmp_path):
    provider = lsf()
    provider.config.max_output_bytes = 50_000
    external_id, workdir = run_with_outputs(
        provider, tmp_path, "head -c 200000 /dev/zero > /home/checksum/result/big.bin"
    )
    with pytest.raises(ProviderError, match="exceed"):
        provider.fetch_outputs(external_id, workdir, ["result"])
    assert not (workdir / "outputs/result/big.bin").exists()


def test_fetching_twice_keeps_the_first_copy(lsf, tmp_path):
    provider = lsf()
    external_id, workdir = run_with_outputs(provider, tmp_path, "echo once > /home/checksum/result/r.txt")
    provider.fetch_outputs(external_id, workdir, ["result"])
    provider.fetch_outputs(external_id, workdir, ["result"])
    assert (workdir / "outputs/result/r.txt").read_text() == "once\n"


def test_fetching_from_a_cleaned_job_is_an_error(lsf, tmp_path):
    provider = lsf()
    external_id, workdir = run_with_outputs(provider, tmp_path, "true")
    provider.cleanup(external_id)
    with pytest.raises(ProviderError, match="fetching outputs"):
        provider.fetch_outputs(external_id, workdir, ["result"])


def lsf_settings(**overrides):
    settings = {"queues": {"cpu-default": "short"}, "job_root": "/cluster/jobs"}
    settings.update(overrides)
    return settings


@pytest.mark.parametrize(
    "overrides",
    [
        {"job_root": "relative/jobs"},
        {"job_root": "/"},
        {"job_root": "/cluster/../etc"},
        {"job_root": "/cluster/jobs; rm -rf ~"},
        {"queues": {}},
        {"queues": {"cpu-default": "short; bkill 0"}},
        {"queues": {"cpu-default": "-q"}},
        {"profile_script": "~/profile.lsf"},
        {"apptainer_binary": "apptainer --bind /:/host"},
        {"apptainer_cache_dir": "relative/cache"},
        {"apptainer_cache_dir": "/"},
        {"apptainer_cache_dir": "/data/../etc"},
        {"apptainer_cache_dir": "/data/cache; rm -rf ~"},
        {"unexpected": True},
    ],
)
def test_bad_lsf_settings_are_rejected(overrides):
    with pytest.raises(ValidationError):
        LsfConfig(**lsf_settings(**overrides))


def test_provider_type_lsf_needs_settings():
    with pytest.raises(ValidationError, match="lsf settings"):
        ProviderConfig(type="lsf")


def test_every_profile_needs_a_queue(tmp_path):
    with pytest.raises(ValidationError, match="cpu-default"):
        make_config(tmp_path, provider={"type": "lsf", "lsf": lsf_settings(queues={"other": "short"})})
    config = make_config(tmp_path, provider={"type": "lsf", "lsf": lsf_settings()})
    assert isinstance(config, GatewayConfig)


def test_build_provider():
    local = build_provider(ProviderConfig(type="lsf", lsf=lsf_settings()))
    assert isinstance(local, LsfProvider) and local.ssh is None
    remote = build_provider(ProviderConfig(type="lsf", lsf=lsf_settings(ssh=SSH_CONFIG.model_dump())))
    assert isinstance(remote.ssh, SshTransport)


def test_example_config_parses():
    example = Path(__file__).resolve().parents[2] / "gateway.lsf.example.yaml"
    config = load_gateway_config(example)
    assert config.provider.lsf.queues["cpu-default"] == "short"
    assert config.provider.lsf.ssh is not None and config.provider.lsf.monitor is None


def with_workdir(workdir, **overrides):
    return spec(runtime={"type": "container", "image": IMAGE, "workdir": workdir}, **overrides)


def test_workdir_becomes_pwd():
    provider, _ = recorded_provider()
    line = run_line(provider.job_script(with_workdir("/kaapana/app"), "/j"))
    assert line[line.index("--pwd") + 1] == "/kaapana/app"
    assert "--pwd" not in run_line(provider.job_script(spec(), "/j"))


def test_relative_command_needs_the_workdir(lsf, tmp_path):
    provider = lsf()
    workdir = staged_workdir(tmp_path)
    external_id = provider.submit(spec(command=["cat", "a.txt"]), workdir, "kc-0123456789ab")
    assert wait_for(provider, external_id, TERMINAL).state == JobState.FAILED
    assert "No such file" in provider.logs(external_id, None, 10_000).data

    external_id = provider.submit(
        with_workdir("/home/checksum/data", command=["cat", "a.txt"]), workdir, "kc-0123456789ac"
    )
    assert wait_for(provider, external_id, TERMINAL).state == JobState.SUCCEEDED
    assert "alpha" in provider.logs(external_id, None, 10_000).data


def test_network_isolation_can_be_turned_off():
    provider, _ = recorded_provider()
    provider.config = provider.config.model_copy(update={"isolate_network": False})
    line = run_line(provider.job_script(spec(), "/j"))
    assert "--net" not in line and "--network" not in line


def test_container_gets_a_writable_tmpfs_unless_turned_off():
    provider, _ = recorded_provider()
    assert run_line(provider.job_script(spec(), "/j"))[7] == "--writable-tmpfs"
    provider.config = provider.config.model_copy(update={"writable_tmpfs": False})
    assert "--writable-tmpfs" not in run_line(provider.job_script(spec(), "/j"))


def test_submission_whose_answer_got_lost_can_be_abandoned(tmp_path):
    config = make_fake_lsf(tmp_path / "cluster", pend_s=10)

    def answer_lost(args, **kwargs):
        result = subprocess.run(args, **kwargs)
        if "bsub" in args[-1]:
            raise subprocess.TimeoutExpired(args, 1)
        return result

    provider = LsfProvider(config, runner=answer_lost)
    with pytest.raises(ProviderError, match="bsub failed"):
        provider.submit(no_channel_spec(command=["true"]), None, "kc-0123456789ab")
    job_dir = Path(config.job_root) / "kc-0123456789ab"
    assert job_dir.is_dir()

    provider.abandon("kc-0123456789ab")
    provider.abandon("kc-0123456789ab")
    assert not job_dir.exists()
    bkills = [call for call in lsf_calls(config) if call[0] == "bkill"]
    assert bkills[0] == ["bkill", "-J", "kc-0123456789ab", "0"]
    state = Path(config.profile_script).parent / "lsf-state"
    assert (state / "1000.killed").exists()
    with pytest.raises(ProviderError, match="unexpected job name"):
        provider.abandon("kc-1; rm -rf /")


@pytest.mark.parametrize("cursor", ["abc", "-1", "1.5"])
def test_invalid_log_cursor_is_refused(cursor):
    provider, runner = recorded_provider()
    with pytest.raises(InvalidCursor):
        provider.logs("kc-0123456789ab.55511636", cursor, 10)
    assert runner.calls == []
