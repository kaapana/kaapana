import errno
import hashlib
import io
import os
import stat
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Iterator, List, Optional, Union

CHUNK_SIZE = 1024 * 1024


class UnsafeArchive(ValueError):
    pass


class ArchiveTooLarge(UnsafeArchive):
    pass


@dataclass(frozen=True)
class PackedArchive:
    path: Path
    sha256: str
    size_bytes: int
    file_count: int

    def chunks(self) -> Iterator[bytes]:
        with open(self.path, "rb") as handle:
            while chunk := handle.read(CHUNK_SIZE):
                yield chunk

    def cleanup(self) -> None:
        self.path.unlink(missing_ok=True)


def sha256_of_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _anonymous(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mtime = 0
    return info


def open_regular_file(path: Path, expected: os.stat_result, relative: str) -> BinaryIO:
    """
    Open path for reading without following a symlink, and check that it is still the regular file
    that expected, an earlier os.lstat of path, describes. A file swapped in between raises UnsafeArchive.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise UnsafeArchive(f"refusing to follow symlink {relative}") from error
        raise
    handle = os.fdopen(fd, "rb")
    opened = os.fstat(handle.fileno())
    if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino):
        handle.close()
        raise UnsafeArchive(f"{relative} was replaced while it was being packed")
    return handle


def _member_info(tar: tarfile.TarFile, path: Path, relative: str, handle: Optional[BinaryIO] = None) -> tarfile.TarInfo:
    info = _anonymous(tar.gettarinfo(str(path), arcname=relative, fileobj=handle))
    if info.islnk():
        info.type = tarfile.REGTYPE
        info.linkname = ""
        info.size = os.fstat(handle.fileno()).st_size
    return info


def describe_archive(path: Path) -> PackedArchive:
    """
    Return checksum, size and file count of an existing tar archive.
    """
    with tarfile.open(path, "r:") as tar:
        file_count = sum(1 for member in tar.getmembers() if member.isfile())
    return PackedArchive(path=path, sha256=sha256_of_file(path), size_bytes=path.stat().st_size, file_count=file_count)


def iter_tar_chunks(source: Path) -> Iterator[bytes]:
    """
    Stream the files below source as an uncompressed tar without writing a temporary file.

    The directory is checked before the first byte is returned, so symlinks and special files raise
    UnsafeArchive here and not in the middle of a response. Hard links become regular files.
    """
    source = Path(source)
    if not source.is_dir():
        raise FileNotFoundError(f"channel directory {source} does not exist")

    entries = []
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source).as_posix()
        status = path.lstat()
        if stat.S_ISLNK(status.st_mode):
            raise UnsafeArchive(f"refusing to pack symlink {relative}")
        if not (stat.S_ISDIR(status.st_mode) or stat.S_ISREG(status.st_mode)):
            raise UnsafeArchive(f"refusing to pack special file {relative}")
        entries.append((path, relative, status))
    return _stream_tar(entries)


def _stream_tar(entries) -> Iterator[bytes]:
    builder = tarfile.TarFile(fileobj=io.BytesIO(), mode="w", format=tarfile.PAX_FORMAT)
    for path, relative, status in entries:
        if not stat.S_ISREG(status.st_mode):
            yield _member_info(builder, path, relative).tobuf(tarfile.PAX_FORMAT, tarfile.ENCODING, "surrogateescape")
            continue
        with open_regular_file(path, status, relative) as handle:
            info = _member_info(builder, path, relative, handle)
            yield info.tobuf(tarfile.PAX_FORMAT, tarfile.ENCODING, "surrogateescape")
            remaining = info.size
            while remaining:
                chunk = handle.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    raise UnsafeArchive(f"{relative} shrank while it was being packed")
                remaining -= len(chunk)
                yield chunk
        yield b"\0" * (-info.size % tarfile.BLOCKSIZE)
    yield b"\0" * (2 * tarfile.BLOCKSIZE)


def pack_directory(source: Path, workdir: Optional[Path] = None) -> PackedArchive:
    """
    Pack the files below source into an uncompressed tar in a temporary file.
    Symlinks and special files are refused rather than silently followed or skipped. Hard links become regular files.
    """
    source = Path(source)
    if not source.is_dir():
        raise FileNotFoundError(f"channel directory {source} does not exist")

    handle, name = tempfile.mkstemp(suffix=".tar", dir=workdir)
    os.close(handle)
    archive_path = Path(name)
    file_count = 0
    try:
        with tarfile.open(archive_path, "w", format=tarfile.PAX_FORMAT) as tar:
            for path in sorted(source.rglob("*")):
                relative = path.relative_to(source).as_posix()
                status = path.lstat()
                if stat.S_ISLNK(status.st_mode):
                    raise UnsafeArchive(f"refusing to pack symlink {relative}")
                if stat.S_ISDIR(status.st_mode):
                    tar.add(path, arcname=relative, recursive=False, filter=_anonymous)
                elif stat.S_ISREG(status.st_mode):
                    with open_regular_file(path, status, relative) as handle:
                        tar.addfile(_member_info(tar, path, relative, handle), handle)
                    file_count += 1
                else:
                    raise UnsafeArchive(f"refusing to pack special file {relative}")
    except BaseException:
        archive_path.unlink(missing_ok=True)
        raise

    return PackedArchive(
        path=archive_path,
        sha256=sha256_of_file(archive_path),
        size_bytes=archive_path.stat().st_size,
        file_count=file_count,
    )


def _check_member(member: tarfile.TarInfo) -> None:
    name = PurePosixPath(member.name)
    if name.is_absolute() or ".." in name.parts or member.name.startswith("\\"):
        raise UnsafeArchive(f"archive member {member.name!r} escapes the target directory")
    if not (member.isfile() or member.isdir()):
        raise UnsafeArchive(f"archive member {member.name!r} is not a regular file or directory")


def safe_extract(archive: Union[BinaryIO, Path], target: Path, max_bytes: Optional[int] = None) -> List[str]:
    """
    Extract archive into target and return the relative paths of the extracted files.

    Both sides extract archives they didn't create, so every member is checked before anything is written:
    absolute paths, "..", links, device files and archives larger than max_bytes are rejected.
    Files that are executable by their owner become 0o755; no other mode bits are kept.
    """
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    opener = tarfile.open(archive, "r:") if isinstance(archive, Path) else tarfile.open(fileobj=archive, mode="r:")
    with opener as tar:
        members = tar.getmembers()
        total = 0
        for member in members:
            _check_member(member)
            total += member.size
        if max_bytes is not None and total > max_bytes:
            raise ArchiveTooLarge(f"archive expands to {total} bytes, limit is {max_bytes}")

        extracted: List[str] = []
        resolved_target = target.resolve()
        for member in members:
            destination = (target / member.name).resolve()
            if resolved_target not in (destination, *destination.parents):
                raise UnsafeArchive(f"archive member {member.name!r} escapes the target directory")
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            with source, open(destination, "wb") as out:
                while chunk := source.read(CHUNK_SIZE):
                    out.write(chunk)
                if member.mode & 0o100:
                    os.fchmod(out.fileno(), 0o755)
            extracted.append(PurePosixPath(member.name).as_posix())
    return extracted
