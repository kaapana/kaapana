"""Unit tests for the write-back task.

The module imports ``data_api`` at top (installed in the base image) but only
imports kaapanapy lazily inside ``_amain``. We load it by path, swap in fake
DataClient/StorageClient that record into one event list, inject a fake kaapanapy
token helper, and assert the ensure-entity → upload → attach orchestration (and
that provenance is built from run-context env, not the manifest).
"""

import importlib.util
import json
import pathlib
import sys
import types

import pytest

MODULE_PATH = pathlib.Path(__file__).resolve().parents[1] / "files" / "upload_to_data_api.py"


def _load():
    spec = importlib.util.spec_from_file_location("upload_standalone", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeStorage:
    def __init__(self, events):
        self.events = events
        self.calls = []
        self.error = None
        self.recorded = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def upload(self, entity_id, files, store=None, unit="folder", immutable=False):
        self.events.append(("upload", entity_id))
        if self.error:
            raise self.error
        self.calls.append({"entity_id": entity_id, "files": list(files), "store": store, "unit": unit})
        self.contents = {name: getattr(content, "read", lambda: content)() for name, content in files}
        return {"store": store or "minio", "locator": {"key": f"proj/{entity_id}/", "is_prefix": True}}

    async def locations(self, entity_id):
        self.events.append(("locations", entity_id))
        return self.recorded


class _FakeData:
    def __init__(self, events):
        self.events = events
        self.existing = None
        self.ensured = []
        self.attached = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def ensure_entity(self, where, entity):
        self.events.append(("ensure",))
        self.ensured.append((where, entity))
        if self.existing is not None:
            return {"created": False, "entity": self.existing}
        return {"created": True, "entity": {**entity, "id": "minted-by-the-server"}}

    async def attach_metadata(self, entity_id, key, data):
        self.events.append(("attach", entity_id, key))
        self.attached.append((entity_id, key, data))


def _prep(mod, tmp_path, monkeypatch, *, manifest):
    channel = tmp_path / "results"
    channel.mkdir()
    (channel / "model.dummy").write_text("weights")
    (channel / "upload_manifest.json").write_text(json.dumps(manifest))

    events, constructed = [], []
    storage, data = _FakeStorage(events), _FakeData(events)

    def construct(fake):
        def _construct(*args, **kwargs):
            constructed.append(kwargs)
            return fake

        return _construct

    monkeypatch.setattr(mod, "StorageClient", construct(storage))
    monkeypatch.setattr(mod, "DataClient", construct(data))
    data.constructed = constructed

    fake_helper = types.ModuleType("kaapanapy.helper")
    fake_helper.get_project_user_access_token = lambda: "tok"
    kaapanapy = types.ModuleType("kaapanapy")
    kaapanapy.helper = fake_helper
    monkeypatch.setitem(sys.modules, "kaapanapy", kaapanapy)
    monkeypatch.setitem(sys.modules, "kaapanapy.helper", fake_helper)
    data.get_token = fake_helper.get_project_user_access_token

    # Run-context env the operator injects (individual tests may override/clear).
    monkeypatch.setenv("KAAPANA_DAG_ID", "data-api-finetune-demo_v1")
    monkeypatch.setenv("KAAPANA_WORKFLOW_RUN_ID", "run-1")
    monkeypatch.setenv("KAAPANA_TASK_ID", "upload_model")
    monkeypatch.setenv("KAAPANA_PROJECT_IDENTIFIER", "proj")

    monkeypatch.setattr("sys.argv", ["upload_to_data_api.py", "-i", str(channel)])
    return storage, data


_MANIFEST = {
    "metadata": {"model": {"name": "dummy", "trained_from_scratch": True}},
    "upstream_entity_ids": ["seg-1", "seg-2"],
}


def test_upload_creates_the_entity_then_writes_the_bytes_then_attaches_the_manifest_keys(tmp_path, monkeypatch):
    # The model picker selects by metadata.model, so it must never see an entity without bytes.
    mod = _load()
    storage, data = _prep(mod, tmp_path, monkeypatch, manifest=_MANIFEST)
    monkeypatch.setenv("KAAPANA_WORKFLOW_RUN_ID", "run-7")
    monkeypatch.setenv("KAAPANA_IMAGE", "reg/data-api-upload:1")

    mod.main()

    assert data.events == [("ensure",), ("upload", "minted-by-the-server"), ("attach", "minted-by-the-server", "model")]
    [(_, entity)] = data.ensured
    assert "storage_coordinates" not in entity
    assert sorted(entry["key"] for entry in entity["metadata"]) == ["permissions", "provenance"]
    [call] = storage.calls
    assert (call["store"], call["unit"]) == (None, "folder")
    assert [name for name, _ in call["files"]] == ["model.dummy"]
    assert data.attached == [("minted-by-the-server", "model", _MANIFEST["metadata"]["model"])]

    prov = {entry["key"]: entry["data"] for entry in entity["metadata"]}["provenance"]
    assert prov["workflow_name"] == "data-api-finetune-demo_v1"
    assert prov["workflow_run_id"] == "run-7"
    assert prov["task_id"] == "upload_model"
    assert prov["image"] == "reg/data-api-upload:1"
    assert prov["project"] == "proj"
    assert prov["upstream_entity_ids"] == ["seg-1", "seg-2"]
    assert "produced_at" in prov


def test_upload_store_and_unit_come_from_the_manifest(tmp_path, monkeypatch):
    mod = _load()
    storage, _ = _prep(mod, tmp_path, monkeypatch, manifest={**_MANIFEST, "store": "minio", "unit": "file"})
    mod.main()

    [call] = storage.calls
    assert (call["store"], call["unit"]) == ("minio", "file")


def test_upload_clients_ask_for_a_token_per_request_in_the_runs_project(tmp_path, monkeypatch):
    mod = _load()
    _, data = _prep(mod, tmp_path, monkeypatch, manifest=_MANIFEST)
    mod.main()

    assert data.constructed == [{"access_token": data.get_token, "project": "proj"}] * 2


def test_upload_failure_attaches_no_manifest_key(tmp_path, monkeypatch):
    mod = _load()
    storage, data = _prep(mod, tmp_path, monkeypatch, manifest=_MANIFEST)
    storage.error = RuntimeError("storage-api down")
    with pytest.raises(RuntimeError, match="storage-api down"):
        mod.main()

    assert data.events == [("ensure",), ("upload", "minted-by-the-server")]


@pytest.mark.parametrize(
    "missing", ["KAAPANA_DAG_ID", "KAAPANA_WORKFLOW_RUN_ID", "KAAPANA_TASK_ID", "KAAPANA_PROJECT_IDENTIFIER"]
)
def test_upload_fails_loud_without_run_context_env(tmp_path, monkeypatch, missing):
    mod = _load()
    storage, data = _prep(mod, tmp_path, monkeypatch, manifest=_MANIFEST)
    # Simulate the operator env-injection NOT reaching the pod.
    monkeypatch.delenv(missing)
    with pytest.raises(RuntimeError, match=f"run-context env.*{missing}"):
        mod.main()
    assert data.events == []


def test_upload_refuses_an_identifier_the_data_api_cannot_store(tmp_path, monkeypatch):
    mod = _load()
    storage, data = _prep(mod, tmp_path, monkeypatch, manifest=_MANIFEST)
    monkeypatch.setenv("KAAPANA_WORKFLOW_RUN_ID", "r" * 500)
    with pytest.raises(RuntimeError, match="at most 512"):
        mod.main()
    assert data.events == []


def test_upload_entity_carries_the_task_identifier_and_the_project(tmp_path, monkeypatch):
    mod = _load()
    _, data = _prep(mod, tmp_path, monkeypatch, manifest=_MANIFEST)
    mod.main()

    identifier = "workflow-task:data-api-finetune-demo_v1/run-1/upload_model"
    written_by_task = {"type": "filter", "field": "alternative_identifiers", "op": "contains", "value": identifier}
    [(where, entity)] = data.ensured
    assert where == written_by_task
    assert entity["alternative_identifiers"] == [identifier]
    assert {"key": "permissions", "data": {"project": "proj", "owner": None}, "artifacts": []} in entity["metadata"]


def test_upload_retry_after_a_complete_attempt_writes_nothing(tmp_path, monkeypatch):
    mod = _load()
    storage, data = _prep(mod, tmp_path, monkeypatch, manifest=_MANIFEST)
    data.existing = {"id": "first-attempt", "metadata": [{"key": "provenance"}, {"key": "model"}]}
    storage.recorded = [{"store": "minio", "locator": {"key": "proj/first-attempt/", "is_prefix": True}}]
    mod.main()
    assert data.events == [("ensure",), ("locations", "first-attempt")]


@pytest.mark.parametrize(
    "manifest",
    [{"upstream_entity_ids": []}, {"metadata": {"provenance": {"workflow_name": "forged"}}}],
    ids=["no-keys", "only-trusted-keys"],
)
def test_upload_retry_after_a_failed_upload_writes_the_bytes_even_without_manifest_keys(
    tmp_path, monkeypatch, manifest
):
    mod = _load()
    storage, data = _prep(mod, tmp_path, monkeypatch, manifest=manifest)
    data.existing = {"id": "first-attempt", "metadata": [{"key": "provenance"}, {"key": "permissions"}]}
    mod.main()
    assert data.events == [("ensure",), ("locations", "first-attempt"), ("upload", "first-attempt")]


def test_upload_retry_after_an_incomplete_attempt_writes_its_entity_again(tmp_path, monkeypatch):
    # The same entity renders the same keys, so the retry overwrites the first attempt's objects.
    mod = _load()
    _, data = _prep(mod, tmp_path, monkeypatch, manifest=_MANIFEST)
    data.existing = {"id": "first-attempt", "metadata": [{"key": "provenance"}, {"key": "permissions"}]}
    mod.main()
    assert data.events == [("ensure",), ("upload", "first-attempt"), ("attach", "first-attempt", "model")]
    assert all("id" not in entity for _, entity in data.ensured)


def test_upload_sends_open_files_not_their_bytes(tmp_path, monkeypatch):
    mod = _load()
    storage, _ = _prep(mod, tmp_path, monkeypatch, manifest=_MANIFEST)
    mod.main()

    [(_, handle)] = storage.calls[0]["files"]
    assert not isinstance(handle, bytes) and handle.closed
    assert storage.contents == {"model.dummy": b"weights"}


def test_upload_manifest_cannot_supply_provenance_or_permissions(tmp_path, monkeypatch):
    mod = _load()
    forged = {
        **_MANIFEST,
        "metadata": {
            **_MANIFEST["metadata"],
            "provenance": {"workflow_name": "forged"},
            "permissions": {"project": "other"},
        },
    }
    _, data = _prep(mod, tmp_path, monkeypatch, manifest=forged)
    mod.main()

    [(_, entity)] = data.ensured
    by_key = {entry["key"]: entry["data"] for entry in entity["metadata"]}
    assert by_key["provenance"]["workflow_name"] == "data-api-finetune-demo_v1"
    assert by_key["permissions"]["project"] == "proj"
    assert [key for _, key, _ in data.attached] == ["model"]


def test_upload_fails_without_manifest(tmp_path, monkeypatch):
    mod = _load()
    channel = tmp_path / "results"
    channel.mkdir()
    (channel / "model.dummy").write_text("w")
    fake_helper = types.ModuleType("kaapanapy.helper")
    fake_helper.get_project_user_access_token = lambda: "tok"
    kaapanapy = types.ModuleType("kaapanapy")
    kaapanapy.helper = fake_helper
    monkeypatch.setitem(sys.modules, "kaapanapy", kaapanapy)
    monkeypatch.setitem(sys.modules, "kaapanapy.helper", fake_helper)
    monkeypatch.setattr("sys.argv", ["upload_to_data_api.py", "-i", str(channel)])
    # Run-context present so we get past the guard to the manifest check.
    monkeypatch.setenv("KAAPANA_DAG_ID", "dag")
    monkeypatch.setenv("KAAPANA_WORKFLOW_RUN_ID", "run")
    monkeypatch.setenv("KAAPANA_TASK_ID", "task")
    monkeypatch.setenv("KAAPANA_PROJECT_IDENTIFIER", "proj")
    with pytest.raises(RuntimeError, match="upload_manifest"):
        mod.main()
