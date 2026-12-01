"""The file-based DICOM reader, against Part-10 files pydicom writes in memory."""

import collections
import io
import math
import os
import random
import re
import struct
import threading
import time

import pytest
from app.models import BULKDATA_PATH_PATTERN, SOP_UID_PATTERN
from app.services import dicom_file
from app.services.dicom_file import (
    Answer,
    BytesSource,
    MalformedDicomError,
    NotAcceptableError,
    NotDicomError,
    NotFoundError,
    UnsupportedDicomError,
    bulkdata,
    frames,
    instance_part,
    metadata,
    multipart,
    negotiate,
    read_header,
    search_entry,
    stored_media_type,
)
from pydicom import Dataset, dcmread
from pydicom.dataset import FileMetaDataset
from pydicom.encaps import encapsulate, encapsulate_extended, get_frame
from pydicom.pixels import get_decoder
from pydicom.uid import (
    MPEG4HP41,
    DeflatedExplicitVRLittleEndian,
    ExplicitVRBigEndian,
    ExplicitVRLittleEndian,
    HTJ2KLossless,
    ImplicitVRLittleEndian,
    JPEG2000Lossless,
    JPEGBaseline8Bit,
    JPEGLSLossless,
    RLELossless,
)
from requests_toolbelt.multipart.decoder import MultipartDecoder

_SOP = "1.2.826.0.1.3680043.8.498.7"
_KIB = 1 << 10
_DEFLATED_FRAMES = "1.2.840.10008.1.2.8.1"  # unknown to pydicom 3.0
_FRAMES = [os.urandom(2 * n + 40) for n in range(5)]


class _Ceiling(BaseException):
    """More reads or bytes than a test allows; no ``except Exception`` in the module can hide it."""


class _Counting(BytesSource):
    """An in-memory file that records each ranged read as ``(offset, length)`` and allows only so many."""

    def __init__(self, data: bytes, max_reads: int = 1000, max_bytes: int = 64 << 20) -> None:
        super().__init__(data)
        self.reads: list = []
        self.max_reads, self.max_bytes = max_reads, max_bytes

    def read(self, offset: int, length: int) -> bytes:
        self.reads.append((offset, length))
        if len(self.reads) > self.max_reads or sum(n for _, n in self.reads) > self.max_bytes:
            raise _Ceiling(f"{len(self.reads)} reads of {sum(n for _, n in self.reads)} bytes")
        return super().read(offset, length)


def _image(rows=4, columns=4, bits=16, samples=1, number_of_frames=None) -> Dataset:
    ds = Dataset()
    ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.2"
    ds.SOPInstanceUID = _SOP
    ds.Modality = "CT"
    ds.InstanceNumber = 7
    ds.Rows, ds.Columns, ds.SamplesPerPixel = rows, columns, samples
    ds.PhotometricInterpretation = "MONOCHROME2" if samples == 1 else "RGB"
    if samples > 1:
        ds.PlanarConfiguration = 0
    ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = bits, bits, bits - 1, 0
    if number_of_frames is not None:
        ds.NumberOfFrames = number_of_frames
    return ds


def _file(ds: Dataset, syntax=ExplicitVRLittleEndian, pixels: bytes = None, encapsulated=False) -> bytes:
    if pixels is not None:
        ds.PixelData = pixels
        if encapsulated:
            ds["PixelData"].VR = "OB"
            ds["PixelData"].is_undefined_length = True
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = syntax
    ds.file_meta.MediaStorageSOPClassUID = ds.SOPClassUID
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    buffer = io.BytesIO()
    ds.save_as(buffer, enforce_file_format=True)
    return buffer.getvalue()


def _patch(data: bytes, signature: bytes, skip: int, value: bytes) -> bytes:
    """``data`` with ``value`` written ``skip`` bytes after the start of its one ``signature``."""
    assert data.count(signature) == 1
    at = data.index(signature) + skip
    return data[:at] + value + data[at + len(value) :]


def _bodies(answer: Answer) -> list:
    return [
        b"".join(piece if isinstance(piece, bytes) else part.source.read(*piece) for piece in part.pieces)
        for part in answer.parts
    ]


def _frames(header, numbers) -> list:
    return _bodies(frames(header, numbers))


def _pack(bits: list) -> bytes:
    """1-bit pixels packed as DICOM packs them, the first in the least significant bit of the first byte."""
    return bytes(sum(bit << i for i, bit in enumerate(bits[n : n + 8])) for n in range(0, len(bits), 8))


_UNDEFINED = 0xFFFFFFFF
_SEQUENCE_END = struct.pack("<HHI", 0xFFFE, 0xE0DD, 0)


def _el(group: int, element: int, vr: str, value: bytes = b"", length: int = None) -> bytes:
    """An element in explicit VR little endian, as a hostile file may write it."""
    length = len(value) if length is None else length
    if vr in ("OB", "OD", "OF", "OL", "OV", "OW", "SQ", "SV", "UC", "UN", "UR", "UT", "UV"):
        return struct.pack("<HH2sHI", group, element, vr.encode(), 0, length) + value
    return struct.pack("<HH2sH", group, element, vr.encode(), length) + value


def _item(value: bytes = b"", length: int = None) -> bytes:
    return struct.pack("<HHI", 0xFFFE, 0xE000, len(value) if length is None else length) + value


def _even(text: str, pad: bytes = b" ") -> bytes:
    return text.encode() + pad * (len(text) % 2)


def _crafted(body=b"", pixels=None, syntax=ExplicitVRLittleEndian, number_of_frames=1) -> bytes:
    """A file of a 4x4 8-bit image with ``body`` among its elements, written byte by byte."""
    dataset = (
        _el(0x0008, 0x0016, "UI", _even("1.2.840.10008.5.1.4.1.1.2", b"\0"))
        + _el(0x0008, 0x0018, "UI", _even(_SOP, b"\0"))
        + body
        + _el(0x0028, 0x0002, "US", b"\1\0")
        + _el(0x0028, 0x0004, "CS", _even("MONOCHROME2"))
        + _el(0x0028, 0x0008, "IS", _even(str(number_of_frames)))
        + _el(0x0028, 0x0010, "US", b"\4\0")
        + _el(0x0028, 0x0011, "US", b"\4\0")
        + _el(0x0028, 0x0100, "US", b"\x08\0")
    )
    pixels = _el(0x7FE0, 0x0010, "OB", bytes(16)) if pixels is None else pixels
    return bytes(128) + b"DICM" + _el(0x0002, 0x0010, "UI", _even(syntax, b"\0")) + dataset + pixels


def _encapsulated(items: bytes) -> bytes:
    return _el(0x7FE0, 0x0010, "OB", length=_UNDEFINED) + items + _SEQUENCE_END


# Header


def test_a_typical_header_is_one_read_that_stops_at_the_pixel_data():
    pixels = os.urandom(512 * 512 * 2)
    source = _Counting(_file(_image(512, 512), pixels=pixels))

    header = read_header(source)

    assert source.reads == [(128, 64 * _KIB)]
    pixel = header.pixel_data
    assert source.data[pixel.offset : pixel.offset + pixel.length] == pixels
    assert (header.transfer_syntax, header.dataset.SOPInstanceUID, header.dataset.Rows) == (
        ExplicitVRLittleEndian,
        _SOP,
        512,
    )
    assert "PixelData" not in header.dataset


