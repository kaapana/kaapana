"""data-api and storage-api are fakes behind the clients the app calls them with; they read the rights in the
caller's token, which the app passes on unread."""

import functools
import json
import re
import sys
from pathlib import Path
from uuid import UUID

import httpx
import jwt
import pytest
from data_api_auth import Forbidden, Right, caller_from_claims, parse_project_header, resolve_scope

# Make `app` importable whatever directory pytest is invoked from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import storage  # noqa: E402

ENTITY = "3f1c2a9e-7b4d-4e8a-9c61-0d2b5f8e7a13"
PROJECT = "6c1b0f4e-2d4a-4f3e-9b5a-1c2d3e4f5a6b"
STUDY, SERIES = "1.2.826.0.1.7", "1.2.826.0.1.7.1"
MULTIPART = 'multipart/related; type="application/dicom"; boundary=fake-boundary'
UNTRUSTED = {"Content-Disposition": "attachment", "X-Content-Type-Options": "nosniff"}


def instance(sop_uid: str, number=None) -> dict:
    """An instance as storage-api's instance list gives it, without the series' attributes, as a search scoped to the
    series may give it."""
    entry = {"00080018": {"vr": "UI", "Value": [sop_uid]}}
    if number is not None:
        entry["00200013"] = {"vr": "IS", "Value": [number]}
    return entry


def header(sop_uid: str) -> dict:
    """The DICOM JSON header of an instance of the series, without AccessionNumber's value, ReferringPhysicianName
    and SeriesTime."""
    return {
        "00080008": {"vr": "CS", "Value": ["ORIGINAL", "PRIMARY", "AXIAL"]},
        "00080018": {"vr": "UI", "Value": [sop_uid]},
        "00080020": {"vr": "DA", "Value": ["20240131"]},
        "00080021": {"vr": "DA", "Value": ["20240131"]},
        "00080030": {"vr": "TM", "Value": ["101530.250"]},
        "00080050": {"vr": "SH"},
        "00080060": {"vr": "CS", "Value": ["CT"]},
        "00080061": {"vr": "CS", "Value": ["CT"]},
        "00081030": {"vr": "LO", "Value": ["CT THORAX"]},
        "0008103E": {"vr": "LO", "Value": ["Lung 1.0"]},
        "00100010": {"vr": "PN", "Value": [{"Alphabetic": "Doe^Jane", "Phonetic": "Dough^Jayne"}]},
        "00100020": {"vr": "LO", "Value": ["P-001"]},
        "00100030": {"vr": "DA", "Value": ["19700101"]},
        "00100040": {"vr": "CS", "Value": ["F"]},
        "0020000D": {"vr": "UI", "Value": [STUDY]},
        "0020000E": {"vr": "UI", "Value": [SERIES]},
        "00200010": {"vr": "SH", "Value": ["S1"]},
        "00200011": {"vr": "IS", "Value": [3]},
        "00200013": {"vr": "IS", "Value": [1]},
        "00201209": {"vr": "IS", "Value": [999]},
        "00280030": {"vr": "DS", "Value": ["0.7", 0.75]},
    }


def refusal(status: int, detail, headers=None) -> httpx.Response:
    """An answer with ``detail`` as FastAPI gives it, or with ``detail`` as the body if it is bytes."""
    if isinstance(detail, bytes):
        return httpx.Response(status, content=detail, headers=headers)
    return httpx.Response(status, json={"detail": detail}, headers=headers)


# storage-api's DICOM reads refusing a stored file it cannot serve, an object replaced while it was read, and a
# header too large to parse while another is.
UNSERVABLE = (422, "Instance 1.2.3.1: The file is no DICOM Part-10 file")
CHANGED = (409, "Instance 1.2.3.1 changed while it was read")
BUSY = (503, "Another header of more than 20000 elements is being read", {"Retry-After": "30"})
# data-api's and storage-api's answer to a token they cannot verify.
REFUSED_TOKEN = (401, "Missing or invalid access token", {"WWW-Authenticate": "Bearer"})


def retrieved(path: str) -> bytes:
    """What the fake storage-api streams for the ``path`` below an entity's DICOM root."""
    return f"bytes of {path or 'the series'}".encode()


class FakeStorageApi:
    """storage-api's DICOM reads of the series an entity holds: ``instances`` is its instance list, ``headers`` the
    header of each instance by SOPInstanceUID, and a retrieve streams ``retrieved(path)``. ``refusal``, a status, a
    detail and optionally headers, answers every request instead. ``clients_closed`` counts the closed clients."""

    def __init__(self) -> None:
        self.instances = [instance("1.2.3.1", 1), instance("1.2.3.2", 2)]
        self.headers = {uid: header(uid) for uid in ("1.2.3.1", "1.2.3.2")}
        self.refusal = None
        self.requests: list = []
        self.clients_closed = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.refusal is not None:
            return refusal(*self.refusal)
        path = re.sub(r"^/v1/entities/[^/]+/dicom/?", "", request.url.path)
        if path == "instances":
            if not self.instances:
                return refusal(404, f"No instances in series {SERIES}")
            return httpx.Response(200, json=self.instances)
        if path == "metadata":
            return httpx.Response(200, json=list(self.headers.values()))
        if path.endswith("/metadata"):
            return httpx.Response(200, json=[self.headers[path.split("/")[1]]])
        return httpx.Response(200, headers={"Content-Type": MULTIPART, **UNTRUSTED}, content=retrieved(path))


