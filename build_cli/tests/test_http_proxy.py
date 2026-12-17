import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from build_cli.build import BuildConfig  # noqa: F401
from build_cli.container import ContainerHelper
from factories import container
from helpers import make_config

PROXY = "http://proxy.example:3128"
PROXY_VARS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")


def build_env(config: BuildConfig, tmp_path: Path) -> dict:
    image = container("os-dashboards")
    image.dockerfile = tmp_path / "Dockerfile"
    image.build_ignore = False
    with (
        patch.dict("os.environ", {}, clear=True),
        patch("build_cli.container.container.run") as run,
    ):
        run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        image.build(config)
    return run.call_args.kwargs["env"]


def test_podman_build_gets_proxy_env(tmp_path):
    config = make_config(
        build_dir=tmp_path, cache_from=False, container_engine="podman", http_proxy=PROXY, log_level="INFO"
    )
    env = build_env(config, tmp_path)
    assert all(env[proxy_var] == PROXY for proxy_var in PROXY_VARS)


def test_docker_build_gets_no_proxy_env(tmp_path):
    config = make_config(build_dir=tmp_path, cache_from=False, http_proxy=PROXY, log_level="INFO")
    env = build_env(config, tmp_path)
    assert not any(proxy_var in env for proxy_var in PROXY_VARS)


def verify_daemon_proxy(config: BuildConfig, daemon_proxy: str):
    with (
        patch.object(ContainerHelper, "_build_config", config),
        patch("build_cli.container.container_helper.CommandUtils.run") as run,
    ):
        run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=f"{daemon_proxy}\n", stderr="")
        ContainerHelper.verify_daemon_proxy()
    return run


def test_missing_daemon_proxy_stops_the_build():
    with pytest.raises(SystemExit):
        verify_daemon_proxy(make_config(cache_from=False, http_proxy=PROXY, exit_on_error=True), "")


def test_configured_daemon_proxy_passes():
    verify_daemon_proxy(make_config(cache_from=False, http_proxy=PROXY, exit_on_error=True), PROXY)


@pytest.mark.parametrize(
    "settings",
    [
        {"http_proxy": None},
        {"http_proxy": PROXY, "cache_from": True},
        {"http_proxy": PROXY, "container_engine": "podman"},
    ],
)
def test_daemon_proxy_is_not_checked(settings):
    config = make_config(**{"cache_from": False, "exit_on_error": True, **settings})
    assert not verify_daemon_proxy(config, "").called
