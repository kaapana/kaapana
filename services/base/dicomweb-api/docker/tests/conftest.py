"""data-api and storage-api are fakes behind the client the app shares; they read the rights in the caller's token,
which the app passes on unread."""

import copy
import json
import operator
import re
import sys
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from data_api import shared_http_client
from data_api_auth import Forbidden, Right, caller_from_claims, parse_project_header, resolve_scope

# Make `app` importable whatever directory pytest is invoked from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import storage  # noqa: E402
from app.config import get_settings  # noqa: E402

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


# As storage-api checks it.
_URL_PREFIX = re.compile(
    r"^(?=.{1,1024}$)(https?://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)"
    r"(:(6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[1-5]?[0-9]{1,4}))?)?"
    r"/((?!\.{1,2}/)[A-Za-z0-9._~-]+/)*$"
)
# The URLs storage-api writes, relative to the entity's DICOM root.
_WRITTEN = re.compile(
    r"instances/[0-9]+(\.[0-9]+)*"
    r"(/metadata|/frames/[1-9][0-9]*(,[1-9][0-9]*)*|/bulkdata/[0-9A-Fa-f]+(/[0-9A-Fa-f]+)*)?"
)


def _written(url) -> bool:
    return isinstance(url, str) and _WRITTEN.fullmatch(url) is not None


def _answered(datasets: list, prefix: str) -> list:
    """A copy of ``datasets`` as storage-api answers it: each BulkDataURI and RetrieveURL it writes put after
    ``prefix``, any other, as a PACS or a stored file holds them, without its value, as both store types drop them."""
    copied = json.loads(json.dumps(datasets))

    def put(items: list) -> None:
        for dataset in items:
            for tag, attribute in dataset.items():
                if "BulkDataURI" in attribute:
                    url = attribute.pop("BulkDataURI")
                    if _written(url):
                        attribute["BulkDataURI"] = prefix + url
                elif tag == "00081190" and "Value" in attribute:
                    kept = [prefix + url for url in attribute.pop("Value") if _written(url)]
                    if kept:
                        attribute["Value"] = kept
                elif attribute.get("vr") == "SQ":
                    put(attribute.get("Value", []))

    put(copied)
    return copied


class FakeStorageApi:
    """storage-api's DICOM reads of the series an entity holds: ``instances`` is its instance list unless
    ``series_instances`` holds one by entity id, ``headers`` the header of each instance by SOPInstanceUID, both with
    the URLs storage-api writes, relative to the entity's DICOM root, and any a PACS or a stored file holds, and a
    retrieve streams ``retrieved(path)``. ``refusal``, a status, a detail and optionally headers, answers every
    request instead."""

    def __init__(self) -> None:
        self.instances = [instance("1.2.3.1", 1), instance("1.2.3.2", 2)]
        self.series_instances: dict = {}
        self.headers = {uid: header(uid) for uid in ("1.2.3.1", "1.2.3.2")}
        self.refusal = None
        self.requests: list = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.refusal is not None:
            return refusal(*self.refusal)
        prefix = request.url.params.get("url_prefix")
        if prefix is not None and not _URL_PREFIX.fullmatch(prefix):
            return refusal(400, f"Invalid URL prefix {prefix!r}")
        prefix = prefix or ""
        path = re.sub(r"^/v1/entities/[^/]+/dicom/?", "", request.url.path)
        if path == "instances":
            instances = self.series_instances.get(request.url.path.split("/")[3], self.instances)
            if not instances:
                return refusal(404, f"No instances in series {SERIES}")
            return httpx.Response(200, json=_answered(instances, prefix))
        if path == "metadata":
            return httpx.Response(200, json=_answered(list(self.headers.values()), prefix))
        if path.endswith("/metadata"):
            return httpx.Response(200, json=_answered([self.headers[path.split("/")[1]]], prefix))
        return httpx.Response(200, headers={"Content-Type": MULTIPART, **UNTRUSTED}, content=retrieved(path))


def series_entity(entity_id: str = ENTITY, study: str = STUDY, series: str = SERIES, record: bool = True) -> dict:
    """A series entity as data-api answers it, with a search record unless not ``record``."""
    metadata = [{"key": "permissions", "data": {"project": PROJECT, "owner": None}, "artifacts": []}]
    if record:
        data = {"StudyInstanceUID": study, "SeriesInstanceUID": series, "Modality": "CT"}
        metadata.append({"key": "dicomweb", "data": data, "artifacts": []})
    return {"id": entity_id, "alternative_identifiers": [f"dicom-series:{series}"], "metadata": metadata}


