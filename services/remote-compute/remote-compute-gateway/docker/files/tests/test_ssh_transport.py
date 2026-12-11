import shlex
import subprocess

import pytest
from app.config import ProviderConfig, SshConfig
from app.providers import build_provider
from app.providers.base import ProviderError
from app.providers.docker import DockerProvider
from app.providers.ssh import SshTransport
from conftest import IMAGE, make_spec
from pydantic import ValidationError
from remote_compute_contract import JobSpec


class FakeSsh:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.calls = []
        self.result = subprocess.CompletedProcess([], returncode, stdout, stderr)

    def __call__(self, args, **kwargs):
        assert isinstance(args, list) and not kwargs.get("shell")
        self.calls.append(args)
        if not kwargs.get("text") and isinstance(self.result.stdout, str):
            return subprocess.CompletedProcess(
                [], self.result.returncode, self.result.stdout.encode(), self.result.stderr
            )
        return self.result

    def remote_command(self, call=0):
        return shlex.split(self.calls[call][-1])


def ssh_config(**overrides):
    config = {"host": "worker.example", "user": "kaapana", "key_file": "/k/id", "known_hosts_file": "/k/known"}
    config.update(overrides)
    return SshConfig(**config)


def no_channel_spec(**overrides):
    return JobSpec(**make_spec("stg_1", inputs=[], outputs=[], **overrides))


def provider(runner):
    return DockerProvider(runner=runner, ssh=SshTransport(ssh_config()))


def test_commands_go_through_ssh():
    ssh = FakeSsh()
    provider(ssh).submit(no_channel_spec(), None, "kc-1")

    args = ssh.calls[-1]
    assert args[0] == "ssh"
    assert "BatchMode=yes" in args and "StrictHostKeyChecking=yes" in args
    assert "UserKnownHostsFile=/k/known" in args
    assert args[args.index("-i") + 1] == "/k/id"
    assert args[-2] == "kaapana@worker.example"
    assert ssh.remote_command(0)[:3] == ["docker", "image", "inspect"]
    remote = ssh.remote_command(-1)
    assert remote[:2] == ["docker", "run"]
    assert remote[-5:] == ["python3", "--", IMAGE, "-u", "checksum.py"]


def test_values_reach_the_remote_shell_as_single_arguments():
    ssh = FakeSsh()
    hostile = "x; rm -rf / $(whoami)"
    provider(ssh).submit(no_channel_spec(env=[{"name": "NOTE", "value": hostile}]), None, "kc-1")
    assert f"NOTE={hostile}" in ssh.remote_command(-1)


def test_status_logs_and_cancel_run_remotely():
    ssh = FakeSsh(stdout='{"Status": "running"}')
    remote = provider(ssh)
    remote.status("kc-1")
    remote.logs("kc-1", None, 100)
    remote.cancel("kc-1")
    assert [ssh.remote_command(i)[1] for i in range(len(ssh.calls))] == ["inspect", "logs", "stop"]


def test_channels_are_refused_over_ssh():
    with pytest.raises(ProviderError, match="channels"):
        provider(FakeSsh()).validate(JobSpec(**make_spec("stg_1")))
    provider(FakeSsh()).validate(no_channel_spec())


def test_unreachable_host_fails_the_submission():
    ssh = FakeSsh(returncode=255, stderr="ssh: connect to host worker.example port 22: No route to host")
    with pytest.raises(ProviderError, match="No route to host"):
        provider(ssh).submit(no_channel_spec(), None, "kc-1")


@pytest.mark.parametrize("field, value", [("host", "-oProxyCommand=x"), ("user", "-l"), ("host", "a b")])
def test_option_like_host_or_user_is_rejected(field, value):
    with pytest.raises(ValidationError):
        ssh_config(**{field: value})


def test_build_provider_with_ssh():
    built = build_provider(ProviderConfig(type="docker", docker_ssh=ssh_config()))
    assert isinstance(built.ssh, SshTransport)
    assert build_provider(ProviderConfig(type="docker")).ssh is None
