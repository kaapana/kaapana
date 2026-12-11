from app.config import ProviderConfig
from app.providers.base import ProviderError, ProviderStatus, SchedulerProvider


def build_provider(config: ProviderConfig) -> SchedulerProvider:
    if config.type == "docker":
        from app.providers.docker import DockerProvider
        from app.providers.ssh import SshTransport

        ssh = SshTransport(config.docker_ssh) if config.docker_ssh else None
        return DockerProvider(
            binary=config.docker_binary, network=config.docker_network, ssh=ssh, user=config.docker_user
        )
    if config.type == "lsf":
        from app.providers.lsf import LsfProvider
        from app.providers.monitor import ClusterMonitor
        from app.providers.ssh import SshTransport

        ssh = SshTransport(config.lsf.ssh) if config.lsf.ssh else None
        monitor = ClusterMonitor(config.lsf.monitor, config.lsf.queues.values()) if config.lsf.monitor else None
        return LsfProvider(config.lsf, ssh=ssh, monitor=monitor)
    raise ValueError(f"unknown provider type {config.type!r}")


__all__ = ["ProviderError", "ProviderStatus", "SchedulerProvider", "build_provider"]