def series_entity(entity_id: str = ENTITY, study: str = STUDY, series: str = SERIES, record: bool = True) -> dict:
    """A series entity as data-api answers it, with a search record unless not ``record``."""
    metadata = [{"key": "permissions", "data": {"project": PROJECT, "owner": None}, "artifacts": []}]
    if record:
        data = {"StudyInstanceUID": study, "SeriesInstanceUID": series, "Modality": "CT"}
        metadata.append({"key": "dicomweb", "data": data, "artifacts": []})
    return {"id": entity_id, "alternative_identifiers": [f"dicom-series:{series}"], "metadata": metadata}


def _project_of(entity: dict):
    entry = next((entry for entry in entity["metadata"] if entry["key"] == "permissions"), None)
    return None if entry is None else UUID(entry["data"]["project"])


def _scope(request: httpx.Request, right: Right):
    """The projects ``right`` reaches for the caller, None for all, as data-api resolves them: none without the
    right's claim. Forbidden for a Project header outside them."""
    claims = jwt.decode(request.headers["authorization"].removeprefix("Bearer "), options={"verify_signature": False})
    return resolve_scope(caller_from_claims(claims), right, parse_project_header(request.headers.get("project")))


class FakeDataApi:
    """data-api's entity query: ``entities``, in creation order, answer a query by alternative identifier,
    ``page_size`` at most per page, within the projects data-api would let the caller read; a token it cannot read
    is refused. ``refusals`` maps a method and path to the status and detail that answer it instead."""

    def __init__(self) -> None:
        self.entities: list = []
        self.page_size = 100
        self.refusals: dict = {}
        self.requests: list = []

    def readable(self, request: httpx.Request) -> list:
        """The entities the caller may read metadata of; Forbidden for a Project header outside the caller's rights."""
        scope = _scope(request, Right.METADATA_READ)
        return [entity for entity in self.entities if scope is None or _project_of(entity) in scope]

    def query(self, payload: dict, readable: list) -> dict:
        where, keys = payload["where"], payload.get("metadata_keys")
        assert (where["field"], where["op"]) == ("alternative_identifiers", "contains")
        matched = [entity for entity in readable if where["value"] in entity["alternative_identifiers"]]
        ids = [entity["id"] for entity in matched]
        start = 0 if payload.get("cursor") is None else ids.index(payload["cursor"]) + 1
        page = matched[start : start + min(payload["limit"], self.page_size)]
        results = [
            {**entity, "metadata": [entry for entry in entity["metadata"] if keys is None or entry["key"] in keys]}
            for entity in page
        ]
        more = start + len(page) < len(matched)
        return {"results": results, "next_cursor": page[-1]["id"] if more else None, "total_count": len(matched)}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        method, path = request.method, request.url.path
        if (method, path) in self.refusals:
            return refusal(*self.refusals[method, path])
        assert (method, path) == ("POST", "/v1/entities/query")
        try:
            return httpx.Response(200, json=self.query(json.loads(request.content), self.readable(request)))
        except Forbidden as exc:
            return refusal(403, str(exc))
        except jwt.InvalidTokenError:
            return refusal(*REFUSED_TOKEN)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """The resends do not wait."""
    monkeypatch.setattr("data_api._http.backoff_delay", lambda attempt, factor: 0)
    monkeypatch.setattr(storage, "_RESEND_AFTER", (0, 0))


class _Transport(httpx.MockTransport):
    def __init__(self, fake) -> None:
        super().__init__(lambda request: fake.handle(request))
        self._fake = fake

    async def aclose(self) -> None:
        self._fake.clients_closed += 1


@pytest.fixture
def storage_api(monkeypatch) -> FakeStorageApi:
    fake = FakeStorageApi()
    monkeypatch.setattr(storage, "AsyncClient", functools.partial(httpx.AsyncClient, transport=_Transport(fake)))
    return fake


@pytest.fixture
def data_api(monkeypatch) -> FakeDataApi:
    from app import series
    from data_api import DataClient

    fake = FakeDataApi()
    monkeypatch.setattr(
        series,
        "DataClient",
        functools.partial(DataClient, transport=httpx.MockTransport(lambda request: fake.handle(request))),
    )
    return fake
