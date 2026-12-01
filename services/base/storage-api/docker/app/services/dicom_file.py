"""DICOM Part-10 files read in place, through ranged reads, and answered as DICOMweb (PS3.18) answers them.

A file is reached only through a ``Source``: its size and ``read(offset, length)``, the two primitives of an object
store. Each answer reads what it needs and no more: the header up to the pixel data value, offset table entries and
fragment item headers, and the bytes it sends. Nothing is decoded or transcoded. Reads, bytes read and memory are
bounded by the constants below plus the size of the answer, whatever the file holds.

A bulk data path is ``<tag>(/<item>/<tag>)*``, eight upper-case hex digits per tag and a decimal item index from 0 per
sequence level, so ``00880200/0/7FE00010`` is the pixel data of the first Icon Image Sequence item. URLs are relative
to the entity's DICOM root: ``instances/<SOPInstanceUID>/bulkdata/<path>``.
"""

from __future__ import annotations

import math
import re
import struct
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Protocol, Tuple, Union
from urllib.request import parse_http_list

from pydicom.charset import convert_encodings, default_encoding
from pydicom.datadict import dictionary_VR
from pydicom.dataelem import DataElement, RawDataElement
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.tag import BaseTag
from pydicom.valuerep import VR

from app.models import SOP_UID_PATTERN

_BULK_THRESHOLD = 1024  # binary values longer than this many bytes are given by BulkDataURI
_FIRST_READ = 64 << 10  # the first read of a header; each read that continues it reads twice as much
_MAX_HEADER = 32 << 20  # bytes read for one header at most; per-frame functional groups can take several MiB
# Elements and items of one header, enough for per-frame functional groups of 10,000 frames at 50 elements each;
# measured at the cap, empty items take about 270 MiB, empty elements 130 MiB and 150 MiB more for their metadata.
_MAX_ELEMENTS = 500_000
# A header past this many elements and items reads on only while it holds the process's one permit: a few such parses
# at once take more memory than a worker has, and each holds the GIL for seconds.
_LARGE_HEADER = 20_000
_LARGE_PARSES = threading.BoundedSemaphore(1)
LARGE_WAIT_SECONDS = 30  # then a large header waiting for the permit gives up instead of holding its thread
_MAX_DEPTH = 64  # sequence nesting; SR content trees nest about ten deep, far below what the recursion limit allows
# Item headers one walk visits: at a few milliseconds per ranged read a walk takes under a minute, and an instance
# with more fragments and no usable offset table is refused rather than answered after the client gave up.
_MAX_FRAGMENTS = 10_000
_SCAN_AHEAD = 4 << 10  # read ahead of an item header after a short item, so densely packed headers cost few reads
_MAX_SPAN = 1 << 20  # offset table entries further apart than this are read one by one
_CHUNK = 1 << 20  # bytes of a range read and sent at a time

_IMPLICIT = "1.2.840.10008.1.2"
_EXPLICIT = "1.2.840.10008.1.2.1"
_OCTET_STREAM = "application/octet-stream"
# PS3.18 2026e Table 8.7.3-5; the encapsulated uncompressed syntax (.1.98) is in Table 8.7.3-4.
_MEDIA_TYPES = {
    f"1.2.840.10008.1.2.{suffix}": media_type
    for media_type, suffixes in {
        "image/jpeg": ("4.50", "4.51", "4.57", "4.70"),
        "image/jls": ("4.80", "4.81"),
        "image/jp2": ("4.90", "4.91"),
        "image/jpx": ("4.92", "4.93"),
        "image/jphc": ("4.201", "4.202", "4.203"),
        "image/jxl": ("4.110", "4.111", "4.112"),
        "image/dicom-rle": ("5",),
        "application/x-deflate": ("8.1",),
        _OCTET_STREAM: ("1.98",),
        "video/mpeg": ("4.100", "4.100.1", "4.101", "4.101.1"),
        "video/mp4": tuple(f"4.{n}{fragmentable}" for n in range(102, 107) for fragmentable in ("", ".1")),
        "video/H265": ("4.107", "4.108"),
    }.items()
    for suffix in suffixes
}

