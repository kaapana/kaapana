import io
import os
import tarfile

import pytest
from remote_compute_contract.archive import (
    UnsafeArchive,
    describe_archive,
    iter_tar_chunks,
    open_regular_file,
    pack_directory,
    safe_extract,
    sha256_of_file,
)


def _tar_with(member: tarfile.TarInfo, data: bytes = b"") -> io.BytesIO:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        tar.addfile(member, io.BytesIO(data) if data else None)
    buffer.seek(0)
    return buffer


def test_pack_and_extract_roundtrip(tmp_path):
    source = tmp_path / "source"
    (source / "nested").mkdir(parents=True)
    (source / "a.txt").write_text("alpha")
    (source / "nested" / "b.bin").write_bytes(b"\x00\x01")
    (source / "empty").mkdir()

    packed = pack_directory(source, workdir=tmp_path)
    try:
        assert packed.file_count == 2
        assert packed.sha256 == sha256_of_file(packed.path)
        assert packed.size_bytes == packed.path.stat().st_size
        extracted = safe_extract(packed.path, tmp_path / "target")
    finally:
        packed.cleanup()

    assert sorted(extracted) == ["a.txt", "nested/b.bin"]
    assert (tmp_path / "target" / "a.txt").read_text() == "alpha"
    assert (tmp_path / "target" / "nested" / "b.bin").read_bytes() == b"\x00\x01"
    assert (tmp_path / "target" / "empty").is_dir()
    assert not packed.path.exists()


def test_pack_is_deterministic_in_member_order(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    for name in ("c", "a", "b"):
        (source / name).write_text(name)
    packed = pack_directory(source, workdir=tmp_path)
    try:
        with tarfile.open(packed.path) as tar:
            assert tar.getnames() == ["a", "b", "c"]
    finally:
        packed.cleanup()


def test_pack_refuses_symlinks(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "target.txt").write_text("x")
    os.symlink(source / "target.txt", source / "link")
    with pytest.raises(UnsafeArchive, match="symlink"):
        pack_directory(source, workdir=tmp_path)
    assert list(tmp_path.glob("*.tar")) == []


def test_file_swapped_for_a_symlink_after_the_check_is_not_followed(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    victim = source / "a.txt"
    victim.write_text("alpha")
    (tmp_path / "secret.txt").write_text("secret")
    real_open = os.open

    def swap_then_open(path, flags, *args, **kwargs):
        if path == victim and not victim.is_symlink():
            victim.unlink()
            victim.symlink_to(tmp_path / "secret.txt")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_then_open)
    with pytest.raises(UnsafeArchive, match="symlink"):
        pack_directory(source, workdir=tmp_path)
    assert list(tmp_path.glob("*.tar")) == []


@pytest.mark.parametrize("swap", ["symlink", "file"])
def test_streamed_tar_refuses_a_file_swapped_after_the_check(tmp_path, swap):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.txt").write_text("alpha")
    (tmp_path / "secret.txt").write_text("secret")
    chunks = iter_tar_chunks(source)
    if swap == "symlink":
        (source / "a.txt").unlink()
        (source / "a.txt").symlink_to(tmp_path / "secret.txt")
    else:
        os.replace(tmp_path / "secret.txt", source / "a.txt")
    with pytest.raises(UnsafeArchive, match="symlink" if swap == "symlink" else "replaced"):
        list(chunks)


def test_open_regular_file_checks_the_earlier_lstat(tmp_path):
    (tmp_path / "a.txt").write_text("alpha")
    (tmp_path / "b.txt").write_text("beta")
    with open_regular_file(tmp_path / "a.txt", os.lstat(tmp_path / "a.txt"), "a.txt") as handle:
        assert handle.read() == b"alpha"
    with pytest.raises(UnsafeArchive, match="replaced"):
        open_regular_file(tmp_path / "b.txt", os.lstat(tmp_path / "a.txt"), "b.txt")
    os.mkfifo(tmp_path / "fifo")
    with pytest.raises(UnsafeArchive, match="replaced"):
        open_regular_file(tmp_path / "fifo", os.lstat(tmp_path / "fifo"), "fifo")


def test_hard_links_are_packed_as_regular_files(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.txt").write_text("alpha")
    os.link(source / "a.txt", source / "b.txt")

    packed = pack_directory(source, workdir=tmp_path)
    assert packed.file_count == describe_archive(packed.path).file_count == 2
    assert sorted(safe_extract(packed.path, tmp_path / "packed")) == ["a.txt", "b.txt"]
    assert (tmp_path / "packed" / "b.txt").read_text() == "alpha"

    streamed = tmp_path / "streamed.tar"
    streamed.write_bytes(b"".join(iter_tar_chunks(source)))
    assert sorted(safe_extract(streamed, tmp_path / "streamed")) == ["a.txt", "b.txt"]
    assert (tmp_path / "streamed" / "b.txt").read_text() == "alpha"


def test_pack_missing_directory(tmp_path):
    with pytest.raises(FileNotFoundError):
        pack_directory(tmp_path / "missing")


@pytest.mark.parametrize("name", ["../escape.txt", "/etc/passwd", "a/../../escape.txt"])
def test_extract_rejects_path_escape(tmp_path, name):
    member = tarfile.TarInfo(name)
    member.size = 1
    with pytest.raises(UnsafeArchive, match="escapes"):
        safe_extract(_tar_with(member, b"x"), tmp_path / "target")
    assert not any((tmp_path / "target").iterdir())


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE])
def test_extract_rejects_links_and_devices(tmp_path, kind):
    member = tarfile.TarInfo("special")
    member.type = kind
    member.linkname = "/etc/passwd"
    with pytest.raises(UnsafeArchive, match="not a regular file"):
        safe_extract(_tar_with(member), tmp_path / "target")


