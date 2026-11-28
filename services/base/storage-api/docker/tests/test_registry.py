import asyncio

import pytest
from app.models import PacsLocator, S3Locator
from app.registry import StoreRegistry, check_folder_name, load_registry, render_prefix
from app.services import entities
from conftest import DCM4CHEE, MINIO, PROJECT, REGISTRY
from pydantic import ValidationError


def _registry(default="minio", **minio) -> dict:
    return {"default_upload_store": default, "stores": [{**MINIO, **minio}, DCM4CHEE]}


@pytest.mark.parametrize(
    "registry, error",
    [
        ({**REGISTRY, "stores": [MINIO, MINIO]}, "duplicate store ids ['minio']"),
        (_registry(default="nowhere"), "default_upload_store 'nowhere' is not a store that accepts uploads"),
        (_registry(default="dcm4chee"), "default_upload_store 'dcm4chee' is not a store that accepts uploads"),
        (_registry(layout=None), "default_upload_store 'minio' is not a store that accepts uploads"),
        (_registry(layout="{entity_id}/{owner}/{path}"), "layout variable {owner} is not one of"),
        (_registry(layout="{entity_id}/{metadata.a}/{path}"), "layout variable {metadata.a} is not one of"),
        (_registry(layout="{entity_id}/{metadata.a.b.c}/{path}"), "layout variable {metadata.a.b.c} is not one of"),
        (_registry(layout="{entity_id}/{metadata..b}/{path}"), "layout variable {metadata..b} is not one of"),
        (_registry(layout="{entity_id}/{path!r}"), "layout must end in a component '/{path}'"),
        (_registry(layout="{entity_id}/{path}/x"), "layout must end in a component '/{path}'"),
        (_registry(layout="{entity_id}/x{path}"), "layout must end in a component '/{path}'"),
        (_registry(layout="{path}"), "layout must end in a component '/{path}'"),
        (_registry(layout="{path}/{entity_id}/{path}"), "use {path} nowhere else"),
        (_registry(layout="{entity_id}/{{x}}/{path}"), "unmatched brace"),
        (_registry(layout="{entity_id}/a}/{path}"), "unmatched brace"),
        (_registry(layout="{entity_id}//{path}"), "empty, '.' or '..' component"),
        (_registry(layout="/{entity_id}/{path}"), "empty, '.' or '..' component"),
        (_registry(layout="{entity_id}/../{path}"), "empty, '.' or '..' component"),
        (_registry(layout="{project_id}/{path}"), "must contain {entity_id}"),
        (_registry(layout="{project_id}/{path}", immutability="never"), "must contain {entity_id}"),
        (_registry(layout="{project_id}/{path}", immutability="always"), "must contain {entity_id}"),
        (_registry(immutability="sometimes"), "immutability"),
        (_registry(projects=["not-a-uuid"]), "projects"),
        (_registry(bucket="arn:aws:s3:us-east-1:123456789012:accesspoint/myap"), "bucket"),
        (_registry(bucket="a/b"), "bucket"),
        (_registry(bucket=""), "bucket"),
        (_registry(endpoint_url="not-a-url"), "endpoint_url"),
        (_registry(layot="{entity_id}/{path}"), "layot"),
        ({**REGISTRY, "stores": [MINIO, {**DCM4CHEE, "layout": "{entity_id}/{path}"}]}, "layout"),
        ({**REGISTRY, "stores": [MINIO, {**DCM4CHEE, "dicomweb_url": "http://"}]}, "dicomweb_url"),
        ({**REGISTRY, "stores": [MINIO, {"id": "x", "type": "floppy"}]}, "type"),
        ({**REGISTRY, "stores": [MINIO, {**DCM4CHEE, "uploads": "maybe"}]}, "uploads"),
        ({**REGISTRY, "stores": [MINIO, {**DCM4CHEE, "projects": ["not-a-uuid"]}]}, "projects"),
        ({**REGISTRY, "stores": [MINIO, {**DCM4CHEE, "immutability": "always"}]}, "immutability"),
        (_registry(connect_timeout=0), "connect_timeout"),
        (_registry(read_timeout=-1), "read_timeout"),
        (_registry(max_attempts=0), "max_attempts"),
    ],
)
def test_registry_refuses(registry, error) -> None:
    with pytest.raises(ValidationError) as excinfo:
        StoreRegistry.model_validate(registry)

    assert error in str(excinfo.value)