_CHARSET = 0x00080005
_FLOAT_PIXEL_DATA, _PIXEL_DATA = 0x7FE00008, 0x7FE00010
_PIXEL_DATA_TAGS = (_FLOAT_PIXEL_DATA, 0x7FE00009, _PIXEL_DATA)  # Float, Double Float and Pixel Data
_EXTENDED_OFFSET_TABLES = (0x7FE00001, 0x7FE00002)  # the Extended Offset Table and its lengths
_ITEM, _ITEM_END, _SEQUENCE_END = 0xFFFEE000, 0xFFFEE00D, 0xFFFEE0DD
_UNDEFINED = 0xFFFFFFFF
_VRS = frozenset(vr.value for vr in VR)
_LONG_VRS = frozenset(("OB", "OD", "OF", "OL", "OV", "OW", "SQ", "SV", "UC", "UN", "UR", "UT", "UV"))
_BINARY_VRS = frozenset(("OB", "OD", "OF", "OL", "OV", "OW", "UN"))
_SEARCH = (0x00080016, 0x00080018, 0x00200013, 0x00280008, 0x00280010, 0x00280011, 0x00280100)
# A RetrieveURL in a file leads to wherever the file came from, a PACS say, which no caller may learn of: as the PACS
# store drops each one that does not name the series, metadata gives every stored one without its value.
_RETRIEVE_URL = 0x00081190
_AVAILABLE_SYNTAX = "00083002"  # Available Transfer Syntax UID, which PS3.18 names for the syntax an instance is in
_SOP_UID = re.compile(SOP_UID_PATTERN)

Span = Tuple[int, int]  # (offset, length) of bytes in a file


class DicomFileError(Exception):
    """A file cannot give the answer asked for; the subclass says why."""


class NotDicomError(DicomFileError):
    """The file is no DICOM Part-10 file."""


class MalformedDicomError(DicomFileError):
    """The file is cut off, or its lengths or attributes contradict it."""


class UnsupportedDicomError(DicomFileError):
    """The file may be valid, but this module does not read it: its transfer syntax, size or frame layout."""


class NotFoundError(DicomFileError):
    """The instance has no such frame or bulk data element."""


class NotAcceptableError(DicomFileError):
    """The Accept header admits no answer without transcoding."""


class ReaderBusy(Exception):
    """A header past ``_LARGE_HEADER`` elements got no permit within ``LARGE_WAIT_SECONDS``; the file may be fine."""


class Source(Protocol):
    """One stored file: its size, and ``length`` bytes at ``offset`` as an object store's ranged GET returns them."""

    size: int

    def read(self, offset: int, length: int) -> bytes: ...


class BytesSource:
    """A file held in memory."""

    def __init__(self, data: bytes) -> None:
        self.data, self.size = data, len(data)

    def read(self, offset: int, length: int) -> bytes:
        return self.data[offset : offset + length]


@dataclass(frozen=True)
class BulkElement:
    vr: str
    offset: int
    length: int


@dataclass(frozen=True)
class PixelData:
    """Where the top-level (Float, Double Float) Pixel Data value lies: ``length`` bytes at ``offset``, or for
    encapsulated pixel data (``length`` None) its Basic Offset Table value, the Extended Offset Table and its lengths
    if both are present, and the item of the first fragment, from which both tables count."""

    tag: int
    vr: str
    offset: int
    length: Optional[int]
    basic_offset_table: Span = (0, 0)
    extended_offset_table: Optional[Tuple[Span, Span]] = None
    first_fragment: int = 0


@dataclass(frozen=True)
class Header:
    """A file read up to its pixel data value.

    ``dataset`` holds the elements before the top-level pixel data, its ``file_meta`` the File Meta Information. A value
    given by BulkDataURI is a deferred element pydicom cannot read (there is no open file); ``bulk`` holds its VR and
    position by bulk data path.
    """

    source: Source
    dataset: Dataset
    transfer_syntax: str
    pixel_data: Optional[PixelData]
    bulk: Dict[str, BulkElement]
    window: _Window = field(repr=False)


class Part(NamedTuple):
    content_type: str
    source: Source
    pieces: Iterable[Union[Span, bytes]]  # the body: ranges of ``source`` and bytes made from it


@dataclass(frozen=True)
class Answer:
    """A retrieve as stored: parts of one media type, and their transfer syntax if they share one."""

    media_type: str
    transfer_syntax: Optional[str]
    parts: Iterable[Part]


def _read(source: Source, offset: int, length: int) -> bytes:
    data = source.read(offset, length)
    if len(data) != length:
        raise MalformedDicomError(f"Read {len(data)} of {length} bytes at byte {offset}: the file is cut off")
    return data


