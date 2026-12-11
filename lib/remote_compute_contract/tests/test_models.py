import pytest
from pydantic import ValidationError
from remote_compute_contract import (
    Capabilities,
    CapabilityMismatch,
    JobSpec,
    JobState,
    check_against_capabilities,
    scheduler_job_name,
)

DIGEST = "sha256:" + "a" * 64


def make_spec(**overrides) -> JobSpec:
    spec = {
        "kaapana": {"workflow_run_id": "run-1", "dag_id": "demo", "task_id": "checksum"},
        "backend_id": "fake",
        "profile": "cpu-default",
        "resources": {"cpus": 2, "memory_mib": 1024, "walltime_s": 600, "gpus": 0},
        "runtime": {"type": "container", "image": f"registry.example/checksum@{DIGEST}"},
        "command": ["python3", "-u", "checksum.py"],
        "env": [{"name": "HASH_ALGO", "value": "sha256"}],
        "staging_id": "stg_1",
        "inputs": [{"channel": "data", "mounted_path": "/home/checksum/data"}],
        "outputs": [{"channel": "result", "mounted_path": "/home/checksum/result"}],
    }
    spec.update(overrides)
    return JobSpec(**spec)


def make_capabilities(**overrides) -> Capabilities:
    capabilities = {
        "backend_id": "fake",
        "profiles": [{"name": "cpu-default", "max": {"cpus": 8, "memory_mib": 32768, "walltime_s": 86400, "gpus": 0}}],
        "limits": {"max_input_bytes": 10 * 1024**3, "max_log_bytes": 10 * 1024**2},
    }
    capabilities.update(overrides)
    return Capabilities(**capabilities)


def test_valid_spec_roundtrip():
    spec = make_spec()
    assert JobSpec.model_validate_json(spec.model_dump_json()) == spec


def test_digest_is_stable_and_sensitive():
    assert make_spec().digest() == make_spec().digest()
    assert make_spec().digest() != make_spec(command=["python3", "other.py"]).digest()


def test_digest_ignores_staging_id():
    assert make_spec().digest() == make_spec(staging_id="stg_2").digest()


@pytest.mark.parametrize(
    "image",
    [
        "registry.example/checksum:latest",
        "checksum",
        f"a b@{DIGEST}",
        f"--privileged@{DIGEST}",
        f"registry.example/kaapana/../evil/x@{DIGEST}",
        f"registry.example/kaapana/./x@{DIGEST}",
        f"registry.example//kaapana/x@{DIGEST}",
        f"registry.example/Kaapana/x@{DIGEST}",
        f"registry.example/kaapana/x/@{DIGEST}",
        f"registry.example/kaapana/x:tag:other@{DIGEST}",
        f"registry.example/kaapana/x@{DIGEST}\n",
    ],
)
def test_image_must_be_pinned_by_digest(image):
    with pytest.raises(ValidationError, match="pinned by digest"):
        make_spec(runtime={"type": "container", "image": image})


@pytest.mark.parametrize(
    "name", ["KAAPANA_CLIENT_SECRET", "project_user_password", "ACCESS_TOKEN", "MyToken", "1BAD", "WITH-DASH", "FOO\n"]
)
def test_unsafe_env_names_are_rejected(name):
    with pytest.raises(ValidationError):
        make_spec(env=[{"name": name, "value": "x"}])


def test_env_value_size_is_bounded():
    with pytest.raises(ValidationError, match="exceeds"):
        make_spec(env=[{"name": "BIG", "value": "x" * (32 * 1024 + 1)}])


def test_duplicate_env_names_are_rejected():
    with pytest.raises(ValidationError, match="unique"):
        make_spec(env=[{"name": "A", "value": "1"}, {"name": "A", "value": "2"}])


@pytest.mark.parametrize("channel", ["Data", "-data", "da ta", "x" * 64, "", "data\n"])
def test_channel_names_are_restricted(channel):
    with pytest.raises(ValidationError, match="channel name"):
        make_spec(inputs=[{"channel": channel, "mounted_path": "/in"}])


@pytest.mark.parametrize("path", ["relative/path", "/home/../etc", "/x,source=/etc", "/with space", "/x;y", "/in\n"])
def test_mounted_paths_must_be_absolute_and_clean(path):
    with pytest.raises(ValidationError, match="mounted_path"):
        make_spec(inputs=[{"channel": "data", "mounted_path": path}])


