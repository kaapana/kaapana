"""kaapana-build's --pull-base-images and --no-cache: off, the build command is
unchanged; on, each external base image is pulled once before the builds and a
failed pull stops the build."""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "build_cli"))

from build_cli.build import BuildConfig, BuildState, IssueTracker  # noqa: E402
from build_cli.container import Container, ContainerHelper  # noqa: E402
from build_cli.container import container as container_module  # noqa: E402
from build_cli.utils import GitUtils  # noqa: E402

PROXY = "http://proxy.example.org:3128"
REGISTRY = "registry.example.org/project"


def make_config(tmp_path: Path, **overrides) -> BuildConfig:
    (tmp_path / "platforms").mkdir(exist_ok=True)
    values = dict(
        default_registry=REGISTRY,
        registry_username="",
        registry_password="",
        build_dir=tmp_path / "build",
        kaapana_dir=tmp_path,
        container_engine="docker",
        exit_on_error=True,
        log_level="INFO",
        enable_linting=True,
        parallel_processes=1,
        build_only=False,
        http_proxy=PROXY,
        push_to_microk8s=False,
        create_offline_installation=False,
        platform_filter="kaapana-admin-chart",
        vulnerability_scan=False,
        vulnerability_severity_level="CRITICAL,HIGH",
        configuration_check=False,
        configuration_check_severity_level="CRITICAL,HIGH",
        enable_image_stats=False,
        create_sboms=False,
    )
    values.update(overrides)
    return BuildConfig(**values)


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch):
    # ContainerHelper and IssueTracker keep class-level state across tests.
    monkeypatch.setattr(IssueTracker, "issues", [])
    monkeypatch.setattr(ContainerHelper, "_build_config", None)
    monkeypatch.setattr(ContainerHelper, "_build_state", None)
    monkeypatch.setattr(
        GitUtils, "get_repo_info", staticmethod(lambda repo_dir: ("1.0.0",))
    )


def write_dockerfile(root: Path, name: str, text: str) -> Path:
    path = root / name / "Dockerfile"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    return path


class Recorder:
    """Stands in for subprocess.run; fails the commands named in fail_on."""

    def __init__(self, fail_on=()):
        self.commands = []
        self.fail_on = set(fail_on)

    def __call__(self, command, *args, **kwargs):
        self.commands.append(list(command))
        code = 1 if command[-1] in self.fail_on else 0
        stderr = f"pull access denied for {command[-1]}" if code else ""
        return subprocess.CompletedProcess(command, code, stdout="", stderr=stderr)


def build_command(tmp_path, monkeypatch, **overrides):
    config = make_config(tmp_path, **overrides)
    dockerfile = write_dockerfile(
        tmp_path, "app", "FROM ubuntu:24.04\nLABEL IMAGE=app\n"
    )
    container = Container.from_dockerfile(dockerfile, build_config=config)
    container.cache_from_images = [f"{REGISTRY}/app:latest"]
    recorder = Recorder()
    monkeypatch.setattr(container_module, "run", recorder)
    container.build(config)
    return recorder.commands, dockerfile


def test_options_off_build_command_is_unchanged(tmp_path, monkeypatch):
    commands, dockerfile = build_command(tmp_path, monkeypatch)

    assert commands == [
        [
            "docker",
            "build",
            "--build-arg",
            f"http_proxy={PROXY}",
            "--build-arg",
            f"https_proxy={PROXY}",
            "--build-arg",
            "BUILDKIT_INLINE_CACHE=1",
            "-t",
            f"{REGISTRY}/app:1.0.0",
            "-f",
            str(dockerfile),
            ".",
        ]
    ]


def test_no_cache_adds_flag_and_skips_cache_sources(tmp_path, monkeypatch):
    commands, _ = build_command(
        tmp_path, monkeypatch, no_cache=True, cache_from_tag="latest"
    )

    assert len(commands) == 1, "no cache image may be pulled with --no-cache"
    assert commands[0][:3] == ["docker", "build", "--no-cache"]
    assert "--cache-from" not in commands[0]