class _Window:
    """The bytes last read from a file; a read outside them replaces them with what it fetches.

    While the header is read (``budget`` set), a read fetches ``_FIRST_READ`` bytes, twice as many on each read that
    continues the last, so a long header costs few reads, and all of them ``budget`` bytes at most. Afterwards a read
    fetches what it needs and the ``ahead`` bytes it asks for.
    """

    def __init__(self, source: Source, budget: Optional[int] = None) -> None:
        self.source, self.start, self.data = source, 0, b""
        self.step, self.budget = _FIRST_READ, budget

    def read(self, offset: int, length: int, ahead: int = 0) -> bytes:
        end = offset + length
        if end > self.source.size:
            raise MalformedDicomError(f"The file ends at byte {self.source.size}, before byte {end}")
        if not (self.start <= offset and end <= self.start + len(self.data)):
            fetch = min(length + ahead, self.source.size - offset)
            if self.budget is not None:
                if offset > self.start + len(self.data):
                    self.step = _FIRST_READ
                fetch = min(max(length, self.step), self.source.size - offset, self.budget)
                if fetch < length:
                    raise UnsupportedDicomError(f"The header is longer than {_MAX_HEADER} bytes")
                self.step, self.budget = self.step * 2, self.budget - fetch
            self.start, self.data = offset, _read(self.source, offset, fetch)
        return self.data[offset - self.start : end - self.start]


class _Parse:
    """A header being read: its window, the bulk data found so far, how many elements and items it holds, whether it
    builds the values of sequences, and whether it holds the large-header permit."""

    def __init__(self, source: Source, sequences: bool) -> None:
        self.window, self.bulk, self.made = _Window(source, _MAX_HEADER), {}, 0
        self.sequences, self.permitted = sequences, False

    def count(self) -> None:
        self.made += 1
        if self.made == _LARGE_HEADER:
            if not _LARGE_PARSES.acquire(timeout=LARGE_WAIT_SECONDS):
                raise ReaderBusy(f"Another header of more than {_LARGE_HEADER} elements is being read")
            self.permitted = True
        if self.made > _MAX_ELEMENTS:
            raise UnsupportedDicomError(f"The header holds more than {_MAX_ELEMENTS} elements and items")


def _converted(convert: Callable[[], Any], what: str) -> Any:
    try:
        return convert()
    except Exception as exc:  # pydicom raises many types for a value it cannot convert
        raise MalformedDicomError(f"{what} has a value pydicom cannot read") from exc


def _value(dataset: Dataset, keyword: str, default: Any = None) -> Any:
    """The value of ``keyword``, ``default`` if it has none; MalformedDicomError if pydicom cannot convert it."""
    value = _converted(lambda: dataset.get(keyword), keyword)
    return default if value is None or value == "" else value


def _int(dataset: Dataset, keyword: str, default: Optional[int] = None) -> int:
    value = _value(dataset, keyword, default)
    try:
        return int(value)
    except Exception as exc:  # None, a list, a float out of range
        raise MalformedDicomError(f"{keyword} is missing or no integer") from exc


def _element(window: _Window, pos: int, implicit: bool, limit: int) -> Tuple[int, Optional[str], int, int]:
    """The tag, VR as written (None in implicit VR and for items), value length and value offset of the element at
    ``pos``."""
    if pos + 8 > limit:
        raise MalformedDicomError(f"No element fits at byte {pos}")
    head = window.read(pos, 8)
    group, element, length = struct.unpack("<HHI", head)
    tag = group << 16 | element
    if implicit or group == 0xFFFE:
        return tag, None, length, pos + 8
    vr = head[4:6].decode("latin-1")
    if vr not in _VRS:
        raise MalformedDicomError(f"Invalid VR {vr!r} at byte {pos}")
    if vr not in _LONG_VRS:
        return tag, vr, struct.unpack_from("<H", head, 6)[0], pos + 8
    if pos + 12 > limit:
        raise MalformedDicomError(f"No element fits at byte {pos}")
    return tag, vr, struct.unpack("<I", window.read(pos + 8, 4))[0], pos + 12


def _known_vr(tag: int, vr: Optional[str]) -> str:
    """``vr``, or if the file does not state it the dictionary's; of an ambiguous one OW as implicit VR has it, else the
    first."""
    if vr is not None:
        return vr
    try:
        vr = dictionary_VR(tag)
    except KeyError:
        return "UN"
    return "OW" if "OW" in vr else vr[:2]