_STRING, _INTEGER = {"type": "string"}, {"type": "integer"}
# The record's schema as ingest registers it for its default attributes; the operator's tests hold the same one.
_DICOMWEB_SCHEMA = {
    "type": "object",
    "properties": {
        "StudyInstanceUID": {**_STRING, "x-level": "study"},
        "StudyDate": {**_STRING, "x-level": "study"},
        "StudyTime": {**_STRING, "x-level": "study"},
        "AccessionNumber": {**_STRING, "x-level": "study"},
        "StudyDescription": {**_STRING, "x-level": "study"},
        "StudyID": {**_STRING, "x-level": "study"},
        "ReferringPhysicianName": {**_STRING, "x-level": "study"},
        "PatientName": {**_STRING, "x-level": "study"},
        "PatientID": {**_STRING, "x-level": "study"},
        "PatientBirthDate": {**_STRING, "x-level": "study"},
        "PatientSex": {**_STRING, "x-level": "study"},
        "SeriesInstanceUID": {**_STRING, "x-level": "series"},
        "Modality": {**_STRING, "x-level": "series"},
        "SeriesNumber": {**_INTEGER, "x-level": "series"},
        "SeriesDescription": {**_STRING, "x-level": "series"},
        "SeriesDate": {**_STRING, "x-level": "series"},
        "SeriesTime": {**_STRING, "x-level": "series"},
        "NumberOfSeriesRelatedInstances": {**_INTEGER, "x-level": "series"},
    },
    "required": ["StudyInstanceUID", "SeriesInstanceUID", "Modality", "NumberOfSeriesRelatedInstances"],
    "additionalProperties": False,
}


def dicomweb_schema() -> dict:
    """A copy of the record's schema of the default attributes."""
    return copy.deepcopy(_DICOMWEB_SCHEMA)


def search_record(study: str, series: str, modality: str = "CT", instances: int = 1, **values) -> dict:
    return {
        "StudyInstanceUID": study,
        "SeriesInstanceUID": series,
        "Modality": modality,
        "NumberOfSeriesRelatedInstances": instances,
        **values,
    }


def search_entity(record: dict, project: str = PROJECT) -> dict:
    """A series entity with a fresh id holding a copy of the search ``record`` in ``project``."""
    return {
        "id": str(uuid4()),
        "alternative_identifiers": [f"dicom-series:{record['SeriesInstanceUID']}"],
        "metadata": [
            {"key": "permissions", "data": {"project": project, "owner": None}, "artifacts": []},
            {"key": "dicomweb", "data": dict(record), "artifacts": []},
        ],
    }


_ABSENT = object()
_AGGREGATE_OPS = ("count", "count_distinct", "sum", "min", "max", "distinct")


def _at(entity: dict, field: str):
    """The value at the ``metadata.<key>.<path>`` field of ``entity``, ``_ABSENT`` if there is none."""
    _, key, *path = field.split(".")
    for entry in entity["metadata"]:
        if entry["key"] == key:
            value = entry["data"]
            for segment in path:
                if not isinstance(value, dict) or segment not in value:
                    return _ABSENT
                value = value[segment]
            return value
    return _ABSENT


def _scalar(value) -> bool:
    return isinstance(value, (str, int, float))


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _order(value) -> tuple:
    """Orders JSON scalars as data-api does: strings, then numbers, then booleans."""
    return 2 if isinstance(value, bool) else 1 if _number(value) else 0, value


def _equal(value, other) -> bool:
    return isinstance(value, bool) == isinstance(other, bool) and _scalar(value) and value == other


def _lower(value):
    """``value`` with every string in it lower-cased, as a filter with ``ignore_case`` compares strings."""
    if isinstance(value, list):
        return [_lower(item) for item in value]
    return value.lower() if isinstance(value, str) else value


