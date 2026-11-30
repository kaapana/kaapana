"""Unit tests for the ensure-data-schema task.

The module imports ``data_api`` at top (installed in the base image) but only
imports ``kaapanapy`` lazily inside ``_amain``. We load it by path, swap in a fake
DataClient, inject a fake kaapanapy token helper, then assert the schema is
well-formed and that ``_amain`` registers it under the expected key, only if absent.
"""

import asyncio
import importlib.util
import json
import pathlib
import sys
import types

import httpx
import pytest

MODULE_PATH = pathlib.Path(__file__).resolve().parents[1] / "files" / "ensure_data_schema.py"


class _FakeData:
    def __init__(self, keys=(), refuse=None, registered_meanwhile=()):
        self.keys = list(keys)
        self.registered = []
        self.refuse = refuse
        self.registered_meanwhile = list(registered_meanwhile)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def list_metadata_keys(self):
        return self.keys

    async def register_metadata_schema(self, key, schema):
        if self.refuse:
            self.keys += self.registered_meanwhile
            request = httpx.Request("POST", f"http://data-api/v1/metadata/keys/{key}")
            raise httpx.HTTPStatusError(
                "refused", request=request, response=httpx.Response(self.refuse, request=request)
            )
        self.registered.append((key, schema))


def _load():
    spec = importlib.util.spec_from_file_location("ensure_data_schema_standalone", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_schema_is_json_serialisable_object():
    mod = _load()
    schema = mod.FINETUNE_NOTE_SCHEMA
    assert json.loads(json.dumps(schema)) == schema
    assert schema["type"] == "object"
    assert schema["$schema"].endswith("draft-07/schema#")
    # Permissive so the demo can attach arbitrary note fields.
    assert schema["additionalProperties"] is True
    assert set(schema["properties"]) >= {"note", "reviewed"}


def _run(mod, monkeypatch, fake_data):
    monkeypatch.setattr(mod, "DataClient", lambda *a, **k: fake_data)

    fake_helper = types.ModuleType("kaapanapy.helper")
    fake_helper.get_project_user_access_token = lambda: "tok"
    kaapanapy = types.ModuleType("kaapanapy")
    kaapanapy.helper = fake_helper
    monkeypatch.setitem(sys.modules, "kaapanapy", kaapanapy)
    monkeypatch.setitem(sys.modules, "kaapanapy.helper", fake_helper)

    asyncio.run(mod._amain())


def test_amain_registers_under_finetune_note_key(monkeypatch):
    mod = _load()
    fake_data = _FakeData(keys=["model", "provenance"])
    _run(mod, monkeypatch, fake_data)

    assert fake_data.registered == [(mod.FINETUNE_NOTE_KEY, mod.FINETUNE_NOTE_SCHEMA)]
    assert mod.FINETUNE_NOTE_KEY == "finetune-note"


def test_amain_keeps_a_registered_schema(monkeypatch):
    # Replacing a schema is admin-only, and an edit made in the Schema Manager must survive the next run.
    mod = _load()
    fake_data = _FakeData(keys=["model", mod.FINETUNE_NOTE_KEY])
    _run(mod, monkeypatch, fake_data)

    assert fake_data.registered == []


def test_amain_takes_a_refusal_for_a_key_registered_concurrently(monkeypatch):
    # The other run's register won; a non-admin's second register would be a replace, which is refused.
    mod = _load()
    fake_data = _FakeData(refuse=403, registered_meanwhile=[mod.FINETUNE_NOTE_KEY])
    _run(mod, monkeypatch, fake_data)

    assert fake_data.registered == []


@pytest.mark.parametrize("status, meanwhile", [(403, []), (500, ["finetune-note"])], ids=["key-missing", "not-403"])
def test_amain_raises_other_refusals(monkeypatch, status, meanwhile):
    mod = _load()
    with pytest.raises(httpx.HTTPStatusError):
        _run(mod, monkeypatch, _FakeData(refuse=status, registered_meanwhile=meanwhile))