def test_extract_keeps_the_execute_bit_only(tmp_path):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, mode in (("run.sh", 0o700), ("setuid", 0o4755), ("data.txt", 0o666)):
            member = tarfile.TarInfo(name)
            member.size, member.mode = 1, mode
            tar.addfile(member, io.BytesIO(b"x"))
    buffer.seek(0)
    target = tmp_path / "target"
    safe_extract(buffer, target)
    assert (target / "run.sh").stat().st_mode & 0o7777 == 0o755
    assert (target / "setuid").stat().st_mode & 0o7777 == 0o755
    assert (target / "data.txt").stat().st_mode & 0o111 == 0


def test_extract_enforces_size_limit(tmp_path):
    member = tarfile.TarInfo("big.bin")
    member.size = 10
    with pytest.raises(UnsafeArchive, match="limit"):
        safe_extract(_tar_with(member, b"0123456789"), tmp_path / "target", max_bytes=5)


def _tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_streamed_tar_roundtrips_through_safe_extract(tmp_path):
    source = tmp_path / "source"
    (source / "nested" / "deeper").mkdir(parents=True)
    (source / "empty").mkdir()
    (source / "a.txt").write_text("alpha")
    (source / "nested" / "b.bin").write_bytes(os.urandom(3 * 1024 * 1024 + 17))
    (source / "nested" / "deeper" / ("long-" * 40 + ".txt")).write_text("long name")
    (source / "block.bin").write_bytes(b"x" * 512)

    archive = tmp_path / "streamed.tar"
    archive.write_bytes(b"".join(iter_tar_chunks(source)))
    extracted = safe_extract(archive, tmp_path / "target")

    assert len(extracted) == 4
    assert _tree(tmp_path / "target") == _tree(source)
    assert (tmp_path / "target" / "empty").is_dir()


def test_streamed_tar_of_empty_directory(tmp_path):
    (tmp_path / "source").mkdir()
    archive = tmp_path / "empty.tar"
    archive.write_bytes(b"".join(iter_tar_chunks(tmp_path / "source")))
    assert safe_extract(archive, tmp_path / "target") == []


def test_streamed_tar_is_checked_before_the_first_chunk(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "target.txt").write_text("x")
    os.symlink(source / "target.txt", source / "link")
    with pytest.raises(UnsafeArchive, match="symlink"):
        iter_tar_chunks(source)
    with pytest.raises(FileNotFoundError):
        iter_tar_chunks(tmp_path / "missing")


def test_streamed_tar_notices_a_file_that_shrinks(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.bin").write_bytes(b"x" * 100)
    chunks = iter_tar_chunks(source)
    next(chunks)
    (source / "a.bin").write_bytes(b"x" * 10)
    with pytest.raises(UnsafeArchive, match="shrank"):
        list(chunks)


def test_describe_archive_matches_pack_directory(tmp_path):
    source = tmp_path / "source"
    (source / "sub").mkdir(parents=True)
    (source / "a.txt").write_text("alpha")
    (source / "sub" / "b.txt").write_text("beta")
    packed = pack_directory(source, workdir=tmp_path)
    try:
        described = describe_archive(packed.path)
    finally:
        packed.cleanup()
    assert (described.sha256, described.size_bytes, described.file_count) == (
        packed.sha256,
        packed.size_bytes,
        packed.file_count,
    )


def test_archives_carry_no_host_metadata_and_are_reproducible(tmp_path):
    source = tmp_path / "source"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "a.txt").write_text("alpha")
    first = pack_directory(source, workdir=tmp_path)
    os.utime(source / "sub" / "a.txt", (1, 1))
    second = pack_directory(source, workdir=tmp_path)
    with tarfile.open(first.path) as tar:
        assert {(m.uid, m.gid, m.uname, m.gname, m.mtime) for m in tar.getmembers()} == {(0, 0, "", "", 0)}
    assert first.sha256 == second.sha256