def _items(window: _Window, pos: int, end: Optional[int], limit: int, spans: Optional[List[Span]] = None) -> int:
    """Walk the items from ``pos`` up to ``end``, or up to the sequence delimiter if ``end`` is None, reading only their
    headers; add the span of each value to ``spans`` and return the position after them. The spans already in
    ``spans`` count against ``_MAX_FRAGMENTS``, so that one list bounds the walks of a whole request."""
    visited, ahead = len(spans or ()), 0
    while end is None or pos < end:
        group, element, length = struct.unpack("<HHI", window.read(pos, 8, ahead))
        tag = group << 16 | element
        if tag == _SEQUENCE_END and end is None:
            return pos + 8
        if tag != _ITEM or length == _UNDEFINED or pos + 8 + length > (limit if end is None else min(end, limit)):
            raise MalformedDicomError(f"No item that fits at byte {pos}")
        visited += 1
        if visited > _MAX_FRAGMENTS:
            raise UnsupportedDicomError(
                f"More than {_MAX_FRAGMENTS} fragments to walk: the file has no usable offset table to locate frames"
            )
        if spans is not None:
            spans.append((pos + 8, length))
        pos += 8 + length
        ahead = _SCAN_AHEAD if length < _SCAN_AHEAD // 64 else 0  # after a short item the next header is near
    if pos != end:
        raise MalformedDicomError(f"Items to end at byte {end} start after it")
    return pos


def _sequence(
    parse: _Parse, pos: int, end: Optional[int], limit: int, implicit: bool, encoding, path: str
) -> Tuple[List[Optional[Dataset]], int]:
    """The items from ``pos`` up to ``end``, or up to the sequence delimiter if ``end`` is None; and the position after
    them."""
    if path.count("/") >= 2 * _MAX_DEPTH:
        raise UnsupportedDicomError(f"Sequences nest deeper than {_MAX_DEPTH} levels")
    items: List[Optional[Dataset]] = []
    while end is None or pos < end:
        tag, _, length, value = _element(parse.window, pos, True, limit)
        if tag == _SEQUENCE_END and end is None:
            return items, value
        if tag != _ITEM:
            raise MalformedDicomError(f"No sequence item at byte {pos}")
        parse.count()
        item_end = None if length == _UNDEFINED else value + length
        item, pos = _dataset(parse, value, item_end, limit, implicit, encoding, f"{path}/{len(items)}/")
        items.append(item)
    return items, pos


def _dataset(
    parse: _Parse,
    pos: int,
    end: Optional[int],
    limit: int,
    implicit: bool,
    encoding,
    path: str,
    stop: Optional[Callable[[int], bool]] = None,
) -> Tuple[Optional[Dataset], int]:
    """The elements from ``pos`` up to ``end``; if ``end`` is None up to an item delimiter or, given ``stop``, up to
    ``limit`` or the first element whose tag ``stop`` accepts. Returns them and the position after them; in a read
    without sequences, below the top level, only that position, with None and nothing built."""
    if end is not None:
        if end > limit:
            raise MalformedDicomError(f"An item at byte {pos} runs past its end")
        limit = end
    window, elements, build = parse.window, {}, parse.sequences or not path
    dataset = Dataset(elements, parent_encoding=encoding) if build else None
    while end is None or pos < end:
        if stop is not None and (pos == limit or stop(_element(window, pos, True, limit)[0])):
            break
        tag, vr, length, value = _element(window, pos, implicit, limit)
        if tag == _ITEM_END and end is None and stop is None:
            pos = value
            break
        if tag >> 16 == 0xFFFE:
            raise MalformedDicomError(f"Unexpected item tag at byte {pos}")
        parse.count()
        known, element_path = _known_vr(tag, vr), f"{path}{tag:08X}"
        if length == _UNDEFINED and known in ("SQ", "UN"):  # PS3.5 6.2.2: an undefined length UN is implicit VR SQ
            items, pos = _sequence(parse, value, None, limit, implicit or known == "UN", encoding, element_path)
            if parse.sequences:
                elements[BaseTag(tag)] = DataElement(tag, "SQ", Sequence(items), value, is_undefined_length=True)
            continue
        if length == _UNDEFINED:  # encapsulated pixel data below the top level, such as an icon's
            after = _items(window, value, None, limit)
            length = after - 8 - value
        else:
            after = value + length
        if after > limit:
            raise MalformedDicomError(f"Element {element_path} runs past its end")
        if known == "SQ" and parse.sequences:
            items, _ = _sequence(parse, value, after, after, implicit, encoding, element_path)
            elements[BaseTag(tag)] = DataElement(tag, "SQ", Sequence(items), value)
        elif known == "SQ" or not build:
            pass  # skipped unread: nothing of it is built, so what it holds counts against no bound
        elif known in _BINARY_VRS and length > _BULK_THRESHOLD:
            parse.bulk[element_path] = BulkElement(known, value, length)
            elements[BaseTag(tag)] = RawDataElement(BaseTag(tag), vr, length, None, value, implicit, True)
        else:
            raw = window.read(value, length)
            elements[BaseTag(tag)] = RawDataElement(BaseTag(tag), vr, length, raw, value, implicit, True)
            if tag == _CHARSET:
                encoding = _converted(lambda: convert_encodings(dataset[tag].value), "SpecificCharacterSet")
        pos = after
    if build:
        dataset.set_original_encoding(implicit, True, encoding)
    return dataset, pos