def test_mounted_paths_must_be_unique_across_inputs_and_outputs():
    with pytest.raises(ValidationError, match="mounted paths"):
        make_spec(outputs=[{"channel": "result", "mounted_path": "/home/checksum/data"}])


def test_unknown_fields_are_rejected():
    with pytest.raises(ValidationError):
        make_spec(queue="long")


def test_terminal_states():
    assert JobState.SUCCEEDED.is_terminal
    assert JobState.CANCELED.is_terminal
    assert not JobState.QUEUED.is_terminal
    assert not JobState.UNKNOWN.is_terminal


def test_scheduler_job_name_hides_identifiers():
    name = scheduler_job_name("demo-run-1-checksum")
    assert name.startswith("kc-") and len(name) == 15
    assert "demo" not in name and "checksum" not in name
    assert name == scheduler_job_name("demo-run-1-checksum")


def test_capabilities_accept_matching_spec():
    check_against_capabilities(make_spec(), make_capabilities(), "gateway-transfer")


def test_capabilities_report_every_problem():
    spec = make_spec(profile="gpu-default", backend_id="other")
    with pytest.raises(CapabilityMismatch) as error:
        check_against_capabilities(spec, make_capabilities(), "object-store")
    problems = " | ".join(error.value.problems)
    assert "backend" in problems
    assert "staging mode" in problems
    assert "unknown profile" in problems


def test_capabilities_enforce_profile_limits_and_gpus():
    spec = make_spec(resources={"cpus": 16, "memory_mib": 1024, "walltime_s": 600, "gpus": 1})
    with pytest.raises(CapabilityMismatch) as error:
        check_against_capabilities(spec, make_capabilities(), "gateway-transfer")
    assert any("cpus=16" in p for p in error.value.problems)
    assert any("gpus=1" in p for p in error.value.problems)


def test_profile_default_is_optional_and_reported():
    assert make_capabilities().profile("cpu-default").default is None
    profile = {
        "name": "cpu-default",
        "max": {"cpus": 8, "memory_mib": 32768, "walltime_s": 86400, "gpus": 0},
        "default": {"walltime_s": 1800},
    }
    default = make_capabilities(profiles=[profile]).profile("cpu-default").default
    assert (default.cpus, default.memory_mib, default.walltime_s, default.gpus) == (1, 2048, 1800, 0)


def test_profile_default_must_fit_the_maximum():
    profile = {
        "name": "cpu-default",
        "max": {"cpus": 2, "memory_mib": 4096, "walltime_s": 600, "gpus": 0},
        "default": {"cpus": 1, "memory_mib": 2048, "walltime_s": 1800},
    }
    with pytest.raises(ValidationError, match="walltime_s=1800 > 600"):
        make_capabilities(profiles=[profile])


def test_capabilities_reject_other_api_version():
    with pytest.raises(CapabilityMismatch, match="API v1"):
        check_against_capabilities(make_spec(), make_capabilities(api_version="1"), "gateway-transfer")


def test_workdir_is_optional_and_part_of_the_digest():
    without = make_spec()
    assert without.runtime.workdir is None
    with_workdir = make_spec(
        runtime={"type": "container", "image": f"registry.example/checksum@{DIGEST}", "workdir": "/kaapana/app"}
    )
    assert with_workdir.runtime.workdir == "/kaapana/app"
    assert with_workdir.digest() != without.digest()


@pytest.mark.parametrize("workdir", ["kaapana/app", "/kaapana/../etc", "/kaapana app", "/a;rm -rf /", "", "/app\n"])
def test_unsafe_workdir_is_rejected(workdir):
    with pytest.raises(ValidationError, match="workdir"):
        make_spec(runtime={"type": "container", "image": f"registry.example/checksum@{DIGEST}", "workdir": workdir})


@pytest.mark.parametrize(
    "image",
    [
        f"checksum@{DIGEST}",
        f"registry.example/checksum@{DIGEST}",
        f"registry.example:5000/kaapana/remote-checksum@{DIGEST}",
        f"registry.example/group/project/develop/remote_hello.v2@{DIGEST}",
        f"localhost/a__b/c-d@{DIGEST}",
        f"registry.example/kaapana/remote-checksum:0.7.0-348-g0703d7e3b@{DIGEST}",
    ],
)
def test_valid_image_references_are_accepted(image):
    assert make_spec(runtime={"type": "container", "image": image}).runtime.image == image
