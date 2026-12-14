"""--pull-base-images and --no-cache: off, the build is unchanged; on, each external base image
is pulled once before the builds (in cache mode each build gets --pull instead), a failed pull
stops the build, and builds skip the layer cache."""

import subprocess
from unittest.mock import patch

import pytest
from build_cli.container import BaseImage, ContainerHelper
from factories import container
from helpers import make_config


def base(tag: str, local: bool = False) -> BaseImage:
    name, version = tag.rsplit("/", 1)[-1].split(":")
    return BaseImage(tag=tag, registry="", project="", image_name=name, version=version, local_image=local)


@pytest.mark.parametrize("no_cache", [False, True])
def test_no_cache_flag_reaches_the_build_command(tmp_path, no_cache):
    image = container("app")
    image.dockerfile = tmp_path / "Dockerfile"
    image.build_ignore = False
    config = make_config(build_dir=tmp_path, cache_from=False, log_level="INFO", no_cache=no_cache)
    with patch("build_cli.container.container.run") as run:
        run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        image.build(config)
    assert ("--no-cache" in run.call_args.args[0]) is no_cache


@pytest.mark.parametrize(
    ("pull_base_images", "cache_from", "expected"),
    [(False, True, False), (True, False, False), (True, True, True)],
)
def test_pull_flag_reaches_the_build_command_only_in_cache_mode(tmp_path, pull_base_images, cache_from, expected):
    image = container("app")
    image.dockerfile = tmp_path / "Dockerfile"
    image.build_ignore = False
    config = make_config(
        build_dir=tmp_path, cache_from=cache_from, build_only=True, log_level="INFO", pull_base_images=pull_base_images
    )
    with patch("build_cli.container.container.run") as run:
        run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        image.build(config)
    assert ("--pull" in run.call_args.args[0]) is expected


def pull(containers, failing=()):
    pulled = []

    def fake_run(command, **_):
        pulled.append(command[-1])
        code = 1 if command[-1] in failing else 0
        return subprocess.CompletedProcess(command, code, stdout="", stderr="pull access denied" if code else "")

    with (
        patch.object(ContainerHelper, "_build_config", make_config(exit_on_error=False)),
        patch("build_cli.container.container_helper.CommandUtils.run", side_effect=fake_run),
    ):
        ContainerHelper.pull_base_images(containers)
    return pulled


def test_each_external_base_image_is_pulled_once():
    ubuntu = base("ubuntu:24.04")
    python = base("python:3.12-slim")
    local = base("local-only/base-python-cpu:latest", local=True)
    ignored = container("ignored", [base("debian:13")])
    ignored.build_ignore = True

    pulled = pull({container("a", [ubuntu, local]), container("b", [ubuntu, python]), ignored})

    assert pulled == ["python:3.12-slim", "ubuntu:24.04"]


def test_failed_pull_stops_the_build():
    with pytest.raises(SystemExit):
        pull({container("a", [base("ubuntu:24.04")])}, failing={"ubuntu:24.04"})