def read_header(source: Source, sequences: bool = True) -> Header:
    """Read ``source`` up to its pixel data value: one ranged read for most files, and never a skipped bulk value.

    Implicit and explicit VR little endian and the encapsulated syntaxes of PS3.18 Table 8.7.3-5 are read; any other
    transfer syntax, Explicit VR Big Endian and Deflated Explicit VR Little Endian among them, is refused.

    Without ``sequences`` no value of a sequence is built, and one of defined length is not even read, such as the
    per-frame functional groups: the header then serves ``stored_media_type``, ``frames`` and ``search_entry``, not
    ``metadata`` or ``bulkdata``. ``ReaderBusy`` if a large header gets no permit to be read in time.
    """
    parse = _Parse(source, sequences)
    try:
        window, size = parse.window, source.size
        if size < 132 or window.read(128, 4) != b"DICM":
            raise NotDicomError("The file is no DICOM Part-10 file")
        meta, pos = _dataset(parse, 132, None, size, False, default_encoding, "", lambda tag: tag >> 16 != 2)
        syntax = _value(meta, "TransferSyntaxUID")
        if not isinstance(syntax, str):
            raise MalformedDicomError("The file meta information has no TransferSyntaxUID")
        syntax = str(syntax)
        if syntax not in (_IMPLICIT, _EXPLICIT, *_MEDIA_TYPES):
            raise UnsupportedDicomError(f"Files in transfer syntax {syntax} are not read")
        implicit = syntax == _IMPLICIT
        dataset, pos = _dataset(
            parse, pos, None, size, implicit, default_encoding, "", lambda tag: tag >= _FLOAT_PIXEL_DATA
        )
        dataset.file_meta = FileMetaDataset(meta)
        pixel_data = None
        if pos < size and _element(window, pos, True, size)[0] in _PIXEL_DATA_TAGS:
            pixel_data = _pixel_data(window, dataset, _element(window, pos, implicit, size), syntax in _MEDIA_TYPES)
        window.budget = None
        return Header(source, dataset, syntax, pixel_data, parse.bulk, window)
    finally:
        if parse.permitted:
            _LARGE_PARSES.release()


def _pixel_data(window: _Window, dataset: Dataset, element: tuple, encapsulated_syntax: bool) -> PixelData:
    tag, vr, length, value = element
    vr, encapsulated = _known_vr(tag, vr), encapsulated_syntax and tag == _PIXEL_DATA  # float pixel data is native
    if encapsulated != (length == _UNDEFINED):
        raise MalformedDicomError("The pixel data length contradicts the transfer syntax")
    if not encapsulated:
        if value + length > window.source.size:
            raise MalformedDicomError("The pixel data runs past the end of the file")
        return PixelData(tag, vr, value, length)
    item, _, table_length, table = _element(window, value, True, window.source.size)
    if item != _ITEM or table_length == _UNDEFINED or table + table_length > window.source.size:
        raise MalformedDicomError("The pixel data starts with no Basic Offset Table item")
    # Tables not stored as values (written as a sequence, say) are ignored, as if absent.
    tables = [dataset.get_item(tag, keep_deferred=True) for tag in _EXTENDED_OFFSET_TABLES]
    extended = None
    if all(isinstance(raw, RawDataElement) for raw in tables):
        extended = tuple((raw.value_tell, raw.length) for raw in tables)
    return PixelData(tag, vr, value, None, (table, table_length), extended, table + table_length)


def _element_json(dataset: Dataset, tag: int) -> Optional[dict]:
    try:
        json = dataset[tag].to_json_dict(None, _BULK_THRESHOLD)
    except Exception:  # what pydicom raises for a value it cannot convert
        return None
    # JSON has no NaN or infinity, so such a value cannot be converted either
    return None if any(isinstance(v, float) and not math.isfinite(v) for v in json.get("Value", ())) else json


