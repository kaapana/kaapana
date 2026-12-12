import os
from pathlib import Path
from shutil import which
from subprocess import PIPE, CompletedProcess, run
from typing import Any, Dict, Optional, Set, TypeVar

from alive_progress import alive_bar

from build_cli.build import BuildConfig, BuildState, Issue, IssueTracker
from build_cli.container import BaseImage, Container
from build_cli.utils import CommandUtils, get_logger, should_ignore_path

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
    def container_registry_login(cls, username: str, password: str):
        """
        Logour and login to the default container registry.
        Args:
            username (str): Registry username.
            password (str): Registry password.
        """
        registry = cls._build_config.default_registry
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
        )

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
        logger.info("")
        logger.info(f"-> Found {len(dockerfiles_found)} Dockerfiles @Kaapana")

        if (
            cls._build_config.external_source_dirs is not None
            and len(cls._build_config.external_source_dirs) > 0
        ):
            for external_source in cls._build_config.external_source_dirs:
                logger.info("")
                logger.info(f"-> adding external sources: {external_source}")
                external_dockerfiles_found = [
                    path
                    for path in Path(external_source).rglob("Dockerfile")
                    if Path(cls._build_config.kaapana_dir)
                    not in path.parents  # TODO Why filter here?
                ]
                dockerfiles_found.extend(external_dockerfiles_found)
                logger.info(f"Found {len(dockerfiles_found)} Dockerfiles")
                logger.info("")

        if len(dockerfiles_found) != len(set(dockerfiles_found)):
            logger.warning(
                f"-> Duplicate Dockerfiles found: {len(dockerfiles_found)} vs {len(set(dockerfiles_found))}"
            )
            for duplicate in set(
                [x for x in dockerfiles_found if dockerfiles_found.count(x) > 1]
            ):
                logger.warning(duplicate)
            logger.warning("")

        dockerfiles_found = sorted(set(dockerfiles_found))

        with alive_bar(
            len(dockerfiles_found), dual_line=True, title="Collect container"
        ) as bar:
            for dockerfile in dockerfiles_found:
                bar()
                if should_ignore_path(
                    dockerfile, cls._build_config.build_ignore_patterns
                ):
                    logger.debug(f"Ignoring Dockerfile {dockerfile}")
                    continue

                container = Container.from_dockerfile(
                    dockerfile, build_config=cls._build_config
                )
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
                if base_image.local_image and not any(
                    base_image.tag == available_container.tag
                    for available_container in cls._build_state.containers_available
                ):
                    container.missing_base_images.append(base_image)
                    logger.error("")
                    logger.error(
                        f"-> {container.tag} - base_image missing: {base_image.tag}"
                    )
                    logger.error("")
                    if cls._build_config.exit_on_error:
                        exit(1)

    @classmethod
    def pull_container_image(
        cls, image_tag: str, platform: Optional[str] = None
    ) -> CompletedProcess:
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
            env=dict(
                os.environ, DOCKER_BUILDKIT=f"{cls._build_config.enable_build_kit}"
            ),
        )

    @classmethod
    def pull_base_images(cls, containers: Set[Container]):
        """
        Pull each external base image of the given containers once, so their
        builds start from the registry's current version, not a cached copy.

        Local-only base images are built in this run and are not pulled. A FROM
        line with an unresolved variable never becomes a base image
        (Container.from_dockerfile), so it is not pulled either.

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
                        version=b.version,
                    )
                    if b.local_image
                    else b
                )
                for b in c.base_images
            }

    @classmethod
    def resolve_cache_from_images(cls, cache_from_tag: str):
        """
        Populate cache_from_images on each container so the build can use --cache-from.

        For non-local images: uses the same image with cache_from_tag as cache source.
        For local-only images: finds the closest non-local dependents and uses those,
        since their inline cache contains all ancestor layers.
        """
        all_containers = cls._build_state.containers_available

        # Build reverse dependency map: container -> set of containers that use it as base
        dependents: dict = {c: set() for c in all_containers}
        for c in all_containers:
            for base in c.base_images:
                if isinstance(base, Container) and base in dependents:
                    dependents[base].add(c)

        def find_non_local_dependents(container: Container) -> list:
            """BFS to find the closest non-local containers that depend on this one."""
            result = []
            visited = set()
            queue = list(dependents.get(container, []))
            while queue:
                dep = queue.pop(0)
                if dep in visited:
                    continue
                visited.add(dep)
                if not dep.local_image:
                    result.append(dep)
                else:
                    queue.extend(dependents.get(dep, []))
            return result

        for c in all_containers:
            if not c.local_image:
                c.cache_from_images = [f"{c.registry}/{c.image_name}:{cache_from_tag}"]
            else:
                non_local_deps = find_non_local_dependents(c)
                c.cache_from_images = [
                    f"{dep.registry}/{dep.image_name}:{cache_from_tag}"
                    for dep in non_local_deps
                ]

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
            logger.error(
                f"{image_name}: expected 1 container for {registry}/{image_name}, found {len(matches)}"
            )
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

        command = [
            f"{cls._build_config.container_engine} system df -v | grep {version}"
        ]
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


from dataclasses import dataclass
from enum import Enum, auto
from queue import Queue
from typing import Optional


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
