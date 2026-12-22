import errno
import gzip
import io
import tarfile
import zlib
from pathlib import Path

# The operating system gives these errors when a path in the tar file cannot be created, for example a path below
# another file.
PATH_ERRORS = {errno.EEXIST, errno.EISDIR, errno.ENAMETOOLONG, errno.ENOTDIR}


class InvalidTarFileError(Exception):
    pass


def unpack_tar_gz(
    file_bytes: bytes,
    target_dir: Path,
    *,
    max_file_bytes: int,
    max_unpacked_bytes: int,
    max_entries: int,
) -> None:
    tar_bytes = _decompress(file_bytes, max_file_bytes, max_unpacked_bytes)
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tar:
            _check_members(tar.getmembers(), max_entries)
            tar.extractall(target_dir, filter="data")
    except tarfile.FilterError as error:
        raise InvalidTarFileError(f"The file holds the path '{error.tarinfo.name}', which leads out of it.") from None
    except (tarfile.TarError, ValueError) as error:
        # A path with a NUL character raises a ValueError.
        raise InvalidTarFileError(f"The file is not a readable tar.gz file: {error}") from None
    except OSError as error:
        if error.errno not in PATH_ERRORS:
            raise
        path = str(error.filename).removeprefix(f"{target_dir}/")
        raise InvalidTarFileError(
            f"The file holds the path '{path}', which cannot be created: {error.strerror}."
        ) from None


def _decompress(file_bytes: bytes, max_file_bytes: int, max_unpacked_bytes: int) -> bytes:
    if len(file_bytes) > max_file_bytes:
        raise InvalidTarFileError(f"The file is larger than {_as_mib(max_file_bytes)}.")

    try:
        with gzip.GzipFile(fileobj=io.BytesIO(file_bytes)) as gzip_file:
            tar_bytes = gzip_file.read(max_unpacked_bytes + 1)
    except (gzip.BadGzipFile, EOFError, zlib.error) as error:
        raise InvalidTarFileError(f"The file is not a readable tar.gz file: {error}") from None

    if len(tar_bytes) > max_unpacked_bytes:
        raise InvalidTarFileError(f"The file unpacks to more than {_as_mib(max_unpacked_bytes)}.")
    return tar_bytes


def _check_members(members: list[tarfile.TarInfo], max_entries: int) -> None:
    if len(members) > max_entries:
        raise InvalidTarFileError(f"The file holds more than {max_entries} entries.")

    for member in members:
        if member.issym() or member.islnk():
            raise InvalidTarFileError(f"The file holds the link '{member.name}', and links are not allowed.")
        if member.issparse() or not (member.isfile() or member.isdir()):
            raise InvalidTarFileError(f"The file holds '{member.name}', which is neither a file nor a folder.")


def _as_mib(size_in_bytes: int) -> str:
    return f"{size_in_bytes / 2**20:g} MiB"