def _json(dataset: Dataset, prefix: str, base: str, bulk: Dict[str, BulkElement]) -> dict:
    result = {}
    for tag in dataset.keys():
        key = f"{tag:08X}"
        path, element = prefix + key, dataset.get_item(tag, keep_deferred=True)
        if tag == _RETRIEVE_URL:
            result[key] = {"vr": "UR"}
        elif path in bulk:
            result[key] = {"vr": bulk[path].vr, "BulkDataURI": base + path}
        elif element.VR == "SQ":
            items = [_json(item, f"{path}/{i}/", base, bulk) for i, item in enumerate(element.value)]
            result[key] = {"vr": "SQ", "Value": items} if items else {"vr": "SQ"}
        else:  # a value pydicom cannot convert is left out, as an empty one is
            result[key] = _element_json(dataset, tag) or {"vr": _known_vr(tag, element.VR)}
    return result


def _instance_url(header: Header) -> str:
    sop_uid = _value(header.dataset, "SOPInstanceUID")
    if not isinstance(sop_uid, str) or not _SOP_UID.fullmatch(sop_uid):
        raise MalformedDicomError("The file has no valid SOPInstanceUID")
    return f"instances/{sop_uid}"


def metadata(header: Header, prefix: str = "") -> dict:
    """The instance as WADO-RS metadata gives it, as DICOM JSON: bulk values by BulkDataURI, the pixel data by that of
    the instance, as the PACS gives it, and the stored transfer syntax as Available Transfer Syntax UID; each URL put
    after ``prefix``."""
    url = prefix + _instance_url(header)
    result = _json(header.dataset, "", f"{url}/bulkdata/", header.bulk)
    result[_AVAILABLE_SYNTAX] = {"vr": "UI", "Value": [header.transfer_syntax]}
    if header.pixel_data is not None:
        result[f"{header.pixel_data.tag:08X}"] = {"vr": header.pixel_data.vr, "BulkDataURI": url}
    return dict(sorted(result.items()))


def search_entry(header: Header, prefix: str = "") -> dict:
    """The instance as an instance-level QIDO-RS search lists it, its RetrieveURL relative to the DICOM root put after
    ``prefix``, with the stored transfer syntax as Available Transfer Syntax UID; an attribute pydicom cannot convert
    is left out."""
    entry = {f"{tag:08X}": _element_json(header.dataset, tag) for tag in _SEARCH if tag in header.dataset}
    entry["00081190"] = {"vr": "UR", "Value": [prefix + _instance_url(header)]}
    entry[_AVAILABLE_SYNTAX] = {"vr": "UI", "Value": [header.transfer_syntax]}
    return {key: value for key, value in sorted(entry.items()) if value is not None}


def stored_media_type(header: Header, instance: bool = False) -> Tuple[str, str]:
    """The media type and transfer syntax the instance, or else its frames, are sent in, from the header alone, so that
    ``negotiate`` can refuse before anything else is read."""
    if instance:
        return "application/dicom", header.transfer_syntax
    if header.pixel_data is None:
        raise NotFoundError("The instance has no pixel data")
    if header.pixel_data.length is not None:
        return _OCTET_STREAM, _EXPLICIT
    return _MEDIA_TYPES[header.transfer_syntax], header.transfer_syntax


def _entries(window: _Window, offset: int, width: int, indexes: Iterable[int]) -> Dict[int, int]:
    """The entries at ``indexes`` of the table of ``width``-byte integers at ``offset``, in one read if they lie close."""
    indexes = sorted(set(indexes))
    fmt, low, high = "<Q" if width == 8 else "<I", indexes[0], indexes[-1]
    if (high - low + 1) * width <= _MAX_SPAN:
        data = window.read(offset + low * width, (high - low + 1) * width)
        return {i: struct.unpack_from(fmt, data, (i - low) * width)[0] for i in indexes}
    return {i: struct.unpack(fmt, window.read(offset + i * width, width))[0] for i in indexes}


def _spans(window: _Window, pos: int, end: Optional[int], request: List[Span]) -> List[Span]:
    """The fragment values from ``pos`` up to ``end``, or up to the sequence delimiter, added to those ``request``
    located before."""
    start = len(request)
    _items(window, pos, end, window.source.size, request)
    return request[start:]


