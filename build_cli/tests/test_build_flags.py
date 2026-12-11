import click
import pytest
from build_cli.cli import check_extension_collection_charts, check_removed_env_vars
from factories import container
from helpers import make_config

SCAN_FLAGS = ("configuration_check", "create_sboms", "vulnerability_scan", "offline_packages_scan")
NO_SCAN = dict.fromkeys(SCAN_FLAGS, False)

LINT_ONLY = dict(lint_charts_strict=True, package_charts=False, build_containers=False, push=False)
CHARTS_ONLY = dict(build_containers=False)
SCAN_JOB = dict(lint_charts=False, package_charts=False, build_containers=False, push=False, vulnerability_scan=True)
NO_PUSH = dict(push=False)


DEFAULTS = dict(
    lint_charts=True,
    lint_charts_strict=False,
    changed_files=[],
    package_charts=True,
    build_containers=True,
    push=True,
    registry_login=True,
    create_offline_installation=False,
    publish_offline_installer=False,
    export_platform_images_tarball=True,
)


def config(**flags):
    return make_config(**DEFAULTS | NO_SCAN | flags)


@pytest.mark.parametrize(
    ("flags", "collects", "selects", "engine", "login"),
    [
        ({}, True, True, True, True),
        (NO_PUSH, True, True, True, False),
        (LINT_ONLY, False, False, False, False),
        (CHARTS_ONLY, True, False, True, True),
        (SCAN_JOB, True, True, True, True),
        (dict(SCAN_JOB, registry_login=False), True, True, False, False),
        (dict(CHARTS_ONLY, push=False, registry_login=False), True, False, False, False),
    ],
    ids=["default", "no-push", "lint-only", "charts-only", "scan-job", "scan-job-no-login", "package-only"],
)
def test_derived_steps(flags, collects, selects, engine, login):
    c = config(**flags)

    assert c.collects_containers is collects
    assert c.selects_containers is selects
    assert c.needs_container_engine is engine
    assert c.logs_in_to_registry is login


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (dict(lint_charts=False, lint_charts_strict=True), "--lint-charts-strict"),
        (dict(changed_files=["a.yaml"]), "--changed-file"),
        (dict(publish_offline_installer=True, create_offline_installation=False), "--publish-offline-installer"),
        (dict(publish_offline_installer=True, create_offline_installation=True, push=False), "--no-push"),
        (dict(export_platform_images_tarball=False, create_offline_installation=False), "--no-export-platform-images"),
        (dict(create_offline_installation=True, build_containers=False), "--no-build-containers"),
        (
            dict(create_offline_installation=True, publish_offline_installer=True, build_containers=False),
            "--no-build-containers",
        ),
    ],
)
def test_rejects_flag_combinations_without_a_meaning(flags, message):
    errors = config(**flags).flag_errors()

    assert len(errors) == 1
    assert message in errors[0]


def test_accepts_the_flags_of_the_pre_commit_hook():
    assert config(**LINT_ONLY, changed_files=["a.yaml"]).flag_errors() == []


def test_removed_env_vars_are_rejected(monkeypatch):
    monkeypatch.setenv("BUILD_ONLY", "true")
    monkeypatch.setenv("NO_LOGIN", "false")

    with pytest.raises(click.UsageError, match="BUILD_ONLY, NO_LOGIN"):
        check_removed_env_vars()


def test_current_env_vars_are_accepted(monkeypatch):
    monkeypatch.setenv("PUSH", "false")

    check_removed_env_vars()


def test_extension_collection_needs_packaged_charts():
    selected = {container("kaapana-extension-collection")}

    with pytest.raises(click.UsageError, match="--no-package-charts"):
        check_extension_collection_charts(config(package_charts=False), selected)


def test_other_containers_build_without_packaged_charts():
    check_extension_collection_charts(config(package_charts=False), {container("dummy")})


def test_scan_job_selects_the_extension_collection_without_packaged_charts():
    check_extension_collection_charts(config(**SCAN_JOB), {container("kaapana-extension-collection")})