@pytest.mark.parametrize(
    "minio",
    [
        {},
        {"layout": "{project_short_id}/{entity_id}/{metadata.dicom-series.modality}/{path}"},
        {"layout": "data-{project_id}/{entity_id}/{path}"},
        {"layout": "{entity_id}/{path}", "immutability": "never", "projects": [PROJECT]},
        {"bucket": "a.b-c_D", "region": "eu-central-1"},
    ],
)
def test_registry_accepts(minio) -> None:
    StoreRegistry.model_validate(_registry(**minio))


_CREDENTIALS = {"access_key": "access-key-7f3a", "secret_key": "secret-key-7f3a"}


@pytest.mark.parametrize(
    "default, minio, credentials",
    [
        ("minio", {"layout": "{project_id}/{path}"}, _CREDENTIALS),  # refused by the store's validator
        ("minio", {}, {key: [value] for key, value in _CREDENTIALS.items()}),
        ("nowhere", {}, _CREDENTIALS),  # refused by the registry's validator
    ],
    ids=["store-validator", "credential-type", "registry-validator"],
)
def test_registry_error_does_not_quote_the_credentials(default, minio, credentials) -> None:
    # The credentials last: an error quotes the start and the end of a long input.
    store = {key: value for key, value in MINIO.items() if key not in _CREDENTIALS} | minio | credentials
    with pytest.raises(ValidationError) as excinfo:
        StoreRegistry.model_validate({"default_upload_store": default, "stores": [DCM4CHEE, store]})

    assert "7f3a" not in str(excinfo.value)


def test_store_without_layout_is_read_only() -> None:
    registry = StoreRegistry.model_validate({**REGISTRY, "stores": [MINIO, {**MINIO, "id": "archive", "layout": None}]})

    assert [store.accepts_uploads for store in registry.stores] == [True, False]


def test_registry_is_read_from_yaml(tmp_path) -> None:
    path = tmp_path / "stores.yaml"
    path.write_text(
        "default_upload_store: minio\n"
        "stores:\n"
        "  - id: minio\n"
        "    type: s3\n"
        "    endpoint_url: http://minio:9000\n"
        "    bucket: kaapana-data\n"
        "    access_key: access-key-7f3a\n"
        '    secret_key: "secret: #key\' 7f3a"\n'
        '    layout: "{project_id}/{entity_id}/{path}"\n'
        "  - id: dcm4chee\n"
        "    type: pacs\n"
        "    dicomweb_url: http://pacs/rs\n"
    )

    registry = load_registry(str(path))

    assert [store.id for store in registry.stores] == ["minio", "dcm4chee"]
    minio = registry.stores[0]
    assert (minio.immutability, minio.projects) == ("optional", "*")
    assert (minio.connect_timeout, minio.read_timeout, minio.max_attempts) == (10, 60, 4)
    assert minio.secret_key.get_secret_value() == "secret: #key' 7f3a"
    assert "7f3a" not in repr(registry)


@pytest.mark.parametrize("entry, accepts", [({}, False), ({"uploads": False}, False), ({"uploads": True}, True)])
def test_pacs_store_takes_uploads_only_when_its_entry_says_so(entry, accepts) -> None:
    registry = StoreRegistry.model_validate({**REGISTRY, "stores": [MINIO, {**DCM4CHEE, **entry}]})

    assert registry.stores[1].accepts_uploads is accepts