def _encapsulated_frames(header: Header, numbers: List[int], count: int) -> Dict[int, List[Span]]:
    """The fragments of each frame, located by the Extended Offset Table, else the Basic Offset Table, else by
    walking the fragments' item headers."""
    pixel, window, size = header.pixel_data, header.window, header.source.size
    first = pixel.first_fragment
    if pixel.extended_offset_table:
        (table, table_length), (lengths, lengths_length) = pixel.extended_offset_table
        if table_length != 8 * count or lengths_length != 8 * count:
            raise MalformedDicomError("The Extended Offset Table does not hold one entry per frame")
        offsets = _entries(window, table, 8, (n - 1 for n in numbers))
        sizes = _entries(window, lengths, 8, (n - 1 for n in numbers))
        spans = {n: (first + offsets[n - 1] + 8, sizes[n - 1]) for n in numbers}
        if any(offset + length > size for offset, length in spans.values()):
            raise MalformedDicomError("The Extended Offset Table points past the end of the file")
        return {n: [span] for n, span in spans.items()}
    table, table_length = pixel.basic_offset_table
    if table_length:
        if table_length != 4 * count:
            raise MalformedDicomError("The Basic Offset Table does not hold one entry per frame")
        offsets = _entries(window, table, 4, [n - 1 for n in numbers] + [n for n in numbers if n < count])
        request: List[Span] = []
        return {
            n: _spans(window, first + offsets[n - 1], first + offsets[n] if n < count else None, request)
            for n in numbers
        }
    fragments = _spans(window, first, None, [])
    if count == 1:
        return {1: fragments}
    if len(fragments) != count:
        raise UnsupportedDicomError(f"{len(fragments)} fragments hold {count} frames, and no offset table says how")
    return {n: [fragments[n - 1]] for n in numbers}


