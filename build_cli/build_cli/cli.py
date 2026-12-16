#!/usr/bin/env python3
import os
import sys
from pathlib import Path
from shutil import rmtree
from time import time

import click
import typer
from dotenv import load_dotenv

from build_cli.build import (
    BuildConfig,
    BuildHelper,
    BuildState,
    IssueTracker,
    OfflineInstallerHelper,
    SecurityScanner,
)
from build_cli.container import EXTENSION_COLLECTION_IMAGE, ContainerHelper
from build_cli.container.coordinator import BuildCoordinator
from build_cli.extension import ExtensionHelper
from build_cli.helm import HelmChartHelper
from build_cli.migrate_env import OLD_NAMES
from build_cli.utils.logger import get_logger, init_logger, set_console_level


def _find_kaapana_root(start: Path | None = None) -> Path | None:
    """Walk up from ``start`` (default: cwd) to the nearest Kaapana repo root.

    A Kaapana checkout is identified by a top-level ``platforms/`` directory — the
    same marker ``run_build`` and ``BuildConfig.validate_all`` already validate.
    Resolving from the cwd (not ``__file__``) means an editable-installed CLI builds
    whichever worktree it is invoked from. Returns None when no ancestor qualifies
    (i.e. invoked outside a Kaapana worktree). ``KAAPANA_DIR`` / ``--kaapana-dir``
    still override this.
    """
    start = (start or Path.cwd()).resolve()
    for parent in (start, *start.parents):
        if (parent / "platforms").is_dir():
            return parent
    return None


app = typer.Typer(
    help="Kaapana Platform Builder",
    pretty_exceptions_show_locals=False,
    pretty_exceptions_short=True,
)