def _matches(entity: dict, node) -> bool:
    """Whether ``entity`` matches the query ``node`` as data-api matches it."""
    if node is None:
        return True
    if node["type"] == "group":
        found = [_matches(entity, child) for child in node["children"]]
        return all(found) if node.get("op", "and") == "and" else any(found)
    op, value = node["op"], node.get("value")
    if node.get("ignore_case"):
        value = _lower(value)
    if node["field"] == "alternative_identifiers":
        assert op == "contains"
        return any(
            token in entity["alternative_identifiers"] for token in ([value] if isinstance(value, str) else value)
        )
    actual = _at(entity, node["field"])
    if node.get("ignore_case"):
        actual = _lower(actual)
    if op == "eq":
        return _equal(actual, value)
    if op == "in":
        return any(_equal(actual, item) for item in value)
    if op == "contains":
        tokens = value if isinstance(value, list) else [value]
        if isinstance(actual, list):
            return any(_equal(element, token) for element in actual for token in tokens)
        return isinstance(actual, str) and any(str(token) in actual for token in tokens)
    if op == "starts_with":
        return isinstance(actual, str) and actual.startswith(value)
    if op == "matches":
        parts = re.findall(r"\\[*\\]|\*|.", value, re.S)
        pattern = "".join(".*" if part == "*" else re.escape(part[-1]) for part in parts)
        return isinstance(actual, str) and re.fullmatch(pattern, actual, re.S) is not None
    compare = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}[op]
    alike = isinstance(actual, str) and isinstance(value, str) or _number(actual) and _number(value)
    return alike and compare(actual, value)


def _project_of(entity: dict):
    entry = next((entry for entry in entity["metadata"] if entry["key"] == "permissions"), None)
    return None if entry is None else UUID(entry["data"]["project"])


def _scope(request: httpx.Request, right: Right):
    """The projects ``right`` reaches for the caller, None for all, as data-api resolves them: none without the
    right's claim. Forbidden for a Project header outside them."""
    claims = jwt.decode(request.headers["authorization"].removeprefix("Bearer "), options={"verify_signature": False})
    return resolve_scope(caller_from_claims(claims), right, parse_project_header(request.headers.get("project")))