def _referencing(ds: Dataset, count: int) -> Dataset:
    ds.ReferencedImageSequence = [Dataset() for _ in range(count)]
    for n, item in enumerate(ds.ReferencedImageSequence):
        item.ReferencedSOPClassUID, item.ReferencedSOPInstanceUID = ds.SOPClassUID, f"1.2.3.{n}"
    return ds


def test_a_header_longer_than_the_first_read_is_read_in_doubling_steps():
    source = _Counting(_file(_referencing(_image(512, 512), 4000), pixels=os.urandom(512 * 512 * 2)))

    header = read_header(source)

    end = header.pixel_data.offset
    assert 192 * _KIB < end < 400 * _KIB
    assert [length for _, length in source.reads] == [64 * _KIB, 128 * _KIB, 256 * _KIB]
    assert len(header.dataset.ReferencedImageSequence) == 4000


def test_a_header_longer_than_the_cap_is_refused(monkeypatch):
    monkeypatch.setattr(dicom_file, "_MAX_HEADER", 100 * _KIB)
    source = _Counting(_file(_referencing(_image(), 4000), pixels=bytes(32)))

    with pytest.raises(UnsupportedDicomError):
        read_header(source)
    assert sum(length for _, length in source.reads) <= 100 * _KIB


def test_a_bulk_value_in_the_header_is_skipped_unread():
    ds = _image(512, 512)
    ds.add_new(0x00090010, "LO", "KAAPANA")
    ds.add_new(0x00091011, "OB", os.urandom(1 << 20))
    source = _Counting(_file(ds, pixels=os.urandom(512 * 512 * 2)))

    header = read_header(source)

    value = header.bulk["00091011"]
    assert source.data[value.offset : value.offset + value.length] == ds[0x00091011].value
    assert [length for _, length in source.reads] == [64 * _KIB, 64 * _KIB]
    assert source.reads[1][0] == value.offset + value.length


def test_undefined_length_sequences_and_items_are_read():
    ds = _referencing(_image(), 2)
    ds.ReferencedImageSequence[1].PurposeOfReferenceCodeSequence = [Dataset()]
    ds.ReferencedImageSequence[1].PurposeOfReferenceCodeSequence[0].CodeValue = "121311"
    for element in (ds["ReferencedImageSequence"], ds.ReferencedImageSequence[1]["PurposeOfReferenceCodeSequence"]):
        element.is_undefined_length = True
        for item in element.value:
            item.is_undefined_length_sequence_item = True
    data = _file(ds, pixels=bytes(32))
    assert data.count(b"\xfe\xff\x0d\xe0") == 3 and data.count(b"\xfe\xff\xdd\xe0") == 2

    header = read_header(BytesSource(data))

    assert header.dataset.ReferencedImageSequence[0].ReferencedSOPInstanceUID == "1.2.3.0"
    assert header.dataset.ReferencedImageSequence[1].PurposeOfReferenceCodeSequence[0].CodeValue == "121311"
    assert header.pixel_data.length == 32


@pytest.mark.parametrize("syntax", [ExplicitVRLittleEndian, ImplicitVRLittleEndian])
def test_private_tags_are_read_and_their_bulk_values_served(syntax):
    ds = _image()
    ds.add_new(0x00090010, "LO", "KAAPANA")
    ds.add_new(0x00091011, "LO", "private text")
    ds.add_new(0x00091012, "OB", os.urandom(2000))
    header = read_header(BytesSource(_file(ds, syntax, pixels=bytes(32))))

    json = metadata(header)

    assert json["00090010"] == {"vr": "LO", "Value": ["KAAPANA"]}
    assert json["00091011"]["vr"] == ("LO" if syntax == ExplicitVRLittleEndian else "UN")  # no private dictionary
    assert json["00091012"] == {
        "vr": "OB" if syntax == ExplicitVRLittleEndian else "UN",
        "BulkDataURI": f"instances/{_SOP}/bulkdata/00091012",
    }
    assert _bodies(bulkdata(header, "00091012")) == [ds[0x00091012].value]


def test_elements_after_the_pixel_data_are_ignored():
    ds = _image()
    ds.add_new(0x7FE10010, "LO", "KAAPANA")
    ds.add_new(0x7FE11001, "OB", os.urandom(4000))
    ds.DataSetTrailingPadding = bytes(64)
    header = read_header(BytesSource(_file(ds, pixels=bytes(32))))

    assert header.pixel_data.length == 32
    assert not {"7FE10010", "7FE11001", "FFFCFFFC"} & set(metadata(header))
    assert header.bulk == {}


def test_a_file_without_pixel_data_is_read_to_its_end():
    ds = Dataset()
    ds.SOPClassUID, ds.SOPInstanceUID = "1.2.840.10008.5.1.4.1.1.104.1", _SOP
    ds.MIMETypeOfEncapsulatedDocument = "application/pdf"
    ds.EncapsulatedDocument = os.urandom(300 * _KIB)
    ds.EncapsulatedDocumentLength = 300 * _KIB
    source = _Counting(_file(ds))

    header = read_header(source)

    assert header.pixel_data is None
    assert header.dataset.EncapsulatedDocumentLength == 300 * _KIB
    assert sum(length for _, length in source.reads) < 200 * _KIB
    assert _bodies(bulkdata(header, "00420011")) == [ds.EncapsulatedDocument]
    with pytest.raises(NotFoundError):
        frames(header, [1])


@pytest.mark.parametrize(
    "syntax", [ExplicitVRBigEndian, DeflatedExplicitVRLittleEndian], ids=["big-endian", "deflated-dataset"]
)
def test_transfer_syntaxes_not_read_are_refused(syntax):
    with pytest.raises(UnsupportedDicomError, match=syntax):
        read_header(BytesSource(_file(_image(), syntax, pixels=bytes(32))))


def test_a_transfer_syntax_unknown_here_is_refused():
    data = _patch(_file(_image(), pixels=bytes(32)), b"1.2.840.10008.1.2.1\x00", 0, b"1.2.3.4.5.6.7.8.9.10")

    with pytest.raises(UnsupportedDicomError, match=r"1\.2\.3\.4\.5\.6\.7\.8\.9\.10"):
        read_header(BytesSource(data))


@pytest.mark.parametrize(
    "data",
    [b"", b"x" * 131, os.urandom(4096), bytes(128) + b"DICX" + bytes(64)],
    ids=["empty", "short", "random", "no-dicm"],
)
def test_a_file_that_is_no_dicom_is_refused(data):
    with pytest.raises(NotDicomError):
        read_header(BytesSource(data))


@pytest.mark.parametrize("cut", [140, -100, -20], ids=["in-meta", "in-dataset", "in-pixel-data"])
def test_a_truncated_file_is_refused(cut):
    data = _file(_image(), pixels=os.urandom(64))

    with pytest.raises(MalformedDicomError):
        read_header(BytesSource(data[:cut]))


def test_truncated_encapsulated_pixel_data_refuses_its_frames():
    data = _file(_image(number_of_frames=2), JPEGBaseline8Bit, encapsulate(_FRAMES[:2], has_bot=False), True)
    header = read_header(BytesSource(data[:-30]))

    with pytest.raises(MalformedDicomError):
        frames(header, [1])


