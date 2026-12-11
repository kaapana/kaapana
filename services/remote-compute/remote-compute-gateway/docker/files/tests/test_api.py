import io
import json
import tarfile

import pytest
from conftest import AUTH, IMAGE, make_spec, refresh, sha256, stage, tar_bytes


def submit(client, spec, key="run-1-checksum"):
    return client.post("/v1/jobs", content=json.dumps(spec), headers={**AUTH, "Idempotency-Key": key})


def run_to_end(client, job_id, limit=10):
    for _ in range(limit):
        refresh(client)
        status = client.get(f"/v1/jobs/{job_id}", headers=AUTH).json()
        if status["state"] in ("SUCCEEDED", "FAILED", "CANCELED"):
            return status
    raise AssertionError("job never finished")


def test_health_needs_no_token(client):
    assert client.get("/health").json() == {"status": "ok", "provider": "reachable"}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "test-token"}])
def test_api_requires_the_token(client, headers):
    response = client.get("/v1/capabilities", headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


@pytest.mark.parametrize("channel", ["Data", "data%0A"])
def test_upload_refuses_invalid_channel_names(client, channel):
    staging_id = client.post("/v1/staging", headers=AUTH).json()["staging_id"]
    data = tar_bytes({"a.txt": b"alpha"})
    response = client.put(
        f"/v1/staging/{staging_id}/inputs/{channel}", content=data, headers={**AUTH, "X-Content-SHA256": sha256(data)}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_failed"


def test_capabilities(client):
    capabilities = client.get("/v1/capabilities", headers=AUTH).json()
    assert capabilities["api_version"] == "0"
    assert capabilities["backend_id"] == "fake"
    assert capabilities["staging_modes"] == ["gateway-transfer"]
    assert [p["name"] for p in capabilities["profiles"]] == ["cpu-default"]
    assert capabilities["lease_s"] == 900


def test_full_job_lifecycle(client, config):
    staging_id = stage(client)
    response = submit(client, make_spec(staging_id))
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["staging_id"] == staging_id and created["state"] == "QUEUED"

    status = run_to_end(client, created["job_id"])
    assert status["state"] == "SUCCEEDED" and status["exit_code"] == 0
    assert status["started_at"] and status["finished_at"]

    manifest = client.get(f"/v1/jobs/{created['job_id']}/manifest", headers=AUTH).json()
    assert manifest["image"] == IMAGE
    [output] = manifest["outputs"]
    assert output["channel"] == "result" and output["file_count"] == 1

    archive = client.get(f"/v1/jobs/{created['job_id']}/outputs/result", headers=AUTH)
    assert archive.headers["X-Content-SHA256"] == output["sha256"] == sha256(archive.content)
    with tarfile.open(fileobj=io.BytesIO(archive.content)) as tar:
        checksums = tar.extractfile("checksums.txt").read().decode()
    assert "data/a.txt" in checksums and "data/sub/b.txt" in checksums

    logs = client.get(f"/v1/jobs/{created['job_id']}/logs", headers=AUTH).json()
    assert logs["data"] == "hashed 2 files\n" and logs["eof"]

    assert client.delete(f"/v1/staging/{staging_id}", headers=AUTH).status_code == 204
    assert not (config.data_dir / "staging" / staging_id).exists()


def test_repeated_submission_returns_original_job(client):
    staging_id = stage(client)
    first = submit(client, make_spec(staging_id)).json()
    retry_staging = stage(client)
    again = submit(client, make_spec(retry_staging))
    assert again.status_code == 200
    assert again.json()["job_id"] == first["job_id"]
    assert again.json()["staging_id"] == staging_id


def test_same_key_different_request_conflicts(client):
    staging_id = stage(client)
    submit(client, make_spec(staging_id))
    response = submit(client, make_spec(stage(client), command=["python3", "other.py"]))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "idempotency_conflict"


def upload_leftovers(config):
    return [path for path in config.data_dir.iterdir() if path.name.startswith("tmp")]


def test_upload_checksum_mismatch(client, config):
    staging_id = client.post("/v1/staging", headers=AUTH).json()["staging_id"]
    body = tar_bytes({"a.txt": b"alpha"})
    response = client.put(
        f"/v1/staging/{staging_id}/inputs/data", content=body, headers={**AUTH, "X-Content-SHA256": "0" * 64}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "checksum_mismatch"
    assert upload_leftovers(config) == []


def test_upload_rejects_path_traversal(client, config):
    staging_id = client.post("/v1/staging", headers=AUTH).json()["staging_id"]
    body = tar_bytes({"../../escape.txt": b"evil"})
    response = client.put(
        f"/v1/staging/{staging_id}/inputs/data", content=body, headers={**AUTH, "X-Content-SHA256": sha256(body)}
    )
    assert response.status_code == 400
    assert "escapes" in response.json()["error"]["message"]
    assert not list(config.data_dir.rglob("escape.txt"))


def test_upload_size_limit(client, config):
    staging_id = client.post("/v1/staging", headers=AUTH).json()["staging_id"]
    body = tar_bytes({"big.bin": b"x" * (2 * 1024 * 1024)})
    response = client.put(
        f"/v1/staging/{staging_id}/inputs/data", content=body, headers={**AUTH, "X-Content-SHA256": sha256(body)}
    )
    assert response.status_code == 413
    assert upload_leftovers(config) == []


def test_invalid_channel_name(client):
    staging_id = client.post("/v1/staging", headers=AUTH).json()["staging_id"]
    response = client.put(
        f"/v1/staging/{staging_id}/inputs/Bad%20Name", content=b"", headers=AUTH | {"X-Content-SHA256": ""}
    )
    assert response.status_code == 400


def test_invalid_spec_errors_dont_echo_values(client):
    staging_id = stage(client)
    spec = make_spec(staging_id, env=[{"name": "API_TOKEN", "value": "do-not-echo"}])
    response = submit(client, spec)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_failed"
    assert "do-not-echo" not in response.text


def test_missing_idempotency_key(client):
    response = client.post("/v1/jobs", content=json.dumps(make_spec(stage(client))), headers=AUTH)
    assert response.status_code == 400


def test_cancel(client, provider):
    staging_id = stage(client)
    job_id = submit(client, make_spec(staging_id)).json()["job_id"]
    response = client.delete(f"/v1/jobs/{job_id}", headers=AUTH)
    assert response.status_code == 202
    assert response.json()["state"] == "CANCELED"
    again = client.delete(f"/v1/jobs/{job_id}", headers=AUTH)
    assert again.status_code == 200
    assert again.json()["state"] == "CANCELED"
    assert client.get(f"/v1/jobs/{job_id}/outputs/result", headers=AUTH).status_code == 404


def test_unknown_resources_are_404(client):
    assert client.get("/v1/jobs/job_missing", headers=AUTH).status_code == 404
    assert client.delete("/v1/staging/stg_missing", headers=AUTH).status_code == 404


def test_manifest_waits_for_the_job(client):
    job_id = submit(client, make_spec(stage(client))).json()["job_id"]
    assert client.get(f"/v1/jobs/{job_id}/manifest", headers=AUTH).status_code == 409


def test_staging_of_running_job_cannot_be_deleted(client):
    staging_id = stage(client)
    submit(client, make_spec(staging_id))
    assert client.delete(f"/v1/staging/{staging_id}", headers=AUTH).status_code == 409


def test_invalid_log_cursor_is_a_bad_request(client):
    job_id = submit(client, make_spec(stage(client))).json()["job_id"]
    response = client.get(f"/v1/jobs/{job_id}/logs", params={"cursor": "abc"}, headers=AUTH)
    assert response.status_code == 400 and response.json()["error"]["code"] == "validation_failed"