@app.command()
def build(
    log_level: str = typer.Option(
        "INFO",
        "-ll",
        "--log-level",
        envvar="LOG_LEVEL",
        help="Set logging verbosity (DEBUG, INFO, WARNING, ERROR).",
    ),
    default_registry: str = typer.Option(
        "",
        "-dr",
        "--default-registry",
        envvar="DEFAULT_REGISTRY",
        help="Name of the Docker registry to build and push images to.",
    ),
    platform_filter: str = typer.Option(
        "kaapana-admin-chart",
        "-pf",
        "--platform-filter",
        envvar="PLATFORM_FILTER",
        help="Platform chart names to build.",
    ),
    external_source_dirs: list[str] = typer.Option(
        [],
        "-es",
        "--external-source-dirs",
        envvar="EXTERNAL_SOURCE_DIRS",
        help="External directories to search for containers and charts.",
    ),
    build_ignore_patterns: str = typer.Option(
        "*templates_and_examples/*,*ci/*,*lib/task_api/*",
        "-bip",
        "--build-ignore-patterns",
        envvar="BUILD_IGNORE_PATTERNS",
        help="Directories or files to exclude from build.",
    ),
    username: str = typer.Option(
        "",
        "-u",
        "--username",
        "--registry-username",
        envvar="REGISTRY_USER",
        help="Username for registry authentication.",
    ),
    password: str = typer.Option(
        "",
        "-p",
        "--registry-password",
        "--registry-pw",
        envvar="REGISTRY_PW",
        help="Password for registry authentication.",
    ),
    lint_charts: bool = typer.Option(
        True,
        "--lint-charts/--no-lint-charts",
        envvar="LINT_CHARTS",
        help="Check the Helm charts (helm lint and kubeconform validation). Only errors fail the run.",
    ),
    lint_charts_strict: bool = typer.Option(
        False,
        "--lint-charts-strict",
        envvar="LINT_CHARTS_STRICT",
        help="Helm lint warnings fail the run as well.",
        rich_help_panel="Chart linting",
    ),
    changed_files: list[str] = typer.Option(
        [],
        "--changed-file",
        help="With --lint-charts-strict, warnings only fail for the charts that contain these files.",
        rich_help_panel="Chart linting",
    ),
    package_charts: bool = typer.Option(
        True,
        "--package-charts/--no-package-charts",
        envvar="PACKAGE_CHARTS",
        help="Package the Helm charts (helm package).",
    ),
    build_containers: bool = typer.Option(
        True,
        "--build-containers/--no-build-containers",
        envvar="BUILD_CONTAINERS",
        help="Select and build the containers, package the extensions and create the offline installer.",
    ),
    push: bool = typer.Option(
        True,
        "--push/--no-push",
        envvar="PUSH",
        help="Push the charts, containers, extensions and the offline installer to the registry.",
    ),
    exit_on_error: bool = typer.Option(
        True,
        "-ee/--no-exit-on-error",
        "--exit-on-error/--no-exit-on-error",
        envvar="EXIT_ON_ERROR",
        help="Stop immediately if an error occurs.",
    ),
    push_to_microk8s: bool = typer.Option(
        False,
        "-pm",
        "--push-to-microk8s",
        envvar="PUSH_TO_MICROK8S",
        help="Push built images into MicroK8s registry.",
    ),
    create_offline_installation: bool = typer.Option(
        False,
        "-oi",
        "--create-offline-installation",
        envvar="CREATE_OFFLINE_INSTALLATION",
        help="Create an offline installation image dump.",
    ),
    publish_offline_installer: bool = typer.Option(
        False,
        "--publish-offline-installer",
        envvar="PUBLISH_OFFLINE_INSTALLER",
        help="Also publish the offline installer as 'offline-installer:<version>'. Requires --create-offline-installation and --push.",
    ),
    export_platform_images_tarball: bool = typer.Option(
        True,
        "--export-platform-images-tarball/--no-export-platform-images-tarball",
        envvar="EXPORT_PLATFORM_IMAGES_TARBALL",
        help="Include the (large) platform images tarball in the offline installer. Set to false if the target can pull the platform images from the registry at deploy time.",
    ),
    offline_image_platform: str | None = typer.Option(
        None,
        "--offline-image-platform",
        envvar="OFFLINE_IMAGE_PLATFORM",
        help="Container image platform for offline installer tarballs, e.g. linux/amd64 or linux/arm64. Defaults to the build host platform.",
    ),
    offline_extra_files: list[str] = typer.Option(
        [],
        "--offline-extra-file",
        envvar="OFFLINE_EXTRA_FILES",
        help="Extra file/dir to include in the offline installer tar as SRC[:DST] (repeatable; DST is relative to the installer root, default = basename).",
    ),
    parallel_processes: int = typer.Option(
        2,
        "-pp",
        "--parallel-processes",
        envvar="PARALLEL_PROCESSES",
        help="Number of parallel build processes.",
    ),
    vulnerability_scan: bool = typer.Option(
        False,
        "-vs",
        "--vulnerability-scan",
        envvar="VULNERABILITY_SCAN",
        help="Scan containers for vulnerabilities.",
    ),
    vulnerability_severity_level: str = typer.Option(
        "CRITICAL,HIGH",
        "-vsl",
        "--vulnerability-severity-level",
        envvar="VULNERABILITY_SEVERITY_LEVEL",
        help="Filter vulnerabilities by severity.",
    ),
    configuration_check: bool = typer.Option(
        False,
        "-cc",
        "--configuration-check",
        envvar="CONFIGURATION_CHECK",
        help="Run configuration checks.",
    ),
    configuration_check_severity_level: str = typer.Option(
        "CRITICAL,HIGH",
        "-ccl",
        "--configuration-check-severity-level",
        envvar="CONFIGURATION_CHECK_SEVERITY_LEVEL",
        help="Filter configuration findings by severity.",
    ),
    create_sboms: bool = typer.Option(
        False,
        "-sbom",
        "--create-sboms",
        envvar="CREATE_SBOMS",
        help="Generate SBOMs for built containers.",
    ),
    offline_packages_scan: bool = typer.Option(
        False,
        "-ops",
        "--offline-packages-scan",
        envvar="OFFLINE_PACKAGES_SCAN",
        help="Scan offline-installer packages (snap packages) for vulnerabilities.",
    ),
    enable_image_stats: bool = typer.Option(
        False,
        "-is",
        "--enable-image-stats",
        envvar="ENABLE_IMAGE_STATS",
        help="Write image size statistics.",
    ),
    version_latest: bool = typer.Option(
        False,
        "--latest",
        envvar="USE_LATEST_TAG",
        help="Force version tag to 'latest'.",
    ),
    kaapana_dir: Path | None = typer.Option(
        None,
        "-kd",
        "--kaapana-dir",
        envvar="KAAPANA_DIR",
        help="Path to Kaapana repository. Defaults to the worktree containing the current directory.",
    ),
    build_dir: Path | None = typer.Option(
        None,
        "-bd",
        "--build-dir",
        envvar="BUILD_DIR",
        help="Directory for build artifacts. Defaults to <kaapana-dir>/build.",
    ),
    registry_login: bool = typer.Option(
        True,
        "--registry-login/--no-registry-login",
        envvar="REGISTRY_LOGIN",
        help="Log in to the docker and helm registry. Only used when pushing or scanning.",
    ),
    interactive: bool = typer.Option(
        False,
        "-i",
        "--interactive",
        envvar="INTERACTIVE",
        help="Launch interactive selector.",
    ),
    containers_to_build_by_charts: list[str] = typer.Option(
        [],
        "-cbc",
        "--containers-to-build-by-charts",
        envvar="CONTAINERS_TO_BUILD_BY_CHARTS",
        help="Charts whose containers should be built.",
    ),
    containers_to_build: list[str] = typer.Option(
        [],
        "-cb",
        "--containers-to-build",
        envvar="CONTAINERS_TO_BUILD",
        help="Specific container images to build.",
    ),
    include_model_weights: bool = typer.Option(
        False,
        "--include-model-weights",
        envvar="INCLUDE_MODEL_WEIGHTS",
        help="Download pretrained model weights during build.",
    ),
    http_proxy: str | None = typer.Option(
        "",
        "--http-proxy",
        envvar="http_proxy",
        help="HTTP proxy for outbound connections.",
    ),
    plain_http: bool = typer.Option(
        False,
        "--plain-http",
        envvar="PLAIN_HTTP",
        help=(
            "Use plain HTTP for the default registry. Applies to Helm and to the buildx builder. "
            "The container engine needs its own insecure registry setting."
        ),
    ),
    docker_io_mirrors: list[str] = typer.Option(
        [],
        "--docker-io-mirror",
        envvar="DOCKER_IO_MIRRORS",
        help=(
            "Mirror for docker.io images in the buildx builder, e.g. mirror.gcr.io. Repeat for more mirrors, "
            "they are tried in order and docker.io last."
        ),
    ),
    helm_executable: str = typer.Option(
        "helm",
        "--helm-executable",
        envvar="HELM_EXECUTABLE",
        help="Helm executable to use.",
    ),
    container_engine: str = typer.Option(
        "docker",
        "--container-engine",
        envvar="CONTAINER_ENGINE",
        help="Container engine to use (docker or podman). Registry build cache "
        "(--cache-from/--cache-to) requires docker.",
    ),
    cache_from: bool = typer.Option(
        False,
        "--cache-from/--no-cache-from",
        "-cf",
        envvar="CACHE_FROM",
        help="Use build cache from registry.",
    ),
    cache_to: bool = typer.Option(
        False,
        "--cache-to/--no-cache-to",
        "-ct",
        envvar="CACHE_TO",
        help="Push build cache to registry.",
    ),
    cache_to_registry: str | None = typer.Option(
        None,
        "-ctreg",
        "--cache-to-registry",
        envvar="CACHE_TO_REGISTRY",
        help="Registry and namespace to push the build cache to. Defaults to --default-registry.",
    ),
    cache_to_username: str | None = typer.Option(
        None,
        "--cache-to-username",
        envvar="CACHE_TO_USER",
        help="Username for the cache-to registry. Defaults to --username.",
    ),
    cache_to_password: str | None = typer.Option(
        None,
        "--cache-to-password",
        envvar="CACHE_TO_PW",
        help="Password for the cache-to registry. Defaults to --registry-password.",
    ),
    cache_from_registry: str | None = typer.Option(
        None,
        "-cfreg",
        "--cache-from-registry",
        envvar="CACHE_FROM_REGISTRY",
        help="Registry and namespace to pull the build cache from. Defaults to --default-registry.",
    ),
    cache_from_username: str | None = typer.Option(
        None,
        "--cache-from-username",
        envvar="CACHE_FROM_USER",
        help="Username for the cache-from registry. Defaults to --username.",
    ),
    cache_from_password: str | None = typer.Option(
        None,
        "--cache-from-password",
        envvar="CACHE_FROM_PW",
        help="Password for the cache-from registry. Defaults to --registry-password.",
    ),
    cache_tag: str | None = typer.Option(
        "cache",
        "-ctag",
        "--cache-tag",
        envvar="CACHE_TAG",
        help="Image version/tag for the build cache in the registry.",
    ),
    keep_buildx_builder: bool = typer.Option(
        False,
        "--keep-buildx-builder",
        envvar="KEEP_BUILDX_BUILDER",
        help="Keep the dedicated kaapana-buildx builder after the build completes "
        "instead of removing it. Only relevant with --cache-from/--cache-to.",
    ),
):
    """
    Kaapana Platform Builder entry point.
    """
    check_removed_env_vars()
    if kaapana_dir is None:
        kaapana_dir = _find_kaapana_root()
        if kaapana_dir is None:
            typer.secho(
                "kaapana-build must be run from inside a Kaapana worktree "
                "(no 'platforms/' directory found in the current directory or any parent).\n"
                "cd into a Kaapana worktree, or pass --kaapana-dir / set KAAPANA_DIR.",
                err=True,
                fg=typer.colors.RED,
            )
            raise typer.Exit(1)
    if build_dir is None:
        build_dir = kaapana_dir / "build"

    config = BuildConfig(
        default_registry=default_registry,
        registry_username=username,
        registry_password=password,
        platform_filter=platform_filter,
        external_source_dirs=[Path(d) for d in external_source_dirs],
        build_ignore_patterns=build_ignore_patterns,
        lint_charts=lint_charts,
        lint_charts_strict=lint_charts_strict,
        changed_files=[Path(f) for f in changed_files],
        package_charts=package_charts,
        build_containers=build_containers,
        push=push,
        exit_on_error=exit_on_error,
        log_level=log_level,
        push_to_microk8s=push_to_microk8s,
        create_offline_installation=create_offline_installation,
        publish_offline_installer=publish_offline_installer,
        export_platform_images_tarball=export_platform_images_tarball,
        offline_image_platform=offline_image_platform,
        offline_extra_files=offline_extra_files,
        parallel_processes=parallel_processes,
        vulnerability_scan=vulnerability_scan,
        vulnerability_severity_level=vulnerability_severity_level,
        configuration_check=configuration_check,
        configuration_check_severity_level=configuration_check_severity_level,
        create_sboms=create_sboms,
        offline_packages_scan=offline_packages_scan,
        enable_image_stats=enable_image_stats,
        version_latest=version_latest,
        kaapana_dir=kaapana_dir,
        build_dir=build_dir,
        registry_login=registry_login,
        interactive=interactive,
        containers_to_build_by_charts=containers_to_build_by_charts,
        containers_to_build=containers_to_build,
        include_model_weights=include_model_weights,
        http_proxy=http_proxy,
        plain_http=plain_http,
        docker_io_mirrors=docker_io_mirrors,
        helm_executable=helm_executable,
        container_engine=container_engine,
        cache_from=cache_from,
        cache_to=cache_to,
        cache_to_registry=cache_to_registry,
        cache_to_username=cache_to_username,
        cache_to_password=cache_to_password,
        cache_from_registry=cache_from_registry,
        cache_from_username=cache_from_username,
        cache_from_password=cache_from_password,
        cache_tag=cache_tag,
        keep_buildx_builder=keep_buildx_builder,
    )
    if errors := config.flag_errors():
        raise click.UsageError("\n".join(errors))
    run_build(build_config=config)