def test_truncated_pixel_data_refuses_a_frame_its_basic_offset_table_ends_past_the_file():
    data = _file(_image(number_of_frames=2), JPEGBaseline8Bit, encapsulate(_FRAMES[:2], has_bot=True), True)
    header = read_header(BytesSource(data[: -(8 + len(_FRAMES[1]) + 8 + 10)]))  # in the first frame's fragment

    with pytest.raises(MalformedDicomError):
        frames(header, [1])


_CREATOR = struct.pack("<HH", 0x0009, 0x0010) + b"LO"
_BULK = struct.pack("<HH", 0x0009, 0x1011) + b"OB\0\0"
_SEQUENCE = struct.pack("<HH", 0x0008, 0x1140) + b"SQ\0\0"
_IN_ITEM = struct.pack("<HH", 0x0008, 0x1155) + b"UI"
_PIXELS = struct.pack("<HH", 0x7FE0, 0x0010) + b"OB\0\0" + b"\xff" * 4


@pytest.mark.parametrize(
    "signature, skip, value",
    [
        (_BULK, 8, struct.pack("<I", 0xFFFFFFF0)),
        (_CREATOR, 6, struct.pack("<H", 0xFFF0)),
        (_SEQUENCE, 8, struct.pack("<I", 0x10)),
        (_SEQUENCE, 16, struct.pack("<I", 0x7FFFFFF0)),
        (_IN_ITEM, 6, struct.pack("<H", 0xFFF0)),
        (_PIXELS, 16, struct.pack("<I", 0x7FFFFFF0)),
    ],
    ids=["bulk-value", "short-value", "sequence-shorter-than-item", "item", "value-past-item", "basic-offset-table"],
)
def test_a_length_that_lies_is_refused_before_reading_it(signature, skip, value):
    ds = _referencing(_image(), 1)
    ds.add_new(0x00090010, "LO", "KAAPANA")
    ds.add_new(0x00091011, "OB", os.urandom(2000))
    data = _file(ds, JPEGBaseline8Bit, encapsulate([os.urandom(3 * _KIB)], has_bot=True), True)
    source = _Counting(_patch(data, signature, skip, value))

    with pytest.raises(MalformedDicomError):
        read_header(source)
    assert source.reads == [(128, len(data) - 128)]


def test_a_fragment_length_that_lies_refuses_the_frame():
    data = _file(_image(), JPEGBaseline8Bit, encapsulate(_FRAMES[:1], has_bot=False), True)
    source = _Counting(_patch(data, _PIXELS, 24, struct.pack("<I", 0x7FFFFFF0)))
    header = read_header(source)

    with pytest.raises(MalformedDicomError):
        frames(header, [1])
    assert len(source.reads) == 1


# Frames


@pytest.mark.parametrize("number_of_frames", [None, 3], ids=["single-frame", "multi-frame"])
@pytest.mark.parametrize("bits, samples", [(8, 1), (8, 3), (16, 1), (32, 1)])
def test_native_frames_are_the_bytes_pydicom_extracts(bits, samples, number_of_frames):
    ds = _image(5, 7, bits, samples, number_of_frames)
    count = number_of_frames or 1
    length = 5 * 7 * samples * bits // 8 * count
    header = read_header(BytesSource(_file(ds, pixels=os.urandom(length + length % 2))))
    numbers = list(range(count, 0, -1))

    answer = frames(header, numbers)

    assert _bodies(answer) == [
        bytes(get_decoder(ExplicitVRLittleEndian).as_buffer(ds, index=n - 1)[0]) for n in numbers
    ]
    assert (answer.media_type, answer.transfer_syntax) == ("application/octet-stream", ExplicitVRLittleEndian)
    assert {part.content_type for part in answer.parts} == {
        "application/octet-stream; transfer-syntax=1.2.840.10008.1.2.1"
    }


def test_implicit_vr_native_frames_are_sent_as_explicit_vr_little_endian():
    ds = _image(number_of_frames=2)
    header = read_header(BytesSource(_file(ds, ImplicitVRLittleEndian, pixels=os.urandom(64))))

    answer = frames(header, [2])

    assert header.transfer_syntax == ImplicitVRLittleEndian
    assert (answer.media_type, answer.transfer_syntax) == ("application/octet-stream", ExplicitVRLittleEndian)
    assert _bodies(answer) == [bytes(get_decoder(ImplicitVRLittleEndian).as_buffer(ds, index=1)[0])]


def _one_bit(rows: int, columns: int, pixels: list):
    """The header of a 1-bit image of the frames ``pixels``, each a list of 0 and 1, and its dataset."""
    ds = _image(rows, columns, 1, number_of_frames=len(pixels))
    ds.BitsStored, ds.HighBit = 1, 0
    packed = _pack(sum(pixels, []))
    return _file(ds, pixels=packed + bytes(len(packed) % 2)), ds


@pytest.mark.parametrize("seed", range(40))
def test_one_bit_frames_are_one_bitstream_from_the_first_bit(seed):
    rnd = random.Random(seed)
    rows, columns = rnd.randint(1, 13), rnd.randint(1, 13)
    pixels = [[rnd.getrandbits(1) for _ in range(rows * columns)] for _ in range(rnd.randint(1, 5))]
    header = read_header(BytesSource(_one_bit(rows, columns, pixels)[0]))
    numbers = [rnd.randint(1, len(pixels)) for _ in range(rnd.randint(1, 6))]

    assert _frames(header, numbers) == [_pack(sum((pixels[n - 1] for n in numbers), []))]


def test_byte_aligned_one_bit_frames_are_spans_of_the_file():
    pixels = [[random.getrandbits(1) for _ in range(64)] for _ in range(3)]
    data, ds = _one_bit(8, 8, pixels)

    (part,) = frames(read_header(BytesSource(data)), [3, 2]).parts

    pieces = list(part.pieces)

    assert pieces == [(len(data) - 24 + 16, 8), (len(data) - 24 + 8, 8)]
    decoder = get_decoder(ExplicitVRLittleEndian)
    expected = b"".join(bytes(decoder.as_buffer(ds, index=n)[0]) for n in (2, 1))
    assert b"".join(data[offset : offset + length] for offset, length in pieces) == expected


def test_one_bit_frames_are_shifted_one_bounded_window_at_a_time(monkeypatch):
    monkeypatch.setattr(dicom_file, "_CHUNK", 3)
    pixels = [[random.getrandbits(1) for _ in range(37 * 29)] for _ in range(3)]
    source = _Counting(_one_bit(37, 29, pixels)[0])
    answer = frames(read_header(source), [2, 3, 1])
    source.reads.clear()

    content_type, chunks = multipart(answer)

    assert MultipartDecoder(b"".join(chunks), content_type).parts[0].content == _pack(pixels[1] + pixels[2] + pixels[0])
    assert max(length for _, length in source.reads) <= 3


@pytest.mark.parametrize(
    "fragments_per_frame, has_bot",
    [(1, True), (2, True), (3, True), (1, False)],
    ids=["basic-offset-table", "two-fragments-per-frame", "three-fragments-per-frame", "scan"],
)
def test_encapsulated_frames_are_the_bytes_pydicom_extracts(fragments_per_frame, has_bot):
    pixels = encapsulate(_FRAMES, fragments_per_frame, has_bot)
    header = read_header(BytesSource(_file(_image(number_of_frames=5), JPEGBaseline8Bit, pixels, True)))
    numbers = [5, 1, 3, 3]

    answer = frames(header, numbers)

    assert _bodies(answer) == [get_frame(pixels, n - 1, number_of_frames=5) for n in numbers]
    assert [len(part.pieces) for part in answer.parts] == [fragments_per_frame] * 4
    assert (answer.media_type, answer.transfer_syntax) == ("image/jpeg", JPEGBaseline8Bit)
    assert answer.parts[0].content_type == "image/jpeg; transfer-syntax=1.2.840.10008.1.2.4.50"