def selected_containers(tmp_path, config):
    """Containers parsed from Dockerfiles as kaapana-build does, minus one that
    is not selected for this build."""
    dockerfiles = {
        "base-python": write_dockerfile(
            tmp_path,
            "base-python",
            "FROM docker.io/library/ubuntu:24.04\n"
            "LABEL REGISTRY=local-only\nLABEL IMAGE=base-python\n",
        ),
        "app-a": write_dockerfile(
            tmp_path,
            "app-a",
            "FROM local-only/base-python:latest\nLABEL IMAGE=app-a\n",
        ),
        "app-multistage": write_dockerfile(
            tmp_path,
            "app-multistage",
            "FROM docker.io/library/node:20-alpine AS build-stage\n"
            "FROM docker.io/library/ubuntu:24.04\n"
            "COPY --from=build-stage /app /app\nLABEL IMAGE=app-multistage\n",
        ),
        "app-args": write_dockerfile(
            tmp_path,
            "app-args",
            "ARG PYTHON_VERSION=3.12\nARG RUNTIME_IMAGE\n"
            "FROM python:${PYTHON_VERSION}-slim AS build\n"
            "FROM ${RUNTIME_IMAGE}\nLABEL IMAGE=app-args\n",
        ),
        "app-ignored": write_dockerfile(
            tmp_path,
            "app-ignored",
            "FROM busybox:1.36\nLABEL IMAGE=app-ignored\nLABEL BUILD_IGNORE=true\n",
        ),
        "app-not-selected": write_dockerfile(
            tmp_path,
            "app-not-selected",
            "FROM alpine:3.20\nLABEL IMAGE=app-not-selected\n",
        ),
    }
    state = BuildState(started_at=0)
    ContainerHelper.init(build_config=config, build_state=state)
    for dockerfile in dockerfiles.values():
        state.add_container(Container.from_dockerfile(dockerfile, build_config=config))
    ContainerHelper.resolve_base_images_into_container()
    return {c for c in state.containers_available if c.image_name != "app-not-selected"}


def pulls(commands):
    return [c[-1] for c in commands if c[:2] == ["docker", "pull"]]


def test_pull_takes_each_external_base_once(tmp_path, monkeypatch):
    config = make_config(tmp_path, pull_base_images=True)
    containers = selected_containers(tmp_path, config)
    recorder = Recorder()
    monkeypatch.setattr(subprocess, "run", recorder)

    ContainerHelper.pull_base_images(containers)

    # Not pulled: local-only/base-python (built in this run), the "AS <stage>"
    # names, the unresolved ${RUNTIME_IMAGE}, the build-ignored and the unselected
    # image. FROM scratch and FROM <stage> never get this far: the Dockerfile
    # parser rejects a reference without tag (BaseImage.from_tag).
    assert pulls(recorder.commands) == [
        "docker.io/library/node:20-alpine",
        "docker.io/library/ubuntu:24.04",
        "python:3.12-slim",
    ]
    assert len(recorder.commands) == 3


@pytest.mark.parametrize("exit_on_error", [True, False])
def test_failed_pull_stops_the_build(tmp_path, monkeypatch, exit_on_error):
    config = make_config(tmp_path, pull_base_images=True, exit_on_error=exit_on_error)
    containers = selected_containers(tmp_path, config)
    recorder = Recorder(fail_on={"docker.io/library/node:20-alpine"})
    monkeypatch.setattr(subprocess, "run", recorder)

    with pytest.raises(SystemExit) as stopped:
        ContainerHelper.pull_base_images(containers)

    assert stopped.value.code == 1
    assert pulls(recorder.commands) == ["docker.io/library/node:20-alpine"]
    [issue] = IssueTracker.issues
    assert issue.name == "docker.io/library/node:20-alpine"
    assert issue.level == "FATAL"
    assert "ERROR: pull access denied for docker.io/library/node:20-alpine" in (
        issue.output
    )
