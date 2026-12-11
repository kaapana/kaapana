import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, model_validator

SUPPORTED_LOG_LEVELS = ["DEBUG", "INFO", "WARN", "ERROR"]


def validate_registry_name(registry: str) -> bool:
    """Validates the Docker registry format."""
    registry_pattern = re.compile(r"^[a-z0-9.-]+(?::[0-9]+)?$")
    full_registry_path = re.compile(r"^([a-z0-9.-]+(?::[0-9]+)?)/([a-z0-9._-]+(?:/[a-z0-9._-]+)*)$")
    return bool(registry_pattern.match(registry) or full_registry_path.match(registry))


class BuildConfig(BaseModel):
    # Registry
    default_registry: str
    registry_username: str
    registry_password: str
    registry_login: bool = True
    plain_http: bool = False
    docker_io_mirrors: list[str] = Field(default_factory=list)

    # Executables
    helm_executable: str = "helm"

    # Build Script
    build_dir: Path
    kaapana_dir: Path
    version_latest: bool = False
    container_engine: str
    exit_on_error: bool
    log_level: str
    enable_build_kit: bool = True  # Docker BuildKit: https://docs.docker.com/develop/develop-images/build_enhancements/
    cache_from: bool | None = False
    cache_to: bool | None = False
    cache_to_registry: str | None = None
    cache_to_username: str | None = None
    cache_to_password: str | None = None
    cache_from_registry: str | None = None
    cache_from_username: str | None = None
    cache_from_password: str | None = None
    cache_tag: str | None = "cache"
    keep_buildx_builder: bool = False
    parallel_processes: int
    max_build_rounds: int = 5
    max_push_retries: int = 30

    # Build Target
    interactive: bool = False
    containers_to_build_by_charts: list[str] = Field(default_factory=list)
    containers_to_build: list[str] = Field(default_factory=list)

    # Build steps
    lint_charts: bool = True
    lint_charts_strict: bool = False
    changed_files: list[Path] = Field(default_factory=list)
    package_charts: bool = True
    build_containers: bool = True
    push: bool = True

    # Others
    http_proxy: str | None
    include_model_weights: bool = False
    push_to_microk8s: bool
    create_offline_installation: bool
    publish_offline_installer: bool = False
    export_platform_images_tarball: bool = True
    offline_image_platform: str | None = None
    offline_extra_files: list[str] = Field(default_factory=list)
    platform_filter: str
    external_source_dirs: list[Path] = Field(default_factory=list)
    build_ignore_patterns: list[str] = Field(default_factory=list)

    # Additional Details
    vulnerability_scan: bool
    vulnerability_severity_level: list[str]
    configuration_check: bool
    configuration_check_severity_level: list[str]
    enable_image_stats: bool
    create_sboms: bool
    offline_packages_scan: bool
    trivy_executable: str = "trivy"
    trivy_timeout: int = 10000

    snap_download_timeout: int = 600
    helm_download_timeout: int = 10
    save_image_timeout: int = 6000

    publish_offline_installer_timeout: float = 60.0

    @model_validator(mode="before")
    @classmethod
    def preprocess_lists(cls, data: dict[str, Any]) -> dict[str, Any]:
        # Convert CSV strings to lists
        for field_name in [
            "build_ignore_patterns",
            "containers_to_build_by_charts",
            "containers_to_build",
            "vulnerability_severity_level",
            "configuration_check_severity_level",
            "offline_extra_files",
        ]:
            if field_name in data and isinstance(data[field_name], str):
                data[field_name] = [x.strip() for x in data[field_name].split(",") if x.strip()]

        if "external_source_dirs" in data and isinstance(data["external_source_dirs"], str):
            data["external_source_dirs"] = [
                Path(x.strip()) for x in data["external_source_dirs"].split(",") if x.strip()
            ]

        return data

    @model_validator(mode="after")
    def validate_all(self) -> "BuildConfig":
        # Validate default_registry format unless the run never pushes
        if self.default_registry and self.push:
            validate_registry_name(self.default_registry)

        # Validate log_level
        if self.log_level not in SUPPORTED_LOG_LEVELS:
            raise ValueError(f"Unsupported log level: {self.log_level}")

        # Validate external_source_dirs existence
        for path in self.external_source_dirs:
            if not path.is_dir():
                raise ValueError(f"External source dir does not exist: {path}")

        # Validate platforms directory exists inside kaapana_dir
        platforms_dir = self.kaapana_dir / "platforms"
        if not platforms_dir.is_dir():
            raise ValueError(f"`platforms` directory not found in {self.kaapana_dir}")

        if self.cache_enabled and self.container_engine != "docker":
            raise ValueError(
                "Registry build cache (--cache-from/--cache-to) requires "
                f"--container-engine docker, got {self.container_engine!r}."
            )

        # Cache-to/cache-from each get their own dedicated registry + creds,
        # falling back to the default registry/credentials when not set
        # explicitly -- so a single-registry setup needs no extra config,
        # while a dedicated cache registry can still be configured with its
        # own login.
        if self.cache_to:
            self.cache_to_registry = self.cache_to_registry or self.default_registry
            self.cache_to_username = self.cache_to_username or self.registry_username
            self.cache_to_password = self.cache_to_password or self.registry_password
            if self.cache_to_registry:
                validate_registry_name(self.cache_to_registry)

        if self.cache_from:
            self.cache_from_registry = self.cache_from_registry or self.default_registry
            self.cache_from_username = self.cache_from_username or self.registry_username
            self.cache_from_password = self.cache_from_password or self.registry_password
            if self.cache_from_registry:
                validate_registry_name(self.cache_from_registry)

        SEVERITY_LEVELS = ["CRITICAL", "HIGH", "MEDIUM", "LOW"]

        for field_name in [
            "vulnerability_severity_level",
            "configuration_check_severity_level",
        ]:
            levels = getattr(self, field_name)

            # Default to all severities if None
            if not levels:
                setattr(self, field_name, SEVERITY_LEVELS.copy())
                continue

            # Normalize + validate
            normalized = []
            for lvl in levels:
                lvl_upper = lvl.upper()
                if lvl_upper in SEVERITY_LEVELS:
                    normalized.append(lvl_upper)
                else:
                    raise ValueError(
                        f"Invalid severity level '{lvl}' for {field_name}. Must be one of: {SEVERITY_LEVELS}"
                    )
            setattr(self, field_name, normalized)
        return self

    @property
    def cache_enabled(self) -> bool:
        return bool(self.cache_from or self.cache_to)

    @property
    def scan_requested(self) -> bool:
        return bool(
            self.configuration_check or self.create_sboms or self.vulnerability_scan or self.offline_packages_scan
        )

    @property
    def logs_in_to_registry(self) -> bool:
        return self.registry_login and (self.push or self.scan_requested)

    @property
    def collects_containers(self) -> bool:
        # Charts resolve their containers, so packaging needs them without a container build.
        return self.build_containers or self.package_charts or self.scan_requested

    @property
    def selects_containers(self) -> bool:
        # The scanner works on the selection.
        return self.build_containers or self.scan_requested

    @property
    def needs_container_engine(self) -> bool:
        return self.build_containers or self.logs_in_to_registry

    def flag_errors(self) -> list[str]:
        """Flag combinations without a defined meaning."""
        errors = []
        if self.lint_charts_strict and not self.lint_charts:
            errors.append("--lint-charts-strict cannot be combined with --no-lint-charts.")
        if self.changed_files and not self.lint_charts_strict:
            errors.append("--changed-file requires --lint-charts-strict.")
        if self.publish_offline_installer and not self.create_offline_installation:
            errors.append("--publish-offline-installer requires --create-offline-installation.")
        if self.publish_offline_installer and not self.push:
            errors.append("--publish-offline-installer cannot be combined with --no-push.")
        if (self.create_offline_installation or self.publish_offline_installer) and not self.build_containers:
            errors.append(
                "--create-offline-installation and --publish-offline-installer cannot be combined with "
                "--no-build-containers."
            )
        if not self.export_platform_images_tarball and not self.create_offline_installation:
            errors.append("--no-export-platform-images-tarball requires --create-offline-installation.")
        return errors

    def log_self(self, logger):
        fields = self.model_dump(
            exclude={
                "registry_username",
                "registry_password",
                "cache_to_username",
                "cache_to_password",
                "cache_from_username",
                "cache_from_password",
            }
        )
        for field_name, value in sorted(fields.items()):
            logger.info(f"{field_name}: {value}")