def test_encapsulated_frames_are_located_by_the_extended_offset_table():
    pixels, offsets, lengths = encapsulate_extended(_FRAMES)
    ds = _image(number_of_frames=5)
    ds.ExtendedOffsetTable, ds.ExtendedOffsetTableLengths = offsets, lengths
    header = read_header(BytesSource(_file(ds, JPEGBaseline8Bit, pixels, True)))

    assert _frames(header, [4, 2]) == [get_frame(pixels, n, extended_offsets=(offsets, lengths)) for n in (3, 1)]


@pytest.mark.parametrize("has_bot", [False, True])
def test_a_single_frame_is_all_its_fragments(has_bot):
    pixels = encapsulate([os.urandom(300)], fragments_per_frame=3, has_bot=has_bot)
    header = read_header(BytesSource(_file(_image(), JPEGBaseline8Bit, pixels, True)))

    answer = frames(header, [1])

    assert _bodies(answer) == [get_frame(pixels, 0, number_of_frames=1)]
    assert len(answer.parts[0].pieces) == 3


def test_more_fragments_than_frames_without_an_offset_table_are_refused():
    pixels = encapsulate(_FRAMES[:2], fragments_per_frame=2, has_bot=False)
    header = read_header(BytesSource(_file(_image(number_of_frames=2), JPEGBaseline8Bit, pixels, True)))

    with pytest.raises(UnsupportedDicomError):
        frames(header, [1])


def test_a_video_is_one_stream_whatever_frames_are_asked_for():
    pixels = encapsulate([os.urandom(100), os.urandom(60)], fragments_per_frame=2, has_bot=False)
    header = read_header(BytesSource(_file(_image(number_of_frames=30), MPEG4HP41, pixels, True)))

    answer = frames(header, [1, 7])

    assert _bodies(answer) == [get_frame(pixels, 0, number_of_frames=1)]
    assert (answer.media_type, answer.transfer_syntax) == ("video/mp4", MPEG4HP41)


def test_an_extended_offset_table_pointing_past_the_file_is_refused():
    pixels, _, lengths = encapsulate_extended(_FRAMES[:2])
    offsets = struct.pack("<2Q", 0, 1 << 40)
    ds = _image(number_of_frames=2)
    ds.ExtendedOffsetTable, ds.ExtendedOffsetTableLengths = offsets, lengths
    header = read_header(BytesSource(_file(ds, JPEGBaseline8Bit, pixels, True)))

    assert _frames(header, [1]) == [get_frame(pixels, 0, extended_offsets=(offsets, lengths))]
    with pytest.raises(MalformedDicomError):
        frames(header, [2])


@pytest.mark.parametrize("number", [0, 4])
@pytest.mark.parametrize("encapsulated", [False, True])
def test_a_frame_out_of_range_is_not_found(encapsulated, number):
    pixels = encapsulate(_FRAMES[:3]) if encapsulated else bytes(4 * 4 * 2 * 3)
    syntax = JPEGBaseline8Bit if encapsulated else ExplicitVRLittleEndian
    header = read_header(BytesSource(_file(_image(number_of_frames=3), syntax, pixels, encapsulated)))

    with pytest.raises(NotFoundError, match=f"no frame {number}"):
        frames(header, [1, number])


@pytest.mark.parametrize(
    "syntax, media_type",
    [
        (JPEGBaseline8Bit, "image/jpeg"),
        (JPEGLSLossless, "image/jls"),
        (JPEG2000Lossless, "image/jp2"),
        (HTJ2KLossless, "image/jphc"),
        (RLELossless, "image/dicom-rle"),
        (_DEFLATED_FRAMES, "application/x-deflate"),
    ],
)
def test_encapsulated_frames_have_the_media_type_of_their_transfer_syntax(syntax, media_type):
    pixels = encapsulate(_FRAMES[:1])
    written = JPEGBaseline8Bit if syntax == _DEFLATED_FRAMES else syntax
    data = _file(_image(), written, pixels, True)
    data = _patch(data, written.encode(), 0, syntax.encode().ljust(len(written), b"\0"))

    answer = frames(read_header(BytesSource(data)), [1])

    assert (answer.media_type, answer.transfer_syntax) == (media_type, syntax)
    assert _bodies(answer) == [get_frame(pixels, 0, number_of_frames=1)]


