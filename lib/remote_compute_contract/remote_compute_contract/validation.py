from typing import List

from remote_compute_contract.models import API_VERSION, Capabilities, JobSpec


class CapabilityMismatch(ValueError):
    def __init__(self, problems: List[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def check_against_capabilities(spec: JobSpec, capabilities: Capabilities, staging_mode: str) -> None:
    """
    Raise CapabilityMismatch with every problem found if the backend can't serve spec.
    Used by the Kaapana client before submitting and by the gateway on receipt.
    """
    problems: List[str] = []

    if capabilities.api_version != API_VERSION:
        problems.append(f"gateway speaks API v{capabilities.api_version}, client speaks v{API_VERSION}")
    if spec.backend_id != capabilities.backend_id:
        problems.append(f"request is for backend {spec.backend_id!r}, gateway serves {capabilities.backend_id!r}")
    if spec.runtime.type not in capabilities.runtimes:
        problems.append(f"runtime {spec.runtime.type!r} is not supported")
    if staging_mode not in capabilities.staging_modes:
        problems.append(f"staging mode {staging_mode!r} is not supported")

    profile = capabilities.profile(spec.profile)
    if profile is None:
        known = ", ".join(p.name for p in capabilities.profiles) or "none"
        problems.append(f"unknown profile {spec.profile!r} (available: {known})")
    else:
        for field in ("cpus", "memory_mib", "walltime_s", "gpus"):
            requested = getattr(spec.resources, field)
            allowed = getattr(profile.max, field)
            if requested > allowed:
                problems.append(f"{field}={requested} exceeds profile {profile.name!r} maximum {allowed}")

    if problems:
        raise CapabilityMismatch(problems)