def validate_registry_login_config(build_config: BuildConfig, logger) -> None:
    if not build_config.logs_in_to_registry:
        return

    missing = []
    if not build_config.default_registry:
        missing.append("--default-registry")
    if not build_config.registry_username:
        missing.append("--username/--registry-username")
    if not build_config.registry_password:
        missing.append("--registry-password")

    if not missing:
        return

    logger.error("Registry login is enabled, but required registry settings are missing.")
    logger.error(f"Missing: {', '.join(missing)}")
    logger.error("How to use this command:")
    logger.error("  - Local build only: kaapana-build --latest --no-push --no-registry-login")
    logger.error(
        "  - Build and push: kaapana-build --latest --default-registry <registry> --username <user> --registry-password <password>"
    )
    sys.exit(2)


def check_removed_env_vars() -> None:
    """Reject the environment variables of the removed flags: they would be ignored and the defaults would run."""
    found = sorted(OLD_NAMES & os.environ.keys())
    if found:
        raise click.UsageError(
            f"The environment variables {', '.join(found)} were removed and are no longer read. "
            "Replace them in the shell or in the .env file; python -m build_cli.migrate_env rewrites a .env file."
        )


def check_extension_collection_charts(build_config: BuildConfig, selected_containers) -> None:
    """Reject building the extension collection image without packaged charts: its Dockerfile copies them."""
    if (
        build_config.build_containers
        and not build_config.package_charts
        and any(c.image_name == EXTENSION_COLLECTION_IMAGE for c in selected_containers)
    ):
        raise click.UsageError(
            f"--no-package-charts cannot be combined with building the {EXTENSION_COLLECTION_IMAGE} image."
        )