@pytest.mark.parametrize("entry, precedence", [({}, 0), ({"download_precedence": 10}, 10)])
@pytest.mark.parametrize("index", [0, 1], ids=["s3", "pacs"])
def test_store_download_precedence_is_0_unless_its_entry_gives_one(entry, precedence, index) -> None:
    stores = [{**MINIO, **entry}, {**DCM4CHEE, **entry}]
    store = StoreRegistry.model_validate({**REGISTRY, "stores": stores}).stores[index]

    assert store.download_precedence == precedence


@pytest.mark.parametrize(
    "projects, project, served",
    [
        ("*", None, True),
        ("*", "x", True),
        ([PROJECT], PROJECT, True),
        ([PROJECT], PROJECT.upper(), True),
        ([PROJECT], "6c1b0f4e-0000-4f3e-9b5a-1c2d3e4f5a6b", False),
        ([PROJECT], None, False),
        ([PROJECT], "x", False),
        ([], PROJECT, False),
    ],
)
@pytest.mark.parametrize("index", [0, 1], ids=["s3", "pacs"])
def test_store_serves_the_projects_it_lists(projects, project, served, index) -> None:
    stores = [{**MINIO, "projects": projects}, {**DCM4CHEE, "uploads": True, "projects": projects}]
    store = StoreRegistry.model_validate({**REGISTRY, "stores": stores}).stores[index]

    assert store.serves(project) is served


@pytest.mark.parametrize(
    "layout, values, prefix",
    [
        ("{project_id}/{entity_id}/{path}", {"project_id": "p", "entity_id": "e"}, "p/e/"),
        ("data-{project_short_id}/{entity_id}/{path}", {"project_short_id": "1a2b", "entity_id": "e"}, "data-1a2b/e/"),
        (
            "{entity_id}/{metadata.dicom-series.modality}/{path}",
            {"entity_id": "e", "metadata.dicom-series.modality": "CT"},
            "e/CT/",
        ),
    ],
)
def test_layout_renders_the_prefix_before_path(layout, values, prefix) -> None:
    assert render_prefix(layout, values) == prefix


@pytest.mark.parametrize("value", ["", ".", "..", "a/b", "a\\b", "a\x00b", "/", None, 7, ["a"]])
def test_variable_value_must_be_a_single_folder_name(value) -> None:
    with pytest.raises(ValueError, match="is not a single folder name"):
        check_folder_name("project_id", value)


@pytest.mark.parametrize("value", ["CT", "a..b", ".hidden", "with space", "1.2.840.10008"])
def test_variable_value_that_is_a_folder_name_passes(value) -> None:
    assert check_folder_name("project_id", value) == value


def _store(layout: str):
    return StoreRegistry.model_validate(_registry(layout=layout)).stores[0]


def _entity(project=PROJECT, **metadata) -> dict:
    entries = [] if project is None else [{"key": "permissions", "data": {"project": project}}]
    return {"id": "e-1", "metadata": entries + [{"key": key, "data": data} for key, data in metadata.items()]}


@pytest.mark.parametrize(
    "layout, entity, values",
    [
        ("{project_id}/{entity_id}/{path}", _entity(), {"project_id": PROJECT, "entity_id": "e-1"}),
        ("{project_short_id}/{entity_id}/{path}", _entity(), {"project_short_id": PROJECT[:8], "entity_id": "e-1"}),
        (
            "{entity_id}/{metadata.series.modality}/{path}",
            _entity(series={"modality": "CT"}),
            {"entity_id": "e-1", "metadata.series.modality": "CT"},
        ),
    ],
)
def test_layout_values_come_from_the_entity(monkeypatch, layout, entity, values) -> None:
    lookups: list = []

    async def short_id(project_id):
        lookups.append(project_id)
        return project_id[:8]

    monkeypatch.setattr(entities, "project_short_id", short_id)

    assert asyncio.run(entities.layout_values(_store(layout), entity)) == values
    assert lookups == ([PROJECT] if "project_short_id" in layout else [])  # AII only when the layout needs it


