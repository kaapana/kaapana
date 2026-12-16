import json

import pytest
from app.helm import HelmError, HelmFailureReason, HelmReleaseState, HelmReleaseStatus, HelmResult, cli
from typer.testing import CliRunner

from tests.fake_helm_module import Call
from tests.helpers import CHART, CHART_FILES

runner = CliRunner()

SUCCEEDED = HelmResult(ok=True, message="", manifest="kind: ConfigMap\n")
FAILED = HelmResult(ok=False, message="helm rejects the chart.", reason=HelmFailureReason.UNKNOWN)
NO_ANSWER = HelmError("helm did not finish within 300 seconds.")
DEPLOYED = HelmReleaseState(status=HelmReleaseStatus.DEPLOYED, revision=2, manifest="kind: ConfigMap\n")


@pytest.fixture
def helm(helm, monkeypatch):
    """The command-line tool creates its own Helm, so the fake has to take the place of the class."""
    monkeypatch.setattr(cli, "Helm", lambda: helm)
    return helm


@pytest.fixture
def values_file(tmp_path):
    path = tmp_path / "values.yaml"
    path.write_text("message: hello\n")
    return path


def test_install_calls_the_helm_module(helm):
    result = runner.invoke(cli.app, ["install", "demo", str(CHART), "project-1"])

    assert result.exit_code == 0
    assert helm.calls == [
        Call(
            "install",
            release="demo",
            chart=CHART,
            namespace="project-1",
            values=None,
            timeout_s=None,
            chart_files=CHART_FILES,
        )
    ]


def test_install_passes_the_values_file_and_the_time_limit_on(helm, values_file):
    result = runner.invoke(
        cli.app, ["install", "demo", str(CHART), "project-1", "--values", str(values_file), "--timeout", "5"]
    )

    assert result.exit_code == 0
    assert helm.calls == [
        Call(
            "install",
            release="demo",
            chart=CHART,
            namespace="project-1",
            values={"message": "hello"},
            timeout_s=5,
            chart_files=CHART_FILES,
        )
    ]