def run_build(build_config: BuildConfig):
    EXIT_CODE = 0
    if build_config.build_dir.exists():
        rmtree(build_config.build_dir)

    build_config.build_dir.mkdir(parents=True, exist_ok=True)
    init_logger(build_config.build_dir, log_level="DEBUG")
    set_console_level(build_config.log_level)
    logger = get_logger()
    logger.info("-----------------------------------------------------------")
    logger.info("--------------- loading build-configuration ---------------")
    logger.info("-----------------------------------------------------------")

    if not (build_config.kaapana_dir / "platforms").is_dir():
        logger.error(f"The directory `platforms` was not found in {build_config.kaapana_dir}.")
        exit(1)

    logger.info("")
    logger.info("-----------------------------------------------------------")
    logger.info("")
    logger.info("                       BUILD CONFIG                        ")
    logger.info("")
    logger.info("-----------------------------------------------------------")
    logger.info("")
    build_config.log_self(logger)
    validate_registry_login_config(build_config, logger)

    build_state = BuildState(started_at=time())

    logger.info("-----------------------------------------------------------")
    ContainerHelper.init(build_config=build_config, build_state=build_state)
    HelmChartHelper.init(build_config=build_config, build_state=build_state)
    BuildHelper.init(build_config=build_config, build_state=build_state)
    ExtensionHelper.init(build_config=build_config, build_state=build_state)
    if build_config.needs_container_engine:
        ContainerHelper.verify_container_engine_installed()
        ContainerHelper.ensure_buildx_builder()
    HelmChartHelper.verify_helm_installed()

    if build_config.logs_in_to_registry:
        ContainerHelper.container_registry_login(
            registry=build_config.default_registry,
            username=build_config.registry_username,
            password=build_config.registry_password,
        )
        HelmChartHelper.helm_registry_login(
            username=build_config.registry_username,
            password=build_config.registry_password,
        )
        if build_config.cache_enabled:
            ContainerHelper.login_cache_registries()

    logger.info("-----------------------------------------------------------")
    if build_config.collects_containers:
        ContainerHelper.collect_containers()
        ContainerHelper.resolve_base_images_into_container()
    HelmChartHelper.collect_charts()
    HelmChartHelper.resolve_chart_dependencies()
    HelmChartHelper.resolve_kaapana_collections()
    HelmChartHelper.resolve_preinstall_extensions()
    ExtensionHelper.collect_extensions()
    ExtensionHelper.resolve_extension_containers()

    platform_chart = BuildHelper.get_platform_chart()
    BuildHelper.generate_build_graph(platform_chart)
    BuildHelper.generate_build_tree(platform_chart)

    logger.info("")
    logger.info("-----------------------------------------------------------")
    logger.info("------------------ BUILD CHARTS ------------------")
    logger.info("-----------------------------------------------------------")
    logger.info("")
    HelmChartHelper.build_and_push_charts(platform_chart=platform_chart)

    if build_config.selects_containers:
        BuildHelper.select_containers_to_build()
        check_extension_collection_charts(build_config, ContainerHelper._build_state.selected_containers)
        if build_config.build_containers:
            logger.info("")
            logger.info("-----------------------------------------------------------")
            logger.info("------------------ BUILD CONTAINERS ------------------")
            logger.info("-----------------------------------------------------------")
            logger.info("")
            containers = ContainerHelper._build_state.selected_containers
            coordinator = BuildCoordinator(containers)
            coordinator.start()

            ExtensionHelper.build_and_push_extensions()

            if build_config.create_offline_installation or build_config.publish_offline_installer:
                OfflineInstallerHelper.init(build_config=build_config, build_state=build_state)
                OfflineInstallerHelper.handle_offline_installation(platform_chart)

    if len(IssueTracker.issues) > 0:
        logger.info("")
        logger.info("-----------------------------------------------------------")
        logger.info("------------------------ ISSUES: --------------------------")
        logger.info("-----------------------------------------------------------")
        for issue in IssueTracker.issues:
            issue.log_self(logger)

        if build_config.exit_on_error:
            EXIT_CODE = 1

    build_state.mark_finished()
    if build_state.duration:
        hours, rem = divmod(build_state.duration, 3600)
        minutes, seconds = divmod(rem, 60)
        logger.info("")
        logger.info("")
        logger.info("")
        logger.info("-----------------------------------------------------------")
        logger.info(
            f"------------------ TIME NEEDED: {int(hours):0>2}:{int(minutes):0>2}:{int(seconds):0>2} -----------------"
        )

    if build_config.package_charts or build_config.build_containers:
        logger.info("")
        logger.info("-----------------------------------------------------------")
        logger.info("--------------------GENERATE REPORT -----------------------")
        logger.info("-----------------------------------------------------------")
        logger.info("")

        BuildHelper.generate_report()

    security_scan_requested = build_config.scan_requested
    if security_scan_requested:
        SecurityScanner.init(build_config=build_config, build_state=build_state)

    try:
        if build_config.configuration_check:
            SecurityScanner.misconfiguration_check()
            SecurityScanner.consolidate_misconfiguration_reports()

        if build_config.create_sboms:
            SecurityScanner.create_sboms()
            SecurityScanner.consolidate_sbom_reports()

        if build_config.vulnerability_scan:
            SecurityScanner.vulnerability_scan()

        if build_config.offline_packages_scan:
            SecurityScanner.offline_packages_scan()

        if build_config.vulnerability_scan or build_config.offline_packages_scan:
            SecurityScanner.consolidate_vulnerability_reports()
    finally:
        if security_scan_requested:
            SecurityScanner.cleanup()

    ContainerHelper.remove_buildx_builder()

    logger.info("-----------------------------------------------------------")
    logger.info("-------------------------- DONE ---------------------------")
    logger.info("-----------------------------------------------------------")
    sys.exit(EXIT_CODE)


def main() -> None:
    """Console-script entrypoint (``kaapana-build``).

    Loads ``.env`` from the current working directory before dispatching to the
    Typer app. This must live in a function the ``[project.scripts]`` entrypoint
    calls directly — code under ``if __name__ == "__main__"`` does NOT run when
    the module is imported by the installed console script.
    """
    root = _find_kaapana_root() or Path.cwd()
    load_dotenv(root / ".env")
    app()


if __name__ == "__main__":
    main()