class FakeDataApi:
    """data-api's entities and metadata schemas: ``entities``, in creation order, answer a query, ``page_size`` at
    most per page, and the aggregate query, both within the projects data-api would let the caller read; a token it
    cannot read is refused. ``schemas`` holds the registered schemas by key. ``refusals`` maps a method and path to
    the status and detail that answer it instead. ``requests`` records the queries, ``schema_reads`` the schema
    reads."""

    def __init__(self) -> None:
        self.schemas: dict = {}
        self.entities: list = []
        self.page_size = 100
        self.refusals: dict = {}
        self.requests: list = []
        self.schema_reads: list = []

    def readable(self, request: httpx.Request) -> list:
        """The entities the caller may read metadata of; Forbidden for a Project header outside the caller's rights."""
        scope = _scope(request, Right.METADATA_READ)
        return [entity for entity in self.entities if scope is None or _project_of(entity) in scope]

    def query(self, payload: dict, readable: list) -> dict:
        where, keys = payload["where"], payload.get("metadata_keys")
        matched = [entity for entity in readable if _matches(entity, where)]
        ids = [entity["id"] for entity in matched]
        start = 0 if payload.get("cursor") is None else ids.index(payload["cursor"]) + 1
        page = matched[start : start + min(payload["limit"], self.page_size)]
        results = [
            {**entity, "metadata": [entry for entry in entity["metadata"] if keys is None or entry["key"] in keys]}
            for entity in page
        ]
        more = start + len(page) < len(matched)
        return {"results": results, "next_cursor": page[-1]["id"] if more else None, "total_count": len(matched)}

    def _numeric(self, field: str) -> bool:
        """Whether the registered schema declares ``field`` a number, so that min and max compare numbers."""
        _, key, *path = field.split(".")
        node = self.schemas.get(key)
        for segment in path:
            node = (node or {}).get("properties", {}).get(segment)
        return (node or {}).get("type") in ("number", "integer")

    def _compute(self, spec: dict, members: list):
        if spec["op"] == "count":
            return len(members)
        values = [value for value in (_at(member, spec["field"]) for member in members) if _scalar(value)]
        if spec["op"] == "count_distinct":
            return len({_order(value) for value in values})
        if spec["op"] == "distinct":
            return [value for _, value in sorted({_order(value) for value in values})]
        # Text-mode min and max consider strings only.
        kept = [
            value
            for value in values
            if (_number(value) if spec["op"] == "sum" or self._numeric(spec["field"]) else isinstance(value, str))
        ]
        if not kept:
            return None
        return {"sum": sum, "min": min, "max": max}[spec["op"]](kept)

    def aggregate(self, payload: dict, readable: list) -> httpx.Response:
        """Groups, ops, sort with null values last and ties by ascending key, offset and limit as data-api has them,
        and its 422s: with a list detail for a request out of bounds, with a text for one whose distinct values could
        exceed the response budget and for a returned group with more than 1000 distinct values."""
        aggregates = payload["aggregates"]
        bounds = {
            "aggregates": len(aggregates) <= 32,
            "offset": 0 <= payload["offset"] <= 2**31 - 1,
            "limit": 1 <= payload["limit"] <= 1000,
        }
        if not all(bounds.values()):
            return refusal(
                422, [{"loc": ["body", name], "msg": "out of bounds"} for name, ok in bounds.items() if not ok]
            )
        sort = payload.get("sort") or {"by": "key", "direction": "asc"}
        if sort["by"] not in ("key", *aggregates) or any(
            spec["op"] not in _AGGREGATE_OPS for spec in aggregates.values()
        ):
            return refusal(400, "Invalid aggregate request")
        distincts = sum(spec["op"] == "distinct" for spec in aggregates.values())
        if (values := payload["limit"] * distincts * 1000) > 1_000_000:
            return refusal(
                422,
                f"limit {payload['limit']} × {distincts} distinct aggregates × 1000 values each could answer {values} "
                "values, more than 1000000; lower the limit or the number of distinct aggregates",
            )
        groups: dict = {}
        for entity in readable:
            key = _at(entity, payload["group_by"])
            if _scalar(key) and _matches(entity, payload["where"]):
                groups.setdefault(_order(key), []).append(entity)
        rows = [
            {"key": key, "aggregates": {name: self._compute(spec, members) for name, spec in aggregates.items()}}
            for (_, key), members in sorted(groups.items())
        ]

        def by(row: dict):
            return row["key"] if sort["by"] == "key" else row["aggregates"][sort["by"]]

        valued = sorted(
            (row for row in rows if by(row) is not None),
            key=lambda row: _order(by(row)),
            reverse=sort["direction"] == "desc",
        )
        ordered = [*valued, *(row for row in rows if by(row) is None)]
        page = ordered[payload["offset"] :][: payload["limit"]]
        for row in page:
            for name, spec in aggregates.items():
                if spec["op"] == "distinct" and len(row["aggregates"][name]) > 1000:
                    return refusal(
                        422,
                        f"Aggregate '{name}' has more than 1000 distinct values in a group; "
                        "narrow the query or use count_distinct",
                    )
        return httpx.Response(200, json={"groups": page})

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        (self.schema_reads if method == "GET" else self.requests).append(request)
        if (method, path) in self.refusals:
            return refusal(*self.refusals[method, path])
        try:
            return self._answer(request, method, path)
        except Forbidden as exc:
            return refusal(403, str(exc))
        except jwt.InvalidTokenError:
            return refusal(*REFUSED_TOKEN)

    def _answer(self, request: httpx.Request, method: str, path: str) -> httpx.Response:
        if method == "POST" and path in ("/v1/entities/query", "/v1/entities/query/aggregate"):
            readable = self.readable(request)
            if path.endswith("/aggregate"):
                return self.aggregate(json.loads(request.content), readable)
            return httpx.Response(200, json=self.query(json.loads(request.content), readable))
        assert method == "GET" and path.startswith("/v1/metadata/keys/")
        key = path.removeprefix("/v1/metadata/keys/")
        if key not in self.schemas:
            return httpx.Response(404, json={"detail": "Metadata schema not found"})
        return httpx.Response(200, json={"key": key, "schema": self.schemas[key]})


@pytest.fixture(autouse=True)
def new_process(monkeypatch):
    """Each test starts as a new process would, without the record's schema read. The resends do not wait."""
    from app import record

    monkeypatch.setattr(record, "_read", None)
    monkeypatch.setattr("data_api._http.backoff_delay", lambda attempt, factor: 0)
    monkeypatch.setattr(storage, "_RESEND_AFTER", (0, 0))


@pytest.fixture
def services(monkeypatch) -> dict:
    """The fakes behind the client the app shares, by host, as ``storage_api`` and ``data_api`` add them."""
    from app import upstream

    fakes: dict = {}
    shared = shared_http_client(httpx.MockTransport(lambda request: fakes[request.url.host].handle(request)))
    monkeypatch.setattr(upstream, "_http", shared)
    return fakes


@pytest.fixture
def storage_api(services) -> FakeStorageApi:
    fake = FakeStorageApi()
    services[httpx.URL(get_settings().storage_api_url).host] = fake
    return fake


@pytest.fixture
def data_api(services) -> FakeDataApi:
    fake = FakeDataApi()
    services[httpx.URL(get_settings().data_api_url).host] = fake
    return fake