@pytest.mark.parametrize(
    "layout, entity, error",
    [
        ("{project_id}/{entity_id}/{path}", _entity(project=None), "has no value for layout variable {project_id}"),
        (
            "{project_short_id}/{entity_id}/{path}",
            _entity(project=None),
            "has no value for layout variable {project_short_id}",
        ),
        (
            "{entity_id}/{metadata.series.modality}/{path}",
            _entity(),
            "has no value for layout variable {metadata.series.modality}",
        ),
        ("{entity_id}/{metadata.series.modality}/{path}", _entity(series={}), "has no value for layout variable"),
        (
            "{entity_id}/{metadata.series.modality}/{path}",
            _entity(series={"modality": "../x"}),
            "is not a single folder name",
        ),
        (
            "{entity_id}/{metadata.series.modality}/{path}",
            _entity(series={"modality": 3}),
            "is not a single folder name",
        ),
        ("{project_id}/{entity_id}/{path}", _entity(project="a/b"), "is not a single folder name"),
    ],
)
def test_layout_value_missing_or_not_a_folder_name_is_refused(layout, entity, error) -> None:
    with pytest.raises(ValueError, match=error.replace("{", r"\{").replace("}", r"\}")):
        asyncio.run(entities.layout_values(_store(layout), entity))


@pytest.mark.parametrize(
    "answer, outcome",
    [((200, {"short_id": "1a2b3c4d"}), "1a2b3c4d"), ((404, {}), ValueError), ((503, {}), 502)],
)
def test_project_short_id_comes_from_aii(monkeypatch, answer, outcome) -> None:
    import httpx
    from app.services.backends.base import StorageError

    seen: list = []

    def handle(request):
        seen.append(str(request.url))
        return httpx.Response(answer[0], json=answer[1])

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    lookup = entities.project_short_id("a/../b")

    if isinstance(outcome, str):
        assert asyncio.run(lookup) == outcome
    elif outcome is ValueError:
        with pytest.raises(ValueError, match="is not known to AII"):
            asyncio.run(lookup)
    else:
        with pytest.raises(StorageError) as excinfo:
            asyncio.run(lookup)
        assert excinfo.value.status_code == outcome
    assert seen == ["http://aii-service.services.svc:8080/projects/a%2F..%2Fb"]


@pytest.mark.parametrize(
    "locator, stored",
    [
        ({"key": "p/e/f.bin"}, {"key": "p/e/f.bin", "is_prefix": False}),
        ({"key": "p/e", "is_prefix": True}, {"key": "p/e/", "is_prefix": True}),
        ({"key": "p/e/", "is_prefix": True}, {"key": "p/e/", "is_prefix": True}),
    ],
)
def test_s3_locator_has_one_spelling(locator, stored) -> None:
    assert S3Locator.model_validate(locator).model_dump() == stored


@pytest.mark.parametrize(
    "locator", [{}, {"key": ""}, {"key": "a\x00b"}, {"key": "k", "bucket": "b"}, {"study_uid": "1", "series_uid": "2"}]
)
def test_s3_locator_refuses(locator) -> None:
    with pytest.raises(ValidationError):
        S3Locator.model_validate(locator)


@pytest.mark.parametrize("uid", ["1.2.3", "1", "1.2.840.113619.2.55.3.604688119"])
def test_pacs_locator_takes_dicom_uids(uid) -> None:
    assert PacsLocator(study_uid=uid, series_uid=uid).series_uid == uid


@pytest.mark.parametrize("uid", ["", "1..2", ".1", "1.", "1.2a", "../x", "1/2", "1.2?x=1", " 1.2", "1.2\n"])
def test_pacs_locator_refuses_what_is_no_dicom_uid(uid) -> None:
    with pytest.raises(ValidationError):
        PacsLocator(study_uid="1.2", series_uid=uid)
    with pytest.raises(ValidationError):
        PacsLocator(study_uid=uid, series_uid="1.2")
