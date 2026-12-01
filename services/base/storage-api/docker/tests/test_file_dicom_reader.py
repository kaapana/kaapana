"""The file DICOM reader on a store that is no S3 store: an in-memory one that offers only the ranged files of its
folders. The reads through the routes, on an S3 store, are in ``test_dicom_endpoints.py`` and ``test_dicom_s3.py``."""

import json

import pytest
from app.services.backends.base import FileChanged, RangedFiles, StorageError
from app.services.file_dicom_reader import FileDicomReader
from requests_toolbelt.multipart.decoder import MultipartDecoder
from test_dicom_endpoints import _FILES, _PIXELS, _SOP, _instance

_FOLDER = "a folder"  # locators are the store's own: the reader only hands them back


class _File:
    def __init__(self, store: "_MemoryStore", name: str) -> None:
        self._store, self.name = store, name
        self.size, self._version = len(store.files[name]), store.versions.get(name, 0)

    def read(self, offset: int, length: int) -> bytes:
        if self._store.versions.get(self.name, 0) != self._version:
            raise FileChanged(self.name)
        return self._store.files[self.name][offset : offset + length]


class _MemoryStore(RangedFiles):
    """One folder ``_FOLDER`` of ``files`` by name; ``replace`` makes a new version of a file."""

    parallel_reads = 2

    def __init__(self, files: dict) -> None:
        self.files, self.versions = files, {}

    def folder_files(self, locator):
        return (_File(self, name) for name in list(self.files)) if locator == _FOLDER else None

    def folder_file(self, locator, name: str):
        return _File(self, name) if locator == _FOLDER and name in self.files else None

    def replace(self, name: str, data: bytes) -> None:
        self.files[name] = data
        self.versions[name] = self.versions.get(name, 0) + 1


def _reader(**files) -> FileDicomReader:
    return FileDicomReader(_MemoryStore(files))


def test_a_folder_holds_a_series_of_the_files_named_by_their_sop_instance_uid():
    reader = _reader(**{f"{_SOP}.dcm": _FILES[_SOP], "notes.txt": b"notes", "1.2.3.5.DCM": _FILES["1.2.3.5"]})

    assert [instance.sop_uid for instance in reader.series(_FOLDER)] == [_SOP]
    assert reader.series("no folder") is None
    assert reader.instance(_FOLDER, _SOP).sop_uid == _SOP
    with pytest.raises(StorageError) as missing:
        reader.instance(_FOLDER, "1.2.3.5")
    assert (missing.value.status_code, missing.value.detail) == (404, "No instance 1.2.3.5 in the series")
    assert _reader(**{"notes.txt": b"notes"}).instance(_FOLDER, _SOP) is None


def test_metadata_is_read_from_the_file():
    reader = _reader(**{f"{_SOP}.dcm": _FILES[_SOP]})

    [encoded] = reader.retrieve_instance_metadata(reader.instance(_FOLDER, _SOP))

    assert json.loads(encoded)["00080018"] == {"vr": "UI", "Value": [_SOP]}


def test_a_frame_is_retrieved_as_stored():
    reader = _reader(**{f"{_SOP}.dcm": _FILES[_SOP]})

    content_type, chunks = reader.retrieve_frames(reader.instance(_FOLDER, _SOP), [3], None)

    assert [part.content for part in MultipartDecoder(b"".join(chunks), content_type).parts] == [_PIXELS[32:]]


def test_an_instance_replaced_after_it_was_found_is_409_without_its_new_bytes():
    store = _MemoryStore({f"{_SOP}.dcm": _FILES[_SOP]})
    reader = FileDicomReader(store)
    instance = reader.instance(_FOLDER, _SOP)
    store.replace(f"{_SOP}.dcm", _instance(_SOP))

    with pytest.raises(StorageError) as changed:
        reader.retrieve_instance_metadata(instance)

    assert (changed.value.status_code, changed.value.detail) == (409, f"Instance {_SOP} changed while it was read")