@pytest.mark.parametrize("keyword, bits, vr", [("FloatPixelData", 32, "OF"), ("DoubleFloatPixelData", 64, "OD")])
def test_float_pixel_data_frames_are_served_as_native(keyword, bits, vr):
    ds = _image(3, 5, bits, number_of_frames=2)
    setattr(ds, keyword, os.urandom(3 * 5 * bits // 8 * 2))
    header = read_header(BytesSource(_file(ds)))

    answer = frames(header, [2, 1])

    length = 3 * 5 * bits // 8
    assert _bodies(answer) == [ds[keyword].value[length:], ds[keyword].value[:length]]
    assert answer.media_type == "application/octet-stream"
    assert metadata(header)[f"{ds[keyword].tag:08X}"] == {"vr": vr, "BulkDataURI": f"instances/{_SOP}"}


@pytest.mark.parametrize(
    "table",
    [_el(0x7FE0, 0x0001, "SQ", _item()), _el(0x7FE0, 0x0001, "UN", _item() + _SEQUENCE_END, _UNDEFINED)],
    ids=["sequence", "undefined-length-UN"],
)
def test_an_extended_offset_table_not_stored_as_a_value_is_ignored(table):
    pixels = encapsulate(_FRAMES[:2], has_bot=True)
    body = table + _el(0x7FE0, 0x0002, "OV", bytes(16))
    data = _crafted(body, _encapsulated(pixels), JPEGBaseline8Bit, 2)
    header = read_header(BytesSource(data))

    assert header.pixel_data.extended_offset_table is None
    assert _frames(header, [2]) == [get_frame(pixels, 1, number_of_frames=2)]


def test_asking_for_no_frame_is_not_found():
    header = read_header(BytesSource(_file(_image(), pixels=bytes(32))))

    with pytest.raises(NotFoundError):
        frames(header, [])


# Reads


def _large_encapsulated(has_bot: bool) -> _Counting:
    """Eight frames of 100 KiB, so that only the first fragment lies within the first read."""
    pixels = encapsulate([os.urandom(100 * _KIB) for _ in range(8)], has_bot=has_bot)
    return _Counting(_file(_image(512, 512, number_of_frames=8), JPEGBaseline8Bit, pixels, True))


def test_a_frame_located_by_an_offset_table_costs_one_small_read():
    source = _large_encapsulated(has_bot=True)
    header = read_header(source)
    source.reads.clear()

    answer = frames(header, [5])

    ((offset, length),) = answer.parts[0].pieces
    assert source.reads == [(offset - 8, 8)]
    assert source.data[offset : offset + length] == get_frame(dcmread(io.BytesIO(source.data)).PixelData, 4)


def test_the_scan_reads_each_item_header_beyond_the_first_read_once():
    source = _large_encapsulated(has_bot=False)
    header = read_header(source)
    source.reads.clear()
    window_end = header.window.start + len(header.window.data)
    item_headers = [header.pixel_data.first_fragment + n * (100 * _KIB + 8) for n in range(9)]  # the last delimits

    answer = frames(header, [2])

    assert source.reads == [(offset, 8) for offset in item_headers if offset + 8 > window_end]
    assert len(source.reads) == 8
    assert _bodies(answer) == [get_frame(dcmread(io.BytesIO(source.data)).PixelData, 1, number_of_frames=8)]


def test_an_answer_reads_nothing_before_it_is_sent():
    source = _large_encapsulated(has_bot=True)
    answer = frames(read_header(source), [1, 2])
    source.reads.clear()

    content_type, chunks = multipart(answer)
    assert source.reads == []
    body = b"".join(chunks)

    assert [length for _, length in source.reads] == [100 * _KIB, 100 * _KIB]
    pixels = dcmread(io.BytesIO(source.data)).PixelData
    assert [part.content for part in MultipartDecoder(body, content_type).parts] == [
        get_frame(pixels, n, number_of_frames=8) for n in (0, 1)
    ]


def test_a_frame_asked_for_repeatedly_is_located_once():
    source = _large_encapsulated(has_bot=True)
    header = read_header(source)
    source.reads.clear()

    answer = frames(header, [8] * 1600)

    assert [length for _, length in source.reads] == [8, 8]  # its item header and the sequence delimiter
    assert len(answer.parts) == 1600


def test_the_stored_media_type_is_known_from_the_header_alone():
    source = _large_encapsulated(has_bot=False)
    header = read_header(source)
    source.reads.clear()

    assert stored_media_type(header) == ("image/jpeg", JPEGBaseline8Bit)
    assert stored_media_type(header, instance=True) == ("application/dicom", JPEGBaseline8Bit)
    with pytest.raises(NotAcceptableError):
        negotiate('multipart/related; type="image/jls"', *stored_media_type(header))
    assert source.reads == []
    native = read_header(BytesSource(_file(_image(), ImplicitVRLittleEndian, pixels=bytes(32))))
    assert stored_media_type(native) == ("application/octet-stream", ExplicitVRLittleEndian)
    with pytest.raises(NotFoundError):
        stored_media_type(read_header(BytesSource(_crafted(pixels=b""))))


# Accept


@pytest.mark.parametrize(
    "accept",
    [
        None,
        "*/*",
        'multipart/related; type="image/jpeg"',
        "multipart/related; type=image/*",
        'multipart/related; type="*/*"',
        'multipart/related; type="image/jpeg"; transfer-syntax=*',
        'multipart/related; type="image/jpeg"; transfer-syntax=1.2.840.10008.1.2.4.50',
        'application/json, MULTIPART/Related; Type="IMAGE/JPEG"; q=0.5',
        "multipart/related; type=application/octet-stream; transfer-syntax=*",  # what image loaders send
        'multipart/related; type="application/dicom"; transfer-syntax="*"',
        "*/*; q=0, multipart/related; transfer-syntax=*",
    ],
)
def test_an_accept_that_admits_the_stored_frames_is_acceptable(accept):
    negotiate(accept, "image/jpeg", JPEGBaseline8Bit)


@pytest.mark.parametrize(
    "accept",
    [
        "multipart/related",
        'multipart/related; type="application/octet-stream"',
        'multipart/related; type="image/jpeg"; transfer-syntax=1.2.840.10008.1.2.4.70',
        'multipart/related; type="image/jls"',
        "image/jpeg",
        "application/dicom",
        "",
        "*/*;q=0",
        "*/*; q=0.000",
        'multipart/related; type="image/jpeg"; q=0, image/png',
    ],
)
def test_an_accept_that_asks_for_transcoding_is_not_acceptable(accept):
    with pytest.raises(NotAcceptableError):
        negotiate(accept, "image/jpeg", JPEGBaseline8Bit)


_OCTET = "application/octet-stream"
_DICOM = "application/dicom"
_AS_EXPLICIT = 'multipart/related; type="application/dicom"; transfer-syntax=1.2.840.10008.1.2.1'


@pytest.mark.parametrize(
    "accept, media_type, syntax, acceptable",
    [
        ("multipart/related", _OCTET, ExplicitVRLittleEndian, True),
        ("multipart/related; transfer-syntax=1.2.840.10008.1.2.1", _OCTET, ExplicitVRLittleEndian, True),
        ("multipart/related", _DICOM, ImplicitVRLittleEndian, True),
        ('multipart/related; type="application/dicom"; transfer-syntax=*', _DICOM, ImplicitVRLittleEndian, True),
        (_AS_EXPLICIT, _DICOM, ImplicitVRLittleEndian, False),
        (_AS_EXPLICIT, _DICOM, None, False),
        ('multipart/related; type="application/octet-stream"', _DICOM, ExplicitVRLittleEndian, False),
    ],
    ids=[
        "frames-by-default",
        "native-frames-of-any-vr",
        "instance-by-default",
        "instance-any-syntax",
        "instance-other-syntax",
        "series-of-mixed-syntaxes",
        "instance-as-bulk-data",
    ],
)
def test_without_type_the_default_of_the_resource_applies(accept, media_type, syntax, acceptable):
    if acceptable:
        negotiate(accept, media_type, syntax)
    else:
        with pytest.raises(NotAcceptableError):
            negotiate(accept, media_type, syntax)


# Bulk data and multipart


def _with_icons(encapsulated: bool = False) -> Dataset:
    ds = _image()
    ds.IconImageSequence = [_image(8, 8, 8), _image(8, 8, 8)]
    for item in ds.IconImageSequence:
        del item.SOPInstanceUID, item.SOPClassUID, item.Modality, item.InstanceNumber
        item.PixelData = encapsulate([os.urandom(2000)]) if encapsulated else os.urandom(2000)
        item["PixelData"].VR = "OB"
        item["PixelData"].is_undefined_length = encapsulated
    return ds


@pytest.mark.parametrize("syntax", [ExplicitVRLittleEndian, ImplicitVRLittleEndian])
def test_bulk_data_in_a_sequence_item_has_a_path_through_the_item(syntax):
    ds = _with_icons()
    header = read_header(BytesSource(_file(ds, syntax, pixels=bytes(32))))

    icons = metadata(header)["00880200"]["Value"]

    assert [icon["7FE00010"]["BulkDataURI"] for icon in icons] == [
        f"instances/{_SOP}/bulkdata/00880200/{n}/7FE00010" for n in range(2)
    ]
    assert _bodies(bulkdata(header, "00880200/1/7fe00010")) == [ds.IconImageSequence[1].PixelData]
    for missing in ("00880200/2/7FE00010", "7FE00010"):
        with pytest.raises(NotFoundError):
            bulkdata(header, missing)


def test_small_pixel_data_of_an_implicit_vr_item_has_the_vr_pydicom_gives_it():
    ds = _image()
    ds.IconImageSequence = [_image(8, 8, 8)]
    ds.IconImageSequence[0].PixelData = os.urandom(64)
    data = _file(ds, ImplicitVRLittleEndian, pixels=bytes(32))

    icon = metadata(read_header(BytesSource(data)))["00880200"]["Value"][0]["7FE00010"]

    assert icon == dcmread(io.BytesIO(data)).IconImageSequence[0]["PixelData"].to_json_dict(None, 0)
    assert icon["vr"] == "OW"


def test_encapsulated_pixel_data_in_a_sequence_item_is_bulk_data_as_pydicom_reads_it():
    data = _file(_with_icons(encapsulated=True), JPEGBaseline8Bit, encapsulate(_FRAMES[:1]), True)
    header = read_header(BytesSource(data))

    answer = bulkdata(header, "00880200/0/7FE00010")

    assert _bodies(answer) == [dcmread(io.BytesIO(data)).IconImageSequence[0].PixelData]
    assert (answer.media_type, answer.transfer_syntax) == (_OCTET, ExplicitVRLittleEndian)
    assert header.pixel_data.length is None


def test_multipart_streams_each_part_in_its_content_type():
    first, second = _file(_image(), pixels=bytes(32)), _file(_image(), ImplicitVRLittleEndian, pixels=bytes(32))
    parts = [instance_part(BytesSource(first), ExplicitVRLittleEndian), instance_part(BytesSource(second))]

    content_type, chunks = multipart(Answer(_DICOM, None, parts))

    assert re.fullmatch(r'multipart/related; type="application/dicom"; boundary=[0-9a-f]{32}', content_type)
    decoded = MultipartDecoder(b"".join(chunks), content_type).parts
    assert [part.content for part in decoded] == [first, second]
    assert [part.headers[b"Content-Type"] for part in decoded] == [
        b"application/dicom; transfer-syntax=1.2.840.10008.1.2.1",
        b"application/dicom",
    ]


def test_multipart_reads_a_long_range_in_chunks(monkeypatch):
    monkeypatch.setattr(dicom_file, "_CHUNK", 1000)
    source = _Counting(os.urandom(2500))

    content_type, chunks = multipart(Answer(_OCTET, ExplicitVRLittleEndian, [instance_part(source)]))

    assert "; transfer-syntax=1.2.840.10008.1.2.1; boundary=" in content_type
    assert MultipartDecoder(b"".join(chunks), content_type).parts[0].content == source.data
    assert source.reads == [(0, 1000), (1000, 1000), (2000, 500)]


# Metadata


def _rich() -> Dataset:
    ds = _image(number_of_frames=2)
    ds.SpecificCharacterSet = "ISO_IR 100"
    ds.PatientName = "Müller^Jörg"
    ds.StudyDate = "20260101"
    ds.ImageType = ["ORIGINAL", "PRIMARY"]
    ds.PixelSpacing = [0.5, 0.25]
    ds.FrameIncrementPointer = 0x00181063
    ds.add_new(0x00090010, "LO", "KAAPANA")
    ds.add_new(0x00091011, "OB", os.urandom(16))
    ds.add_new(0x00091012, "OB", os.urandom(4 * _KIB))
    ds.RequestAttributesSequence = [Dataset(), Dataset()]
    ds.RequestAttributesSequence[0].ScheduledProcedureStepID = "S1"
    ds.RequestAttributesSequence[1].RequestedProcedureID = "P1"
    ds.RequestAttributesSequence[1].add_new(0x00090010, "LO", "KAAPANA")
    ds.RequestAttributesSequence[1].add_new(0x00091011, "OB", os.urandom(4 * _KIB))
    return ds


def _bulk_uris(json: dict, found: list) -> dict:
    """``json`` with each BulkDataURI collected into ``found`` and replaced by ``"bulk"``."""
    for attribute in json.values():
        if "BulkDataURI" in attribute:
            found.append(attribute["BulkDataURI"])
            attribute["BulkDataURI"] = "bulk"
        for item in attribute.get("Value", []) if attribute["vr"] == "SQ" else []:
            _bulk_uris(item, found)
    return json


def test_metadata_is_what_pydicom_gives_with_bulk_values_by_uri_relative_to_the_dicom_root():
    data = _file(_rich(), pixels=os.urandom(64))
    # pydicom's threshold counts base64: 1366 sends values above 1023 bytes by URI, this module those above 1024.
    expected = dcmread(io.BytesIO(data)).to_json_dict(1366, lambda element: "bulk")
    expected["7FE00010"] = {"vr": "OW", "BulkDataURI": "bulk"}
    expected["00083002"] = {"vr": "UI", "Value": [ExplicitVRLittleEndian]}  # the transfer syntax it is stored in
    found: list = []

    json = _bulk_uris(metadata(read_header(BytesSource(data))), found)

    assert json == expected
    assert found == [
        f"instances/{_SOP}/bulkdata/00091012",
        f"instances/{_SOP}/bulkdata/00400275/1/00091011",
        f"instances/{_SOP}",  # the pixel data, as the PACS gives it
    ]
    for uri in found[:2]:
        sop_uid, path = re.fullmatch(r"instances/([^/]+)/bulkdata/(.+)", uri).groups()
        assert re.fullmatch(SOP_UID_PATTERN, sop_uid) and re.fullmatch(BULKDATA_PATH_PATTERN, path)


@pytest.mark.parametrize("length, inline", [(1024, True), (1025, False)])
def test_binary_values_of_more_than_1024_bytes_are_given_by_uri(length, inline):
    ds = _image()
    ds.add_new(0x00090010, "LO", "KAAPANA")
    ds.add_new(0x00091011, "OB", os.urandom(length))
    data = _file(ds, pixels=bytes(32))

    json = metadata(read_header(BytesSource(data)))["00091011"]

    if inline:
        assert json == dcmread(io.BytesIO(data))[0x00091011].to_json_dict(None, 0)
    else:
        assert json == {"vr": "OB", "BulkDataURI": f"instances/{_SOP}/bulkdata/00091011"}


@pytest.mark.parametrize(
    "element, key, vr",
    [
        (_el(0x0020, 0x0013, "IS", b"abc "), "00200013", "IS"),
        (_el(0x0028, 0x0030, "DS", b"1,5 "), "00280030", "DS"),
        (_el(0x0028, 0x0106, "US", b"\1\0\0 "[:3]), "00280106", "US"),
    ],
    ids=["IS", "DS", "US-of-odd-length"],
)
def test_a_value_pydicom_cannot_convert_is_given_without_value(element, key, vr):
    header = read_header(BytesSource(_crafted(element)))

    assert metadata(header)[key] == {"vr": vr}
    assert key not in search_entry(header)
    assert search_entry(header)["00080018"] == {"vr": "UI", "Value": [_SOP]}


@pytest.mark.parametrize(
    "vr, value",
    [
        *(("FD", struct.pack("<2d", 1.0, number)) for number in (math.nan, math.inf, -math.inf)),
        *(("FL", struct.pack("<f", number)) for number in (math.nan, math.inf, -math.inf)),
        *(("DS", text) for text in (b"NaN ", b"inf ", b"-inf")),
    ],
)
def test_a_number_json_cannot_hold_is_given_without_value(vr, value):
    header = read_header(BytesSource(_crafted(_el(0x0018, 0x9087, vr, value))))  # Diffusion b-value

    assert metadata(header)["00189087"] == {"vr": vr}


def test_an_empty_sequence_has_no_value_as_the_pacs_gives_it():
    ds = _image()
    ds.ReferencedImageSequence = []

    assert metadata(read_header(BytesSource(_file(ds, pixels=bytes(32)))))["00081140"] == {"vr": "SQ"}


@pytest.mark.parametrize("sop_uid", ["1.2/../3", "1." + "2" * 63], ids=["path", "longer-than-64"])
def test_metadata_of_a_file_without_a_valid_sop_instance_uid_is_refused(sop_uid):
    ds = _image()
    ds.SOPInstanceUID = sop_uid

    with pytest.raises(MalformedDicomError):
        metadata(read_header(BytesSource(_file(ds, pixels=bytes(32)))))


def test_a_search_entry_has_the_instance_attributes_and_its_retrieve_url():
    header = read_header(BytesSource(_file(_rich(), pixels=os.urandom(64))))

    assert search_entry(header) == {
        "00080016": {"vr": "UI", "Value": ["1.2.840.10008.5.1.4.1.1.2"]},
        "00080018": {"vr": "UI", "Value": [_SOP]},
        "00081190": {"vr": "UR", "Value": [f"instances/{_SOP}"]},
        "00083002": {"vr": "UI", "Value": [ExplicitVRLittleEndian]},
        "00200013": {"vr": "IS", "Value": [7]},
        "00280008": {"vr": "IS", "Value": [2]},
        "00280010": {"vr": "US", "Value": [4]},
        "00280011": {"vr": "US", "Value": [4]},
        "00280100": {"vr": "US", "Value": [16]},
    }


# Header reads for frames


def _functional_groups(items: int, undefined: bool) -> bytes:
    """Per-frame functional groups of ``items`` items of 25 elements each, of defined or undefined lengths."""
    body = _el(0x0009, 0x0010, "LO", b"KAAPANA ") + b"".join(_el(0x0009, 0x1000 + n, "LO", b"x ") for n in range(24))
    if not undefined:
        return _el(0x5200, 0x9230, "SQ", _item(body) * items)
    item = _item(length=_UNDEFINED) + body + struct.pack("<HHI", 0xFFFE, 0xE00D, 0)
    return _el(0x5200, 0x9230, "SQ", item * items + _SEQUENCE_END, length=_UNDEFINED)


def _built(monkeypatch) -> collections.Counter:
    """The datasets and elements ``dicom_file`` builds from now on, by type."""
    built: collections.Counter = collections.Counter()
    for name in ("Dataset", "DataElement", "RawDataElement"):
        make = getattr(dicom_file, name)
        monkeypatch.setattr(
            dicom_file, name, lambda *args, make=make, name=name, **kw: built.update([name]) or make(*args, **kw)
        )
    return built


@pytest.mark.parametrize("undefined", [False, True], ids=["defined-length", "undefined-length"])
def test_a_header_read_for_frames_builds_as_few_objects_however_long_its_sequences(monkeypatch, undefined):
    built, counts = _built(monkeypatch), []
    for items in (100, 4000):  # up to 100,000 elements
        built.clear()
        header = read_header(BytesSource(_crafted(_functional_groups(items, undefined))), sequences=False)
        counts.append(sum(built.values()))
        assert _frames(header, [1]) == [bytes(16)]

    assert counts[0] == counts[1] < 20


@pytest.mark.parametrize("seed", ["rich", "implicit", "icons", "extended", "one-bit"])
def test_a_header_read_for_frames_answers_as_the_full_read_for_frames(seed):
    data = _seeds()[seed]
    full, for_frames = read_header(BytesSource(data)), read_header(BytesSource(data), sequences=False)

    def outcome(answer, header):
        try:
            return answer(header)
        except dicom_file.DicomFileError as exc:
            return type(exc), str(exc)

    for answer in (stored_media_type, lambda h: stored_media_type(h, True), lambda h: _frames(h, [1]), search_entry):
        assert outcome(answer, for_frames) == outcome(answer, full)


# Large headers


class _Permit:
    """The large-header permit, recording how often it was taken and how many held it at once."""

    def __init__(self) -> None:
        self.semaphore, self.taken, self.holding, self.most = threading.BoundedSemaphore(1), 0, 0, 0

    def acquire(self, timeout=None) -> bool:
        if not self.semaphore.acquire(timeout=timeout):
            return False
        self.taken, self.holding = self.taken + 1, self.holding + 1
        self.most = max(self.most, self.holding)
        return True

    def release(self) -> None:
        self.holding -= 1
        self.semaphore.release()


@pytest.fixture
def permit(monkeypatch) -> _Permit:
    monkeypatch.setattr(dicom_file, "_LARGE_HEADER", 100)
    monkeypatch.setattr(dicom_file, "_LARGE_PARSES", _Permit())
    return dicom_file._LARGE_PARSES


def _large(items: int) -> bytes:
    return _crafted(_el(0x0008, 0x1140, "SQ", _item() * items))


def test_only_a_header_past_the_threshold_takes_the_permit(permit):
    read_header(BytesSource(_large(80)))
    assert permit.taken == 0

    read_header(BytesSource(_large(200)))
    assert (permit.taken, permit.holding) == (1, 0)


class _GoneAfterFirstRead(BytesSource):
    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.reads = 0

    def read(self, offset: int, length: int) -> bytes:
        self.reads += 1
        if self.reads > 1:
            raise ConnectionError("the store went away")
        return super().read(offset, length)


@pytest.mark.parametrize(
    "source, error",
    [
        (BytesSource(_large(200)[:-30]), MalformedDicomError),
        (BytesSource(_large(200)), UnsupportedDicomError),  # past the element cap set below
        (_GoneAfterFirstRead(_large(10_000)), ConnectionError),  # beyond the first read
    ],
    ids=["malformed", "beyond-the-bounds", "store-failure"],
)
def test_the_permit_is_given_back_whatever_ends_a_large_header(monkeypatch, permit, source, error):
    monkeypatch.setattr(dicom_file, "_MAX_ELEMENTS", 150 if error is UnsupportedDicomError else 500_000)

    with pytest.raises(error):
        read_header(source)

    assert (permit.taken, permit.holding) == (1, 0)


def test_a_large_header_that_gets_no_permit_in_time_is_refused_as_busy(monkeypatch, permit):
    monkeypatch.setattr(dicom_file, "LARGE_WAIT_SECONDS", 0.05)
    permit.acquire()

    with pytest.raises(dicom_file.ReaderBusy):
        read_header(BytesSource(_large(200)))

    permit.release()
    assert (permit.taken, permit.holding) == (1, 0)
    read_header(BytesSource(_large(200)))


def test_two_large_headers_are_never_read_at_once(permit):
    class _Slow(BytesSource):
        def read(self, offset: int, length: int) -> bytes:
            time.sleep(0.05)
            return super().read(offset, length)

    readers = [threading.Thread(target=read_header, args=(_Slow(_large(10_000)),)) for _ in range(3)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join()

    assert (permit.taken, permit.most, permit.holding) == (3, 1, 0)


# Hostile files


@pytest.mark.parametrize(
    "body",
    [
        _el(0x0008, 0x1140, "SQ", _item() * 1000),
        b"".join(_el(0x0009, 0x1000 + n, "LO") for n in range(1000)),
        _el(0x0008, 0x1140, "SQ", _item(_el(0x0008, 0x1140, "SQ", _item())) * 400),
    ],
    ids=["items", "elements", "nested-items"],
)
def test_a_header_of_more_elements_and_items_than_the_cap_is_refused(monkeypatch, body):
    monkeypatch.setattr(dicom_file, "_MAX_ELEMENTS", 1000)
    read_header(BytesSource(_crafted(_el(0x0008, 0x1140, "SQ", _item() * 900))))

    with pytest.raises(UnsupportedDicomError, match="more than 1000 elements and items"):
        read_header(_Counting(_crafted(body), max_reads=1))


def _nested(levels: int) -> bytes:
    sequence = b""
    for _ in range(levels):
        sequence = _el(0x0008, 0x1140, "SQ", _item(sequence))
    return sequence


def test_sequences_nested_as_deep_as_the_cap_are_read():
    header = read_header(BytesSource(_crafted(_nested(64))))

    json = metadata(header)["00081140"]
    for _ in range(63):
        json = json["Value"][0]["00081140"]
    assert json == {"vr": "SQ", "Value": [{}]}


@pytest.mark.parametrize("levels", [65, 2000])
def test_sequences_nested_deeper_than_the_cap_are_refused(levels):
    with pytest.raises(UnsupportedDicomError, match="nest deeper than 64 levels"):
        read_header(BytesSource(_crafted(_nested(levels))))


_MANY = 10_001  # empty fragments, one more than a walk visits


@pytest.mark.parametrize(
    "syntax, number_of_frames, items",
    [
        (JPEGBaseline8Bit, 1, _item() + _item() * _MANY),
        (MPEG4HP41, 30, _item() + _item() * _MANY),
        (JPEGBaseline8Bit, 2, _item(struct.pack("<II", 0, 8 * _MANY)) + _item() * _MANY + _item(b"\xff\xd9")),
    ],
    ids=["no-offset-table", "video", "basic-offset-table-pointing-far"],
)
def test_more_fragments_to_walk_than_the_cap_are_refused_after_few_reads(syntax, number_of_frames, items):
    source = _Counting(_crafted(pixels=_encapsulated(items), syntax=syntax, number_of_frames=number_of_frames))
    header = read_header(source)
    source.reads.clear()

    with pytest.raises(UnsupportedDicomError, match="no usable offset table"):
        frames(header, [1])
    assert len(source.reads) <= 8
    assert sum(length for _, length in source.reads) <= 8 * (8 + 4 * _KIB)


def test_the_fragment_cap_holds_for_a_whole_request():
    frame_offsets = struct.pack("<3I", 0, 8 * 4000, 2 * 8 * 4000)
    items = _item(frame_offsets) + _item() * (3 * 4000)
    source = _Counting(_crafted(pixels=_encapsulated(items), syntax=JPEGBaseline8Bit, number_of_frames=3))
    header = read_header(source)
    for number in (1, 2, 3):
        assert len(frames(header, [number]).parts[0].pieces) == 4000
    source.reads.clear()

    with pytest.raises(UnsupportedDicomError, match="no usable offset table"):
        frames(header, [1, 2, 3])
    assert len(source.reads) <= 3 + 10_000 * 8 // (4 * _KIB) + 1  # all headers up to the cap, 4 KiB at a time


def test_densely_packed_fragments_up_to_the_cap_are_walked_and_sent_in_few_reads():
    source = _Counting(_crafted(pixels=_encapsulated(_item() + _item(b"\1\2") * 10_000), syntax=JPEGBaseline8Bit))
    header = read_header(source)
    source.reads.clear()

    answer = frames(header, [1])
    assert len(source.reads) <= 10
    content_type, chunks = multipart(answer)
    body = b"".join(chunks)

    assert MultipartDecoder(body, content_type).parts[0].content == b"\1\2" * 10_000
    assert len(source.reads) <= 40


def _with_charset() -> bytes:
    ds = _image()
    ds.SpecificCharacterSet = "ISO_IR 100"
    return _file(ds, pixels=bytes(32))


@pytest.mark.parametrize(
    "old, new, use",
    [
        (b"\x08\x00\x05\x00CS", b"\x08\x00\x05\x00US", read_header),
        (b"\x08\x00\x05\x00CS", b"\x08\x00\x05\x00AT", read_header),
        (b"\x02\x00\x10\x00UI", b"\x02\x00\x10\x00FD", read_header),
        (b"\x08\x00\x18\x00UI", b"\x08\x00\x18\x00FD", lambda source: metadata(read_header(source))),
        (b"\x28\x00\x04\x00CS", b"\x28\x00\x04\x00FD", lambda source: frames(read_header(source), [1])),
    ],
    ids=["charset-US", "charset-AT", "transfer-syntax-FD", "sop-instance-uid-FD", "photometric-FD"],
)
def test_a_value_the_reader_needs_that_pydicom_cannot_convert_is_malformed(old, new, use):
    data = _with_charset()
    assert data.count(old) == 1

    with pytest.raises(MalformedDicomError):
        use(_Counting(data.replace(old, new), max_reads=2))


def _seeds() -> dict:
    pixels, offsets, lengths = encapsulate_extended(_FRAMES[:3])
    extended = _image(number_of_frames=3)
    extended.ExtendedOffsetTable, extended.ExtendedOffsetTableLengths = offsets, lengths
    return {
        "rich": _file(_rich(), pixels=os.urandom(64)),
        "implicit": _file(_rich(), ImplicitVRLittleEndian, pixels=os.urandom(64)),
        "icons": _file(_with_icons(True), JPEGBaseline8Bit, encapsulate(_FRAMES[:2], 2, True), True),
        "extended": _file(extended, JPEGBaseline8Bit, pixels, True),
        "one-bit": _one_bit(5, 5, [[1, 0] * 12 + [1]] * 3)[0],
    }


def _every_read(data: bytes) -> None:
    """Each read a route makes of ``data``, as far as it gets; only the module's errors may stop one."""
    try:
        for_frames = read_header(_Counting(data, max_reads=200, max_bytes=8 * len(data)), sequences=False)
        b"".join(multipart(frames(for_frames, [1, 2]))[1])
    except dicom_file.DicomFileError:
        pass
    source = _Counting(data, max_reads=200, max_bytes=8 * len(data))
    try:
        header = read_header(source)
    except dicom_file.DicomFileError:
        return
    for read in (
        lambda: metadata(header),
        lambda: search_entry(header),
        lambda: [b"".join(multipart(bulkdata(header, path))[1]) for path in header.bulk],
        lambda: b"".join(multipart(frames(header, [1, 2]))[1]),
    ):
        try:
            read()
        except dicom_file.DicomFileError:
            pass


@pytest.mark.parametrize("seed", ["rich", "implicit", "icons", "extended", "one-bit"])
def test_a_damaged_file_gives_an_answer_or_a_typed_error_within_bounded_reads(seed):
    data, rnd = _seeds()[seed], random.Random(seed)
    for cut in range(0, len(data), 11):
        _every_read(data[:cut])
    lies = (0, 1, 0xFFFFFFFF, 0x7FFFFFFF, 0xFFFFFFF0, len(data), 0xFFFEE000, 0xFFFEE0DD)
    for _ in range(300):
        damaged = bytearray(data)
        for _ in range(rnd.randint(1, 4)):
            at = rnd.randrange(128, len(data) - 4)
            if rnd.random() < 0.5:
                damaged[at] = rnd.randrange(256)
            else:
                damaged[at : at + 4] = struct.pack("<I", rnd.choice(lies))
        _every_read(bytes(damaged))
