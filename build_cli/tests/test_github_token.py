import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

from build_cli.build import BuildConfig
from build_cli.container.container import GITHUB_TOKEN_SECRET_ID
from factories import container
from helpers import make_config


def build_call(config: BuildConfig, tmp_path: Path):
    image = container("os-dashboards")
    image.dockerfile = tmp_path / "Dockerfile"
    image.build_ignore = False
    with patch("build_cli.container.container.run") as run:
        run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        image.build(config)
    return run.call_args


def test_build_passes_token_as_git_auth_secret(tmp_path):
    config = make_config(build_dir=tmp_path, cache_from=False, github_token="ghp_secret\n", log_level="INFO")
    call = build_call(config, tmp_path)
    command = call.args[0]
    index = command.index("--secret")
    assert command[index + 1] == f"id={GITHUB_TOKEN_SECRET_ID}"
    assert call.kwargs["env"][GITHUB_TOKEN_SECRET_ID] == "ghp_secret"
    assert "ghp_secret" not in " ".join(command)


def test_build_without_token_has_no_secret(tmp_path):
    config = make_config(build_dir=tmp_path, cache_from=False, github_token=None, log_level="INFO")
    call = build_call(config, tmp_path)
    assert "--secret" not in call.args[0]
    assert GITHUB_TOKEN_SECRET_ID not in call.kwargs["env"]


def test_build_with_blank_token_has_no_secret(tmp_path):
    config = make_config(build_dir=tmp_path, cache_from=False, github_token="  \n", log_level="INFO")
    assert "--secret" not in build_call(config, tmp_path).args[0]


def test_token_is_not_logged():
    logger = MagicMock()
    make_config(github_token="ghp_secret").log_self(logger)
    logged = " ".join(str(call.args) for call in logger.info.call_args_list)
    assert "ghp_secret" not in logged
