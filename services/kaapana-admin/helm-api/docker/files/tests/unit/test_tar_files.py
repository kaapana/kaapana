import errno
import io
import tarfile

import pytest
from app.utils.tar_files import InvalidTarFileError, unpack_tar_gz

LIMITS = {"max_file_bytes": 1024 * 1024, "max_unpacked_bytes": 1024 * 1024, "max_entries": 10}


def pack(*entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for entry, file_bytes in entries:
            tar.addfile(entry, io.BytesIO(file_bytes) if file_bytes is not None else None)
    return buffer.getvalue()


def file_entry(name, file_bytes=b""):
    entry = tarfile.TarInfo(name)
    entry.size = len(file_bytes)
    return entry, file_bytes


def folder_entry(name):
    entry = tarfile.TarInfo(name)
    entry.type = tarfile.DIRTYPE
    return entry, None


def link_entry(name, link_type):
    entry = tarfile.TarInfo(name)
    entry.type = link_type
    entry.linkname = "target"
    return entry, None


def unpack_error(file_bytes, tmp_path, **limits):
    with pytest.raises(InvalidTarFileError) as error:
        unpack_tar_gz(file_bytes, tmp_path, **{**LIMITS, **limits})
    return str(error.value)


def test_files_and_folders_are_unpacked(tmp_path):
    unpack_tar_gz(pack(folder_entry("chart"), file_entry("chart/values.yaml", b"a: 1\n")), tmp_path, **LIMITS)

    assert (tmp_path / "chart/values.yaml").read_bytes() == b"a: 1\n"


def test_a_file_larger_than_the_limit_is_refused(tmp_path):
    file_bytes = b"\0" * (1024 * 1024 + 1)

    assert unpack_error(file_bytes, tmp_path, max_file_bytes=1024 * 1024) == "The file is larger than 1 MiB."


def test_a_file_that_unpacks_larger_than_the_limit_is_refused(tmp_path):
    file_bytes = pack(file_entry("big", b"\0" * 1024 * 1024))

    assert unpack_error(file_bytes, tmp_path, max_unpacked_bytes=1024 * 1024) == (
        "The file unpacks to more than 1 MiB."
    )


def test_a_file_with_too_many_entries_is_refused(tmp_path):
    file_bytes = pack(*(file_entry(f"file-{number}") for number in range(4)))

    assert unpack_error(file_bytes, tmp_path, max_entries=3) == "The file holds more than 3 entries."


def test_a_file_that_is_no_gzip_is_refused(tmp_path):
    assert unpack_error(b"no gzip", tmp_path).startswith("The file is not a readable tar.gz file")


@pytest.mark.parametrize("link_type", [tarfile.SYMTYPE, tarfile.LNKTYPE])
def test_links_are_refused(tmp_path, link_type):
    assert unpack_error(pack(link_entry("chart", link_type)), tmp_path) == (
        "The file holds the link 'chart', and links are not allowed."
    )


def test_a_special_file_is_refused(tmp_path):
    entry = tarfile.TarInfo("pipe")
    entry.type = tarfile.FIFOTYPE

    assert unpack_error(pack((entry, None)), tmp_path) == "The file holds 'pipe', which is neither a file nor a folder."


def test_a_path_that_leads_out_of_the_file_is_refused(tmp_path):
    assert unpack_error(pack(file_entry("../escape", b"x")), tmp_path) == (
        "The file holds the path '../escape', which leads out of it."
    )
    assert not (tmp_path.parent / "escape").exists()


@pytest.mark.parametrize(
    "entries",
    [
        [file_entry("chart"), file_entry("chart/values.yaml")],
        [file_entry("chart/values.yaml"), file_entry("chart")],
        [file_entry("chart"), folder_entry("chart")],
        [file_entry("n" * 300)],
    ],
)
def test_a_path_that_cannot_be_created_is_refused(tmp_path, entries):
    error = unpack_error(pack(*entries), tmp_path)

    assert "which cannot be created" in error
    assert str(tmp_path) not in error


def test_a_path_with_a_nul_character_is_refused(tmp_path):
    entry = tarfile.TarInfo("chart")
    entry.pax_headers = {"path": "chart\0"}

    assert unpack_error(pack((entry, None)), tmp_path).startswith("The file is not a readable tar.gz file")


def test_a_full_disk_is_not_a_mistake_in_the_file(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(tarfile.TarFile, "extractall", fail)

    with pytest.raises(OSError, match="No space left on device"):
        unpack_tar_gz(pack(file_entry("chart")), tmp_path, **LIMITS)
