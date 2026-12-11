import re
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from remote_compute_contract import CapabilityLimits, Profile


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    GATEWAY_CONFIG: str = "/etc/remote-compute-gateway/gateway.yaml"
    LOG_LEVEL: str = "INFO"


class SshConfig(BaseModel):
    """
    Another machine the provider runs its commands on. The host key must already be in known_hosts_file.
    """

    model_config = ConfigDict(extra="forbid")
    host: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]*$")
    user: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_.-]*$")
    port: int = Field(22, ge=1, le=65535)
    key_file: Path
    known_hosts_file: Path


REMOTE_PATH_PATTERN = r"^/[A-Za-z0-9._/-]*$"
NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"


class MonitorConfig(BaseModel):
    """
    The optional cluster-monitor API of the DKFZ. The lsf provider reads the state of waiting and running jobs there and asks
    LSF only about the rest. The key must belong to the user the jobs run as, because the monitor only shows a user's
    own jobs. queues lists the LSF queues of each of the monitor's job lists; jobs in other queues go to LSF.
    """

    model_config = ConfigDict(extra="forbid")
    url: str = Field(pattern=r"^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._/-]*)?$")
    token_file: Path
    max_age_s: int = Field(300, ge=10)
    timeout_s: int = Field(10, ge=1)
    queues: Dict[Literal["cpu", "gpu"], List[str]]


class LsfConfig(BaseModel):
    """
    LSF cluster the provider submits to, locally or over ssh from a submission host.
    job_root must be visible to the compute nodes, e.g. a shared home or project directory.
    profile_script, if given, is sourced before every command, e.g. /opt/lsf/conf/profile.lsf to put bsub on the PATH.
    apptainer_cache_dir, if given, holds the images Apptainer downloads, instead of ~/.apptainer/cache.
    """

    model_config = ConfigDict(extra="forbid")
    queues: Dict[str, str] = Field(min_length=1)
    job_root: str = Field(pattern=REMOTE_PATH_PATTERN)
    profile_script: Optional[str] = Field(None, pattern=REMOTE_PATH_PATTERN)
    apptainer_binary: str = Field("apptainer", pattern=r"^[A-Za-z0-9._/-]+$")
    apptainer_cache_dir: Optional[str] = Field(None, pattern=REMOTE_PATH_PATTERN)
    isolate_network: bool = True
    writable_tmpfs: bool = True
    ssh: Optional[SshConfig] = None
    monitor: Optional[MonitorConfig] = None
    max_output_bytes: int = Field(10 * 1024**3, ge=0)
    transfer_timeout_s: int = Field(3600, ge=1)

    @model_validator(mode="after")
    def _check_names(self) -> "LsfConfig":
        for profile, queue in self.queues.items():
            if not re.fullmatch(NAME_PATTERN, queue):
                raise ValueError(f"queue {queue!r} of profile {profile!r} is not a valid LSF queue name")
        for name in ("job_root", "apptainer_cache_dir"):
            path = getattr(self, name)
            if path is not None and (path.rstrip("/") == "" or ".." in path.split("/")):
                raise ValueError(f"{name} {path!r} must be a directory below /, without '..'")
        return self


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["docker", "lsf"]
    docker_binary: str = "docker"
    docker_network: str = "none"
    docker_ssh: Optional[SshConfig] = None
    docker_user: Optional[str] = Field(None, pattern=r"^[0-9]+(:[0-9]+)?$")
    lsf: Optional[LsfConfig] = None

    @model_validator(mode="after")
    def _lsf_needs_settings(self) -> "ProviderConfig":
        if self.type == "lsf" and self.lsf is None:
            raise ValueError("provider type lsf needs the lsf settings")
        return self


class GatewayConfig(BaseModel):
    """
    Administrator configuration of one gateway. Profiles map to local scheduler settings in the provider,
    workflows only ever see their names and limits.
    """

    model_config = ConfigDict(extra="forbid")
    backend_id: str
    token_file: Path
    data_dir: Path
    profiles: List[Profile]
    limits: CapabilityLimits
    allowed_image_prefixes: List[str] = Field(min_length=1)
    staging_retention_s: int = Field(7 * 24 * 3600, ge=60)
    lease_s: Optional[int] = Field(900, ge=60)
    status_interval_s: int = Field(60, ge=0)
    max_job_log_bytes: int = Field(100 * 1024**2, ge=1024)
    provider: ProviderConfig

    @model_validator(mode="after")
    def _every_profile_has_a_queue(self) -> "GatewayConfig":
        if self.provider.type == "lsf":
            missing = [p.name for p in self.profiles if p.name not in self.provider.lsf.queues]
            if missing:
                raise ValueError(f"no LSF queue configured for profiles {missing}")
        return self


def load_gateway_config(path: Path) -> GatewayConfig:
    return GatewayConfig(**yaml.safe_load(Path(path).read_text()))


@lru_cache
def get_settings() -> Settings:
    return Settings()
