import ipaddress
import os
import tempfile
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from queue import Queue
from shutil import which
from subprocess import PIPE, CompletedProcess, run
from typing import Any, Dict, Optional, Set, TypeVar

from alive_progress import alive_bar

from build_cli.build import BuildConfig, BuildState, Issue, IssueTracker
from build_cli.container import BUILDX_BUILDER_NAME, BaseImage, Container
from build_cli.utils import CommandUtils, get_logger, git_ignored, should_ignore_path

BUILDKIT_IMAGE = "moby/buildkit:buildx-stable-1"

logger = get_logger()
T = TypeVar("T")  # HelmChart or Container


class ContainerHelper:
    """
    Singleton-like helper class responsible for managing container builds and
    interactions with container engines.

    Responsibilities:
        - Verify container engine installation
        - Login to container registries
        - Collect containers from source directories
        - Resolve base image dependencies
        - Gather statistics on built images
    """

    _build_config: BuildConfig = None  # type: ignore
    _build_state: BuildState = None  # type: ignore
    _RESOLV_CONF_PATHS = (Path("/etc/resolv.conf"), Path("/run/systemd/resolve/resolv.conf"))

    @classmethod
    def init(cls, build_config: BuildConfig, build_state: BuildState):
        """
        Initialize the ContainerHelper singleton with configuration and build state.

        Args:
            build_config (BuildConfig): Build configuration object.
            build_state (BuildState): Object managing container build state.

        Notes:
            This must be called before any other method in this class is used.
            Initialization will only run once; subsequent calls are ignored.
        """
        if cls._build_config is None:
            cls._build_config = build_config
        if cls._build_state is None:
            cls._build_state = build_state

    @classmethod
    def verify_container_engine_installed(cls):
        """
        Verify that the configured container engine is installed on the system.
        """
        logger.debug("")
        logger.debug(" -> Container Init")
        logger.debug(f"Container engine: {cls._build_config.container_engine}")

        if which(cls._build_config.container_engine) is None:
            logger.error(f"{cls._build_config.container_engine} was not found!")
            logger.error("Please install {Container.container_engine} on your system.")
            if cls._build_config.exit_on_error:
                exit(1)

    @classmethod
    def verify_daemon_proxy(cls):
        config = cls._build_config
        if not config.http_proxy or config.container_engine != "docker" or config.cache_enabled:
            return

        result = CommandUtils.run(
            ["docker", "info", "--format", "{{.HTTPSProxy}}"],
            logger=logger,
            timeout=30,
            context="docker-info-proxy",
            quiet=True,
        )
        if result.returncode != 0 or result.stdout.strip():
            return

        logger.error("--http-proxy is set, but the Docker daemon has no HTTPS proxy.")
        logger.error(
            "BuildKit fetches the GitHub sources of ADD instructions through the daemon, not the build container."
        )
        logger.error(
            "Configure the proxy for the Docker daemon (https://docs.docker.com/engine/daemon/proxy/), "
            "or build with --cache-from/--cache-to, which pass --http-proxy to the kaapana-buildx builder."
        )
        if config.exit_on_error:
            exit(1)

    @classmethod
    def ensure_buildx_builder(cls):
        """
        Ensure the dedicated docker-container buildx builder exists, but only
        when this run actually needs it. Container.build() only touches
        BUILDX_BUILDER_NAME when config.cache_enabled (--cache-from/--cache-to)
        -- a plain run builds with `docker build` and never needs this builder
        at all, so skip creating/inspecting it entirely.
        """
        if not cls._build_config.cache_enabled:
            return
        if cls._build_config.container_engine != "docker":
            return

        logger.info(f"-> Ensuring buildx builder: {BUILDX_BUILDER_NAME}")

        inspect_result = CommandUtils.run(
            ["docker", "buildx", "inspect", BUILDX_BUILDER_NAME],
            logger=logger,
            timeout=15,
            context="buildx-inspect",
            quiet=True,
        )

        builder_exists = inspect_result.returncode == 0

        registry_flags = cls._buildx_registry_flags()
        if builder_exists and registry_flags:
            # A builder keeps the BuildKit config of its creation, and buildx can neither show nor change it.
            logger.info(f"-> Recreating buildx builder {BUILDX_BUILDER_NAME} to apply {', '.join(registry_flags)}")
            CommandUtils.run(
                ["docker", "buildx", "rm", BUILDX_BUILDER_NAME],
                logger=logger,
                timeout=30,
                context="buildx-rm",
                exit_on_error=cls._build_config.exit_on_error,
            )
            builder_exists = False

        if not builder_exists:
            with tempfile.TemporaryDirectory() as tmp_dir:
                create_command = [
                    "docker",
                    "buildx",
                    "create",
                    "--name",
                    BUILDX_BUILDER_NAME,
                    "--driver",
                    "docker-container",
                    "--driver-opt",
                    "network=host",
                ]
                create_command.extend(cls._buildx_image_driver_opts())
                create_command.extend(cls._buildx_proxy_driver_opts())
                create_command.extend(cls._buildx_buildkitd_config_opts(Path(tmp_dir)))

                CommandUtils.run(
                    create_command,
                    logger=logger,
                    timeout=60,
                    context="buildx-create",
                    exit_on_error=cls._build_config.exit_on_error,
                    hints=["Cache export (--cache-to) requires the docker-container driver."],
                )

    @classmethod
    def remove_buildx_builder(cls):
        """
        Remove the dedicated docker-container buildx builder that
        ensure_buildx_builder() created at the start of the build.

        A failed removal is logged but does not fail the build.
        """
        if not cls._build_config.cache_enabled:
            return
        if cls._build_config.container_engine != "docker":
            return
        if cls._build_config.keep_buildx_builder:
            logger.info(f"-> Keeping buildx builder {BUILDX_BUILDER_NAME} (--keep-buildx-builder)")
            return

        logger.info(f"-> Removing buildx builder: {BUILDX_BUILDER_NAME}")

        try:
            CommandUtils.run(
                ["docker", "buildx", "rm", BUILDX_BUILDER_NAME],
                logger=logger,
                timeout=30,
                context="buildx-rm",
            )
        except Exception as e:
            logger.warning(f"Failed to remove buildx builder {BUILDX_BUILDER_NAME}: {e}")

    @classmethod
    def _buildx_image_driver_opts(cls) -> list:
        mirrors = cls._build_config.docker_io_mirrors
        if not mirrors:
            return []
        return ["--driver-opt", f"image={mirrors[0]}/{BUILDKIT_IMAGE}"]

    @classmethod
    def _buildx_proxy_driver_opts(cls) -> list:
        """
        Build --driver-opt env.* flags so the isolated docker-container
        builder inherits proxy settings, mirroring the --http-proxy value
        already used for --build-arg http_proxy/https_proxy in Container.build().

        Without this, the builder container has its own network namespace and
        does not automatically pick up the host's proxy, causing outbound
        requests (e.g. apk/apt package fetches) to fail even though a plain
        `docker build` on the host succeeds.
        """
        http_proxy = cls._build_config.http_proxy
        if not http_proxy:
            return []

        driver_opts = []
        for proxy_var in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            driver_opts.extend(["--driver-opt", f"env.{proxy_var}={http_proxy}"])

        no_proxy = os.environ.get("no_proxy") or os.environ.get("NO_PROXY")
        if no_proxy:
            for no_proxy_var in ("no_proxy", "NO_PROXY"):
                driver_opts.extend(["--driver-opt", f'"env.{no_proxy_var}={no_proxy}"'])

        return driver_opts

    @staticmethod
    def _registry_host(registry: str) -> str:
        """
        Return the host and port of a registry name, without the repository path.
        """
        return registry.split("/")[0]

    @classmethod
    def _buildx_buildkitd_config_opts(cls, tmp_dir: Path) -> list:
        """
        Write the buildkitd config of the docker-container builder and return
        the --buildkitd-config flag that points at it (or [] if the config
        would be empty).

        The builder runs as its own container. It ignores the registry
        settings of the Docker daemon, so it needs its own settings for the
        following two cases.

        DNS: The builder does not reliably pick up the DNS setup of the host.
        If the host resolves via a local stub (e.g. systemd-resolved), that
        address does not work inside the builder, so RUN steps (apk/apt, etc.)
        fail with "DNS: transient error (try again later)". The config pins
        the builder to real, externally-reachable nameservers.

        Plain HTTP: BuildKit pushes and pulls over HTTPS, unless the registry
        is on a loopback address. With --plain-http the config allows HTTP
        for the default registry.

        Mirrors: with --docker-io-mirror the builder pulls docker.io images
        from these mirrors first and from docker.io last.
        """
        sections = []

        nameservers = cls._host_nameservers()
        if nameservers:
            sections.append(f"[dns]\n  nameservers = {cls._toml_list(nameservers)}\n")

        if cls._build_config.plain_http:
            registry = cls._registry_host(cls._build_config.default_registry)
            sections.append(f'[registry."{registry}"]\n  http = true\n  insecure = true\n')

        if cls._build_config.docker_io_mirrors:
            mirrors = cls._toml_list(cls._build_config.docker_io_mirrors)
            sections.append(f'[registry."docker.io"]\n  mirrors = {mirrors}\n')

        if not sections:
            return []

        config_path = tmp_dir / "buildkitd.toml"
        config_path.write_text("\n".join(sections))
        return ["--buildkitd-config", str(config_path)]

    @classmethod
    def _buildx_registry_flags(cls) -> list[str]:
        """Return the flags that are set and need a registry section in the buildkitd config."""
        flags = []
        if cls._build_config.plain_http:
            flags.append("--plain-http")
        if cls._build_config.docker_io_mirrors:
            flags.append("--docker-io-mirror")
        return flags

    @staticmethod
    def _toml_list(values: list) -> str:
        """Return the values as a TOML list of strings."""
        return "[" + ", ".join(f'"{value}"' for value in values) + "]"

    @classmethod
    def _host_nameservers(cls) -> list:
        """
        Return the nameservers of the host, without loopback addresses.

        With systemd-resolved, /etc/resolv.conf lists only the local stub
        resolver. The second file lists the servers that systemd-resolved
        itself uses, so it is read when the first file has no usable entry.
        """
        for resolv_conf_path in cls._RESOLV_CONF_PATHS:
            try:
                resolv_conf = resolv_conf_path.read_text()
            except OSError:
                continue

            nameservers = []
            for line in resolv_conf.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0] == "nameserver" and not cls._is_loopback(parts[1]):
                    nameservers.append(parts[1])
            if nameservers:
                return nameservers

        # Without nameservers, BuildKit uses public DNS servers, which some networks block.
        logger.warning(
            "No nameserver outside of loopback found in "
            f"{', '.join(str(path) for path in cls._RESOLV_CONF_PATHS)}. "
            f"RUN steps in the buildx builder {BUILDX_BUILDER_NAME} use public DNS servers "
            "and fail if the network blocks them."
        )
        return []

    @staticmethod
    def _is_loopback(address: str) -> bool:
        """
        Return whether a nameserver address is on loopback. An entry that is
        not an IP address is kept, as before.
        """
        try:
            return ipaddress.ip_address(address).is_loopback
        except ValueError:
            return False

    @classmethod
    def container_registry_login(cls, registry: str, username: str, password: str):
        """
        Logout and login to a container registry.

        Args:
            registry (str): Registry to log into.
            username (str): Registry username.
            password (str): Registry password.
        """
        logger.info(f"-> Container registry-logout: {registry}")

        logout_cmd = [cls._build_config.container_engine, "logout", registry]

        CommandUtils.run(
            logout_cmd,
            logger=logger,
            timeout=10,
            context="registry-logout",
            exit_on_error=cls._build_config.exit_on_error,
            quiet=True,
        )
        logger.info(f"-> Container registry-login: {registry}")

        login_cmd = [
            cls._build_config.container_engine,
            "login",
            registry,
            "--username",
            username,
            "--password",
            password,
        ]
        CommandUtils.run(
            login_cmd,
            logger=logger,
            timeout=10,
            context="registry-login",
            exit_on_error=cls._build_config.exit_on_error,
            hints=cls._insecure_registry_hints(registry),
        )

    @classmethod
    def _insecure_registry_hints(cls, registry: str) -> list:
        """
        Explain the insecure registry setting of the container engine.

        The login fails with the message "server gave HTTP response to HTTPS
        client", which does not name the cause. The engine must list the
        registry as insecure. This tool cannot set it, because it needs root
        rights and a restart of the engine.
        """
        if not cls._build_config.plain_http:
            return []

        return [
            f'With --plain-http, the engine must list "{cls._registry_host(registry)}" as an insecure registry.',
            'Docker Engine: add it to "insecure-registries" in /etc/docker/daemon.json and restart Docker.',
            "Snap, rootless and Docker Desktop use another place. Podman uses /etc/containers/registries.conf.",
            'See the section "Using a plain HTTP registry" in the build documentation.',
        ]

    @classmethod
    def login_cache_registries(cls):
        """
        Log in to the dedicated cache-to/cache-from registries.

        cache_to_registry/cache_from_registry (and their credentials) default
        to the default registry/credentials when not set explicitly (see
        BuildConfig.validate_all), so this commonly re-logs into the default
        registry -- harmless, since login is idempotent. It's skipped only to
        avoid a redundant second login when both directions resolve to the
        exact same registry+user (e.g. one dedicated cache registry used for
        both push and pull).
        """
        config = cls._build_config
        seen = set()

        for enabled, registry, username, password in (
            (
                config.cache_to,
                config.cache_to_registry,
                config.cache_to_username,
                config.cache_to_password,
            ),
            (
                config.cache_from,
                config.cache_from_registry,
                config.cache_from_username,
                config.cache_from_password,
            ),
        ):
            if not enabled or not registry or not username or not password:
                continue
            if (registry, username) in seen:
                continue
            seen.add((registry, username))
            cls.container_registry_login(registry=registry, username=username, password=password)

    @classmethod
    def collect_containers(cls) -> Set[Container]:
        """
        Collect all Dockerfiles and initialize Container objects.

        This searches the configured Kaapana directory and any external sources,
        filters duplicates, applies ignore patterns, and adds containers to
        the build state.

        Returns:
            Set[Container]: A set of containers representing collected Dockerfiles.

        Side Effects:
            Updates ``_build_state.containers_available``.
        """
        logger.debug("")
        logger.debug(" collect_containers")

        dockerfiles_found = list(cls._build_config.kaapana_dir.rglob("Dockerfile*"))
        ignored = git_ignored(set(dockerfiles_found), repo_dir=cls._build_config.kaapana_dir)
        dockerfiles_found = [f for f in dockerfiles_found if f not in ignored]
        logger.info("")
        logger.info(f"-> Found {len(dockerfiles_found)} Dockerfiles @Kaapana")

        if cls._build_config.external_source_dirs is not None and len(cls._build_config.external_source_dirs) > 0:
            for external_source in cls._build_config.external_source_dirs:
                logger.info("")
                logger.info(f"-> adding external sources: {external_source}")
                external_dockerfiles_found = [
                    path
                    for path in Path(external_source).rglob("Dockerfile")
                    if Path(cls._build_config.kaapana_dir) not in path.parents  # TODO Why filter here?
                ]
                dockerfiles_found.extend(external_dockerfiles_found)
                logger.info(f"Found {len(dockerfiles_found)} Dockerfiles")
                logger.info("")

        if len(dockerfiles_found) != len(set(dockerfiles_found)):
            logger.warning(f"-> Duplicate Dockerfiles found: {len(dockerfiles_found)} vs {len(set(dockerfiles_found))}")
            for duplicate in set([x for x in dockerfiles_found if dockerfiles_found.count(x) > 1]):
                logger.warning(duplicate)
            logger.warning("")

        dockerfiles_found = sorted(set(dockerfiles_found))

        with alive_bar(len(dockerfiles_found), dual_line=True, title="Collect container") as bar:
            for dockerfile in dockerfiles_found:
                bar()
                if should_ignore_path(dockerfile, cls._build_config.build_ignore_patterns):
                    logger.debug(f"Ignoring Dockerfile {dockerfile}")
                    continue

                container = Container.from_dockerfile(dockerfile, build_config=cls._build_config)
                bar.text(container.image_name)
                cls._build_state.add_container(container)

        cls.check_base_containers()

        return cls._build_state.containers_available

    @classmethod
    def check_base_containers(cls):
        """
        Verify that all local base images required by containers are present.
        """
        logger.debug("")
        logger.debug(" check_base_containers")
        logger.debug("")
        for container in cls._build_state.containers_available:
            for base_image in container.base_images:
                # local-only Dockerfiles always write `FROM
                # local-only/name:latest`, regardless of the referenced
                # image's real (git-derived) version -- so local base images
                # are matched by name, not by that placeholder tag.
                if base_image.local_image and not any(
                    base_image.registry == available_container.registry
                    and base_image.image_name == available_container.image_name
                    for available_container in cls._build_state.containers_available
                ):
                    container.missing_base_images.append(base_image)
                    logger.error("")
                    logger.error(f"-> {container.tag} - base_image missing: {base_image.tag}")
                    logger.error("")
                    if cls._build_config.exit_on_error:
                        exit(1)

    @classmethod
    def pull_container_image(cls, image_tag: str, platform: Optional[str] = None) -> CompletedProcess:
        """
        Pull a container image from a remote registry.

        Args:
            image_tag (str): Tag of the container image to pull.
            platform (Optional[str]): Platform for the container image.

        Returns:
            CompletedProcess: Result of the pull command.
        """

        command = [cls._build_config.container_engine, "pull"]
        if platform:
            command += ["--platform", platform]
        command.append(image_tag)
        logger.info(f"{image_tag}: Start pulling container image")

        return CommandUtils.run(
            command,
            logger=logger,
            timeout=6000,
            env=dict(os.environ, DOCKER_BUILDKIT=f"{cls._build_config.enable_build_kit}"),
        )

    @classmethod
    def pull_base_images(cls, containers: Set[Container]):
        """
        Pull each external base image of the given containers once into the daemon's
        image store, so builds with the default builder start from the registry's
        current version, not a cached copy.

        Local-only base images are built in this run and are not pulled.

        Args:
            containers (Set[Container]): Containers that are about to be built.
        """
        tags = sorted(
            {
                base.tag
                for container in containers
                if not container.build_ignore
                for base in container.base_images
                if isinstance(base, BaseImage) and not base.local_image
            }
        )
        logger.info(f"-> Pulling {len(tags)} base images")
        for tag in tags:
            result = cls.pull_container_image(tag)
            if result.returncode != 0:
                # FATAL exits whatever exit_on_error says: a build that asked for
                # fresh base images must not go on with a stale cached copy.
                IssueTracker.generate_issue(
                    component=cls.__name__,
                    name=tag,
                    msg="base image pull failed!",
                    level="FATAL",
                    output=result,
                )
        logger.info(f"-> Pulled {len(tags)} base images")

    @classmethod
    def resolve_base_images_into_container(cls):
        """
        Replace local BaseImage references in containers with actual Container objects.
        """
        for c in cls._build_state.containers_available:
            c.base_images = {
                (
                    cls.get_container(
                        registry=b.registry,
                        image_name=b.image_name,
                    )
                    if b.local_image
                    else b
                )
                for b in c.base_images
            }

    @classmethod
    def get_container(
        cls,
        image_name: str,
        registry: Optional[str] = None,
        version: Optional[str] = None,
    ) -> Container:
        """
        Resolve a container reference to a collected Container object.

        Args:
            registry (str): Registry name.
            image_name (str): Image name.
            version (str): Version or tag of the image.

        Returns:
            Container: Resolved container object.
        """

        matches = [
            c
            for c in cls._build_state.containers_available
            if c.image_name == image_name
            and (registry is None or c.registry == registry)
            and (version is None or c.version == version)
        ]

        if len(matches) != 1:
            logger.error(f"{image_name}: expected 1 container for {registry}/{image_name}, found {len(matches)}")
            for match in matches:
                logger.error(f"Dockerfile found: {match.dockerfile}")

            IssueTracker.generate_issue(
                component=ContainerHelper.__name__,
                name=f"{registry}/{image_name}:{version}",
                msg=f"Container not found or ambiguous: {image_name}",
                level="ERROR",
                path=str(),
            )

        container = matches[0]
        logger.debug(f"{image_name}: container found: {container.tag}")
        return container

    @classmethod
    def get_built_images_stats(cls, version: str) -> Dict[str, Dict[str, Any]]:
        """
        Collect statistics of container images matching a specified version.

        Combines data from `docker image ls` and `docker system df -v` to compute
        image size, unique/shared storage, build time, and number of containers using the image.

        Args:
            version (str): Version string to filter images.

        Returns:
            Dict[str, Dict[str, Any]]: Mapping from image tag to statistics dictionary.
        """
        images_stats: Dict[str, Dict[str, Any]] = {}
        command = [f"{cls._build_config.container_engine} image ls | grep {version}"]
        output = run(
            command,
            shell=True,
            stdout=PIPE,
            stderr=PIPE,
            universal_newlines=True,
            timeout=5,
        )
        if output.returncode == 0:
            system_df_output = output.stdout.split("\n")
            for image_stats in system_df_output:
                if len(image_stats) == 0:
                    continue
                image_name, image_tag, _, image_build_time, size_str = [
                    x for x in image_stats.strip().split("  ") if x != ""
                ]
                size = cls.convert_size(size_str)
                images_stats[f"{image_name}:{image_tag}"] = {"size": size}

        command = [f"{cls._build_config.container_engine} system df -v | grep {version}"]
        output = run(
            command,
            shell=True,
            stdout=PIPE,
            stderr=PIPE,
            universal_newlines=True,
            timeout=120,
        )
        if output.returncode == 0:
            system_df_output = output.stdout.split("\n")
            for image_stats in system_df_output:
                if len(image_stats) == 0:
                    continue
                (
                    image_name,
                    image_tag,
                    _,
                    image_build_time,
                    size_str,
                    shared_size_str,
                    unique_size_str,
                    containers,
                ) = [x for x in image_stats.strip().split("  ") if x != ""]
                size = cls.convert_size(size_str)
                shared_size = cls.convert_size(shared_size_str)
                unique_size = cls.convert_size(unique_size_str)

                images_stats[f"{image_name}:{image_tag}"] = {
                    "size": size,
                    "unique_size": unique_size,
                    "shared_size": shared_size,
                    "image_build_time": image_build_time,
                    "containers": int(containers.strip()),
                }

        images_stats = {
            k: v
            for k, v in sorted(
                images_stats.items(),
                key=lambda item: item[1]["size"],
                reverse=True,
            )
        }
        return images_stats

    @staticmethod
    def convert_size(size_string: str) -> Optional[float]:
        """
        Convert a human-readable size string (e.g., '2.5GB', '500MB') to float GB.

        Args:
            size_string (str): Size string to convert.

        Returns:
            float | None: Converted size in GB, or None if unknown format.
        """
        if "GB" in size_string:
            return float(size_string.replace("GB", ""))
        elif "MB" in size_string:
            return round(float(size_string.replace("MB", "")) / 1000, 2)
        elif "kB" in size_string:
            return 0
        elif "B" in size_string:
            return 0
        else:
            return None

    @staticmethod
    def collect_all_local_base_containers(containers: set[Container]) -> set[Container]:
        """
        Recursively collect all local base images that are also containers.
        That means they are part of our codebase - local containers that need to be built,
        like: base-python-cpu, and not docker.io containers ubuntu:24.04

        Args:
            containers (set[Container]): Initial set of containers.

        Returns:
            set[Container]: Set including all local base containers.
        """
        all_containers = set(containers)
        queue = list(containers)

        while queue:
            container = queue.pop()
            for base in container.base_images:
                if isinstance(base, Container) and base not in all_containers:
                    all_containers.add(base)
                    queue.append(base)

        return all_containers


###################################################################################
# Internal helper classes for build coordination
###################################################################################


class BuildEventType(Enum):
    STARTED = auto()
    BUILT = auto()
    PUSHED = auto()
    SKIPPED = auto()
    FAILED = auto()
    FINISHED = auto()


@dataclass(frozen=True)
class BuildEvent:
    """
    Immutable event emitted by workers.
    """

    type: BuildEventType
    container: Container
    issue: Optional[Issue] = None
    error: Optional[Exception] = None


EventQueue = Queue[BuildEvent]