def test_install_prints_the_result(helm):
    helm.results["install"] = SUCCEEDED

    result = runner.invoke(cli.app, ["install", "demo", str(CHART), "project-1"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == SUCCEEDED.model_dump()


def test_install_prints_a_failed_result_and_exits_with_1(helm):
    helm.results["install"] = FAILED

    result = runner.invoke(cli.app, ["install", "demo", str(CHART), "project-1"])

    assert result.exit_code == 1
    assert json.loads(result.stdout) == FAILED.model_dump()


def test_install_shows_the_error_when_helm_gives_no_answer(helm):
    helm.errors["install"] = NO_ANSWER

    result = runner.invoke(cli.app, ["install", "demo", str(CHART), "project-1"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "Error: helm did not finish within 300 seconds.\n"


def test_upgrade_calls_the_helm_module(helm):
    helm.releases["demo", "project-1"] = DEPLOYED

    result = runner.invoke(cli.app, ["upgrade", "demo", str(CHART), "project-1"])

    assert result.exit_code == 0
    assert helm.calls == [
        Call(
            "upgrade",
            release="demo",
            chart=CHART,
            namespace="project-1",
            values=None,
            timeout_s=None,
            chart_files=CHART_FILES,
        )
    ]


def test_upgrade_passes_the_values_file_and_the_time_limit_on(helm, values_file):
    helm.releases["demo", "project-1"] = DEPLOYED

    result = runner.invoke(
        cli.app, ["upgrade", "demo", str(CHART), "project-1", "--values", str(values_file), "--timeout", "5"]
    )

    assert result.exit_code == 0
    assert helm.calls == [
        Call(
            "upgrade",
            release="demo",
            chart=CHART,
            namespace="project-1",
            values={"message": "hello"},
            timeout_s=5,
            chart_files=CHART_FILES,
        )
    ]


def test_upgrade_prints_the_result(helm):
    helm.results["upgrade"] = SUCCEEDED

    result = runner.invoke(cli.app, ["upgrade", "demo", str(CHART), "project-1"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == SUCCEEDED.model_dump()


def test_upgrade_prints_a_failed_result_and_exits_with_1(helm):
    helm.results["upgrade"] = FAILED

    result = runner.invoke(cli.app, ["upgrade", "demo", str(CHART), "project-1"])

    assert result.exit_code == 1
    assert json.loads(result.stdout) == FAILED.model_dump()


def test_upgrade_shows_the_error_when_helm_gives_no_answer(helm):
    helm.errors["upgrade"] = NO_ANSWER

    result = runner.invoke(cli.app, ["upgrade", "demo", str(CHART), "project-1"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "Error: helm did not finish within 300 seconds.\n"


def test_dry_run_calls_the_helm_module(helm):
    result = runner.invoke(cli.app, ["dry-run", "demo", str(CHART), "project-1"])

    assert result.exit_code == 0
    assert helm.calls == [
        Call(
            "dry_run",
            release="demo",
            chart=CHART,
            namespace="project-1",
            values=None,
            timeout_s=None,
            chart_files=CHART_FILES,
        )
    ]


def test_dry_run_passes_the_values_file_and_the_time_limit_on(helm, values_file):
    result = runner.invoke(
        cli.app, ["dry-run", "demo", str(CHART), "project-1", "--values", str(values_file), "--timeout", "5"]
    )

    assert result.exit_code == 0
    assert helm.calls == [
        Call(
            "dry_run",
            release="demo",
            chart=CHART,
            namespace="project-1",
            values={"message": "hello"},
            timeout_s=5,
            chart_files=CHART_FILES,
        )
    ]


def test_dry_run_prints_the_result(helm):
    helm.results["dry_run"] = SUCCEEDED

    result = runner.invoke(cli.app, ["dry-run", "demo", str(CHART), "project-1"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == SUCCEEDED.model_dump()


def test_dry_run_prints_a_failed_result_and_exits_with_1(helm):
    helm.results["dry_run"] = FAILED

    result = runner.invoke(cli.app, ["dry-run", "demo", str(CHART), "project-1"])

    assert result.exit_code == 1
    assert json.loads(result.stdout) == FAILED.model_dump()


def test_dry_run_shows_the_error_when_helm_gives_no_answer(helm):
    helm.errors["dry_run"] = NO_ANSWER

    result = runner.invoke(cli.app, ["dry-run", "demo", str(CHART), "project-1"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "Error: helm did not finish within 300 seconds.\n"


def test_lint_calls_the_helm_module(helm):
    result = runner.invoke(cli.app, ["lint", str(CHART)])

    assert result.exit_code == 0
    assert helm.calls == [
        Call(
            "lint",
            release=None,
            chart=CHART,
            namespace=None,
            values=None,
            timeout_s=None,
            chart_files=CHART_FILES,
        )
    ]


def test_lint_passes_the_values_file_and_the_time_limit_on(helm, values_file):
    result = runner.invoke(cli.app, ["lint", str(CHART), "--values", str(values_file), "--timeout", "5"])

    assert result.exit_code == 0
    assert helm.calls == [
        Call(
            "lint",
            release=None,
            chart=CHART,
            namespace=None,
            values={"message": "hello"},
            timeout_s=5,
            chart_files=CHART_FILES,
        )
    ]


def test_lint_prints_the_result(helm):
    helm.results["lint"] = SUCCEEDED

    result = runner.invoke(cli.app, ["lint", str(CHART)])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == SUCCEEDED.model_dump()


def test_lint_prints_a_failed_result_and_exits_with_1(helm):
    helm.results["lint"] = FAILED

    result = runner.invoke(cli.app, ["lint", str(CHART)])

    assert result.exit_code == 1
    assert json.loads(result.stdout) == FAILED.model_dump()


def test_lint_shows_the_error_when_helm_gives_no_answer(helm):
    helm.errors["lint"] = NO_ANSWER

    result = runner.invoke(cli.app, ["lint", str(CHART)])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "Error: helm did not finish within 300 seconds.\n"


def test_uninstall_calls_the_helm_module(helm):
    result = runner.invoke(cli.app, ["uninstall", "demo", "project-1"])

    assert result.exit_code == 0
    assert helm.calls == [
        Call(
            "uninstall",
            release="demo",
            chart=None,
            namespace="project-1",
            values=None,
            timeout_s=None,
            chart_files=None,
        )
    ]


def test_uninstall_passes_the_time_limit_on(helm):
    result = runner.invoke(cli.app, ["uninstall", "demo", "project-1", "--timeout", "5"])

    assert result.exit_code == 0
    assert helm.calls[0].timeout_s == 5


def test_uninstall_prints_the_result(helm):
    helm.results["uninstall"] = SUCCEEDED

    result = runner.invoke(cli.app, ["uninstall", "demo", "project-1"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == SUCCEEDED.model_dump()


def test_uninstall_prints_a_failed_result_and_exits_with_1(helm):
    helm.results["uninstall"] = FAILED

    result = runner.invoke(cli.app, ["uninstall", "demo", "project-1"])

    assert result.exit_code == 1
    assert json.loads(result.stdout) == FAILED.model_dump()


def test_uninstall_shows_the_error_when_helm_gives_no_answer(helm):
    helm.errors["uninstall"] = NO_ANSWER

    result = runner.invoke(cli.app, ["uninstall", "demo", "project-1"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "Error: helm did not finish within 300 seconds.\n"


def test_status_calls_the_helm_module(helm):
    helm.releases["demo", "project-1"] = DEPLOYED

    result = runner.invoke(cli.app, ["status", "demo", "project-1"])

    assert result.exit_code == 0
    assert helm.calls == [
        Call(
            "status",
            release="demo",
            chart=None,
            namespace="project-1",
            values=None,
            timeout_s=None,
            chart_files=None,
        )
    ]


def test_status_passes_the_time_limit_on(helm):
    helm.releases["demo", "project-1"] = DEPLOYED

    result = runner.invoke(cli.app, ["status", "demo", "project-1", "--timeout", "5"])

    assert result.exit_code == 0
    assert helm.calls[0].timeout_s == 5


def test_status_prints_the_state_of_the_release(helm):
    helm.releases["demo", "project-1"] = DEPLOYED

    result = runner.invoke(cli.app, ["status", "demo", "project-1"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == DEPLOYED.model_dump(mode="json")


def test_status_of_a_release_that_does_not_exist_exits_with_1(helm):
    result = runner.invoke(cli.app, ["status", "demo", "project-1"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "The release demo does not exist in project-1.\n"


def test_status_shows_the_error_when_helm_gives_no_answer(helm):
    helm.errors["status"] = NO_ANSWER

    result = runner.invoke(cli.app, ["status", "demo", "project-1"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "Error: helm did not finish within 300 seconds.\n"
