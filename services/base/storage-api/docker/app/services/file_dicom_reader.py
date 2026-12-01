"""The DICOM reads of a series stored as Part-10 files, on any store whose folders offer their files for ranged reads
(``RangedFiles``): a folder holds a series when files directly in it are named ``<SOPInstanceUID>.dcm``, one per
instance, which ``dicom_file`` reads in place. Files named otherwise are no part of the series."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Callable, Iterable, Iterator, List, Optional, Tuple

from app.models import SOP_UID_PATTERN
from app.services.backends.base import DicomReader, FileChanged, RangedFile, RangedFiles, StorageError, dicom_json

_SOP_UID = re.compile(SOP_UID_PATTERN)


def _instance_uid(name: str) -> Optional[str]:
    """The SOPInstanceUID of the file ``name`` of a series folder, None unless it is named ``<SOPInstanceUID>.dcm``."""
    sop_uid = name.removesuffix(".dcm")
    return sop_uid if sop_uid != name and _SOP_UID.fullmatch(sop_uid) else None


class _Instance:
    """An instance file as ``dicom_file`` reads it; a change of the file since it was found is a 409 for the
    instance, so that no answer mixes bytes of two versions."""

    def __init__(self, file: RangedFile, sop_uid: str) -> None:
        self._file, self.size, self.sop_uid = file, file.size, sop_uid

    def read(self, offset: int, length: int) -> bytes:
        try:
            return self._file.read(offset, length)
        except FileChanged as exc:
            raise StorageError(409, f"Instance {self.sop_uid} changed while it was read") from exc


def _instances(files: Iterable[RangedFile]) -> Iterator[_Instance]:
    """The instance files among ``files``, in their order."""
    for file in files:
        sop_uid = _instance_uid(file.name)
        if sop_uid is not None:
            yield _Instance(file, sop_uid)


@contextmanager
def _served(sop_uid: str) -> Iterator[None]:
    """A 404 for what the instance does not have; a 422 for a file ``dicom_file`` cannot serve (no DICOM, malformed,
    or beyond the reader's bounds), not a 5xx a client would repeat; a 503 while another large header is read."""
    from app.services import dicom_file

    try:
        yield
    except dicom_file.NotFoundError as exc:
        raise StorageError(404, f"Instance {sop_uid}: {exc}") from exc
    except dicom_file.DicomFileError as exc:
        raise StorageError(422, f"Instance {sop_uid}: {exc}") from exc
    except dicom_file.ReaderBusy as exc:
        raise StorageError(503, str(exc), {"Retry-After": str(dicom_file.LARGE_WAIT_SECONDS)}) from exc


def _negotiate(accept: Optional[str], media_type: str, transfer_syntax: Optional[str]) -> None:
    from app.services import dicom_file

    try:
        dicom_file.negotiate(accept, media_type, transfer_syntax)
    except dicom_file.NotAcceptableError as exc:
        raise StorageError(406, str(exc)) from exc


def _header(source: _Instance, sequences: bool = True):
    """The header of the instance, refused if the file holds another instance than its name says: the URLs of the
    answers name instances by the SOPInstanceUID in the file. Frames need no ``sequences``."""
    from app.services import dicom_file

    header = dicom_file.read_header(source, sequences)
    if dicom_file.search_entry(header)["00081190"]["Value"] != [f"instances/{source.sop_uid}"]:
        raise dicom_file.MalformedDicomError("The file holds an instance of another SOPInstanceUID")
    return header


class FileDicomReader(DicomReader):
    """The DICOM reads of the folders of ``store``, each file read as it was first listed or found."""

    def __init__(self, store: RangedFiles) -> None:
        self._store = store

    def series(self, locator) -> Optional[List[_Instance]]:
        """The instance files of the folder; a location that is no folder holds no series."""
        files = self._store.folder_files(locator)
        return None if files is None else (list(_instances(files)) or None)

    def instance(self, locator, sop_uid: str) -> Optional[_Instance]:
        """The file ``<sop_uid>.dcm`` of the folder; on a miss the folder's files are listed as far as its first
        instance file, to tell a series without that instance from no series."""
        file = self._store.folder_file(locator, f"{sop_uid}.dcm")
        if file is not None:
            return _Instance(file, sop_uid)
        files = self._store.folder_files(locator)
        if files is None or next(_instances(files), None) is None:
            return None
        raise StorageError(404, f"No instance {sop_uid} in the series")

    def _each_header(self, series: List[_Instance], answer: Callable) -> List[bytes]:
        """``answer(header)`` of each instance in listing order, encoded as soon as it is made, so that no more
        datasets are held than headers are read at a time: the store's ``parallel_reads``."""

        def read(source: _Instance) -> bytes:
            with _served(source.sop_uid):
                return dicom_json(answer(_header(source)))

        pool = ThreadPoolExecutor(self._store.parallel_reads)
        try:
            return list(pool.map(read, series))
        finally:
            pool.shutdown(cancel_futures=True)  # once one has failed, the headers not read yet stay unread

    def search_instances(self, series: List[_Instance], prefix: str = "") -> List[bytes]:
        from app.services import dicom_file

        return self._each_header(series, lambda header: dicom_file.search_entry(header, prefix))

    def retrieve_metadata(self, series: List[_Instance], prefix: str = "") -> List[bytes]:
        from app.services import dicom_file

        return self._each_header(series, lambda header: dicom_file.metadata(header, prefix))

    def retrieve_instance_metadata(self, instance: _Instance, prefix: str = "") -> List[bytes]:
        from app.services import dicom_file

        with _served(instance.sop_uid):
            return [dicom_json(dicom_file.metadata(_header(instance), prefix))]

    def retrieve_series(self, series: List[_Instance], accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        """Every instance file as stored, read as it is sent. The files are sent unvalidated: their headers are not
        read, so a file the other reads refuse goes out as a part, and the parts name no transfer syntax."""
        from app.services import dicom_file

        _negotiate(accept, "application/dicom", None)
        parts = [dicom_file.instance_part(source) for source in series]
        return dicom_file.multipart(dicom_file.Answer("application/dicom", None, parts))

    def retrieve_instance(self, instance: _Instance, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        from app.services import dicom_file

        with _served(instance.sop_uid):
            media_type, syntax = dicom_file.stored_media_type(_header(instance, sequences=False), instance=True)
        _negotiate(accept, media_type, syntax)
        part = dicom_file.instance_part(instance, syntax)
        return dicom_file.multipart(dicom_file.Answer(media_type, syntax, [part]))

    def retrieve_frames(
        self, instance: _Instance, frames: List[int], accept: Optional[str]
    ) -> Tuple[str, Iterator[bytes]]:
        from app.services import dicom_file

        with _served(instance.sop_uid):
            header = _header(instance, sequences=False)
            _negotiate(accept, *dicom_file.stored_media_type(header))
            return dicom_file.multipart(dicom_file.frames(header, frames))

    def retrieve_bulkdata(self, instance: _Instance, path: str, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        from app.services import dicom_file

        with _served(instance.sop_uid):
            answer = dicom_file.bulkdata(_header(instance), path)
        _negotiate(accept, answer.media_type, answer.transfer_syntax)
        return dicom_file.multipart(answer)

    def retrieve_rendered(self, instance: _Instance, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        """Refused without a store call: the files are served as stored, nothing here decodes pixels."""
        raise StorageError(501, "Rendering is not available for a series stored as files")