def _bits(source: Source, offset: int, frame_bits: int, numbers: List[int]) -> Iterator[Union[Span, bytes]]:
    """The frames of 1-bit pixel data as one bitstream from the first bit of its first byte, zero-padded to a whole
    byte (PS3.18 8.7.3.3.1, Note 2): a span of the file while frame and stream align on a byte, else ``_CHUNK`` bytes
    at a time, shifted."""
    carry = carried = 0  # bits read but not sent yet, and how many
    for number in numbers:
        start, end = (number - 1) * frame_bits, number * frame_bits
        if start % 8 == carried == 0 and frame_bits >= 8:
            yield (offset + start // 8, frame_bits // 8)
            start += frame_bits // 8 * 8
        while start < end:
            first = start // 8
            stop = min(end, (first + _CHUNK) * 8)
            value = int.from_bytes(_read(source, offset + first, (stop + 7) // 8 - first), "little") >> start % 8
            carry |= (value & ((1 << (stop - start)) - 1)) << carried
            whole, carried = (carried + stop - start) // 8, (carried + stop - start) % 8
            if whole:
                yield (carry & ((1 << 8 * whole) - 1)).to_bytes(whole, "little")
                carry >>= 8 * whole
            start = stop
    if carried:
        yield carry.to_bytes(1, "little")


def _native_frames(header: Header, numbers: List[int], count: int) -> Answer:
    dataset, pixel = header.dataset, header.pixel_data
    bits = _int(dataset, "BitsAllocated")
    frame_bits = _int(dataset, "Rows") * _int(dataset, "Columns") * _int(dataset, "SamplesPerPixel", 1) * bits
    if _value(dataset, "PhotometricInterpretation") == "YBR_FULL_422":
        frame_bits = frame_bits // 3 * 2
    if not (bits == 1 or bits % 8 == 0) or frame_bits <= 0 or (count * frame_bits + 7) // 8 > pixel.length:
        raise MalformedDicomError("The pixel data does not hold the frames its attributes describe")
    content_type = f"{_OCTET_STREAM}; transfer-syntax={_EXPLICIT}"
    if bits == 1:
        parts = [Part(content_type, header.source, _bits(header.source, pixel.offset, frame_bits, numbers))]
    else:
        length = frame_bits // 8
        parts = [Part(content_type, header.source, [(pixel.offset + (n - 1) * length, length)]) for n in numbers]
    return Answer(_OCTET_STREAM, _EXPLICIT, parts)


def frames(header: Header, numbers: List[int]) -> Answer:
    """The frames ``numbers``, counted from 1, as stored: one part each, but one bitstream part for 1-bit native pixel
    data and one part holding the whole stream for video. Each distinct frame is located once."""
    if not numbers:
        raise NotFoundError("No frame was asked for")
    media_type, syntax = stored_media_type(header)
    pixel = header.pixel_data
    count = _int(header.dataset, "NumberOfFrames", 1)
    for number in numbers:
        if not 1 <= number <= count:
            raise NotFoundError(f"The instance has no frame {number}")
    if pixel.length is not None:
        return _native_frames(header, numbers, count)
    if media_type.startswith("video/"):  # one video stream holds all frames (PS3.18 8.7.3.3.2)
        bodies = [_spans(header.window, pixel.first_fragment, None, [])]
    else:
        located = _encapsulated_frames(header, sorted(set(numbers)), count)
        bodies = [located[n] for n in numbers]
    content_type = f"{media_type}; transfer-syntax={syntax}"
    return Answer(media_type, syntax, [Part(content_type, header.source, body) for body in bodies])


def bulkdata(header: Header, path: str) -> Answer:
    """The value of the element at bulk data ``path``, as one part."""
    element = header.bulk.get(path.upper())
    if element is None:
        raise NotFoundError(f"The instance has no bulk data at {path}")
    content_type = f"{_OCTET_STREAM}; transfer-syntax={_EXPLICIT}"
    return Answer(_OCTET_STREAM, _EXPLICIT, [Part(content_type, header.source, [(element.offset, element.length)])])


def instance_part(source: Source, transfer_syntax: Optional[str] = None) -> Part:
    """The whole file as a part of an instance or series retrieve."""
    syntax = f"; transfer-syntax={transfer_syntax}" if transfer_syntax else ""
    return Part(f"application/dicom{syntax}", source, [(0, source.size)])


def negotiate(accept: Optional[str], media_type: str, transfer_syntax: Optional[str]) -> None:
    """Raise NotAcceptableError unless ``accept`` admits the answer as stored; nothing is transcoded.

    Admitted are no Accept, ``*/*``, and ``multipart/related`` either with ``transfer-syntax=*``, whatever its ``type``,
    or with a ``type`` (by default ``application/dicom`` for instances, else ``application/octet-stream``) that is
    ``media_type`` or a wildcard for it and a ``transfer-syntax`` that is absent or ``transfer_syntax``. A media range
    with ``q=0`` admits nothing. This is more lenient than PS3.18, where ``*`` covers only the syntaxes of the ``type``
    named (8.7.3.3), an absent ``transfer-syntax`` means the media type's default (8.7.8.2), and instances are never sent
    in Implicit VR (8.7.3.4): image loaders ask for ``type=application/octet-stream; transfer-syntax=*`` and expect
    compressed frames as stored, as PACS servers answer them.
    """
    if accept is None:
        return
    default = "application/dicom" if media_type == "application/dicom" else _OCTET_STREAM
    types = ("*/*", f"{media_type.split('/')[0]}/*".lower(), media_type.lower())
    for media_range in parse_http_list(accept):
        kind, *pairs = media_range.split(";")
        params = {
            name.strip().lower(): value.strip().strip('"') for name, _, value in (p.partition("=") for p in pairs)
        }
        if re.fullmatch(r"0(\.0{0,3})?", params.get("q", "")):
            continue
        kind, syntax = kind.strip().lower(), params.get("transfer-syntax")
        if kind == "*/*" or (
            kind == "multipart/related"
            and (syntax == "*" or (params.get("type", default).lower() in types and syntax in (None, transfer_syntax)))
        ):
            return
    raise NotAcceptableError(f"Accept admits no answer as stored, which is {media_type} in {transfer_syntax}")


def _body(parts: Iterable[Part], boundary: str) -> Iterator[bytes]:
    for content_type, source, pieces in parts:
        yield f"--{boundary}\r\nContent-Type: {content_type}\r\n\r\n".encode()
        window, ahead = _Window(source), 0
        for piece in pieces:
            if isinstance(piece, bytes):
                yield piece
                continue
            offset, length = piece
            for start in range(offset, offset + length, _CHUNK):
                yield window.read(start, min(_CHUNK, offset + length - start), ahead)
            ahead = _SCAN_AHEAD if length < _SCAN_AHEAD // 64 else 0  # short fragments: read the next ones with it
        yield b"\r\n"
    yield f"--{boundary}--\r\n".encode()


def multipart(answer: Answer) -> Tuple[str, Iterator[bytes]]:
    """The Content-Type of ``answer`` as ``multipart/related``, and its body, read part by part as it is sent."""
    boundary = uuid.uuid4().hex
    syntax = f"; transfer-syntax={answer.transfer_syntax}" if answer.transfer_syntax else ""
    return f'multipart/related; type="{answer.media_type}"{syntax}; boundary={boundary}', _body(answer.parts, boundary)
