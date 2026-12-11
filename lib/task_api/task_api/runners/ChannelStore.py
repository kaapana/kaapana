import io
import os
import shutil
import tarfile
import tempfile
from abc import ABC, abstractmethod
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Iterator, Optional

import httpx
from remote_compute_contract import TAR_CONTENT_TYPE
from remote_compute_contract.archive import PackedArchive, describe_archive, pack_directory
from task_api.processing_container import task_models
from task_api.runners.errors import RemoteComputeError

PROJECT_RUNTIME_URL_TEMPLATE = "http://project-runtime-service.{namespace}.svc:8080"


class ChannelStore(ABC):
    """
    Access of the remote runner to the data of task channels.

    Which process can read a channel depends on the deployment: in Kaapana the data of a run lives in a volume
    of the project namespace that Airflow does not mount, so the runner never assumes it can open the files itself.
    """

    @abstractmethod
    def pack(self, channel: task_models.IOChannel, workdir: Optional[Path] = None) -> PackedArchive:
        """
        Return the files of the channel as tar archive in a temporary file below workdir.
        """

    @abstractmethod
    def put(self, channel: task_models.IOChannel, source: Path) -> None:
        """
        Write the files below source, a directory that was already verified, into the channel.
        """

    @abstractmethod
    def put_file(self, channel: task_models.IOChannel, name: str, content: bytes) -> None:
        """
        Write a file next to the channel, i.e. into the directory of the task that owns it.
        """


class LocalChannelStore(ChannelStore):
    """
    Channels on host paths that this process can open, for tests and local use.
    """

    @staticmethod
    def local_path(channel: task_models.IOChannel) -> Path:
        if not isinstance(channel.volume_source, task_models.HostPathVolume):
            raise ValueError(f"channel {channel.name!r}: only host paths are supported")
        return Path(channel.volume_source.host_path, channel.sub_path or "")

    def pack(self, channel: task_models.IOChannel, workdir: Optional[Path] = None) -> PackedArchive:
        return pack_directory(self.local_path(channel), workdir=workdir)

    def put(self, channel: task_models.IOChannel, source: Path) -> None:
        target = self.local_path(channel)
        target.mkdir(parents=True, exist_ok=True)
        for path in sorted(source.rglob("*")):
            destination = target / path.relative_to(source)
            if path.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), destination)

    def put_file(self, channel: task_models.IOChannel, name: str, content: bytes) -> None:
        (self.local_path(channel).parent / name).write_bytes(content)


class ProjectRuntimeChannelStore(ChannelStore):
    """
    Channels of the project namespace, reached through its project-runtime service: the only component besides
    the processing pods that mounts the project's workflow-data volume. Airflow is allowed to call it by the
    network policy of the project namespace.
    """

    def __init__(
        self,
        namespace: str,
        url_template: str = PROJECT_RUNTIME_URL_TEMPLATE,
        timeout_s: float = 3600,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        self.namespace = namespace
        self.base_url = url_template.format(namespace=namespace)
        self.timeout_s = timeout_s
        self.transport = transport

    @contextmanager
    def _client(self) -> Iterator[httpx.Client]:
        with httpx.Client(base_url=self.base_url, timeout=self.timeout_s, transport=self.transport) as client:
            try:
                yield client
            except httpx.TransportError as error:
                raise RemoteComputeError(
                    f"project-runtime in namespace {self.namespace!r} unreachable: {error}"
                ) from error

    @staticmethod
    def _locate(channel: task_models.IOChannel):
        claim = getattr(getattr(channel.volume_source, "persistent_volume_claim", None), "claim_name", None)
        if claim is None or not channel.sub_path:
            raise ValueError(f"channel {channel.name!r}: only persistent volume claims with a sub_path are supported")
        return claim, channel.sub_path

    def _raise_for_error(self, response: httpx.Response) -> None:
        if response.is_success:
            return
        response.read()
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        raise RemoteComputeError(
            f"project-runtime in namespace {self.namespace!r} returned HTTP {response.status_code}: {detail}",
            status_code=response.status_code,
        )

    def pack(self, channel: task_models.IOChannel, workdir: Optional[Path] = None) -> PackedArchive:
        claim, sub_path = self._locate(channel)
        handle, name = tempfile.mkstemp(suffix=".tar", dir=workdir)
        os.close(handle)
        archive = Path(name)
        try:
            with self._client() as client:
                with client.stream(
                    "POST", "/filesystem/download", json={"claim_name": claim, "sub_path": sub_path}
                ) as response:
                    if response.status_code == 404:
                        raise FileNotFoundError(f"channel directory {sub_path} does not exist in {self.namespace}")
                    self._raise_for_error(response)
                    with open(archive, "wb") as out:
                        for chunk in response.iter_bytes():
                            out.write(chunk)
            try:
                return describe_archive(archive)
            except tarfile.TarError as error:
                raise RemoteComputeError(
                    f"download of channel {channel.name!r} is not a valid archive: {error}"
                ) from error
        except BaseException:
            archive.unlink(missing_ok=True)
            raise

    def _upload(self, claim: str, sub_path: str, packed: PackedArchive) -> None:
        with self._client() as client:
            response = client.put(
                "/filesystem/upload",
                params={"claim_name": claim, "sub_path": sub_path},
                content=packed.chunks(),
                headers={"Content-Type": TAR_CONTENT_TYPE},
            )
            self._raise_for_error(response)

    def put(self, channel: task_models.IOChannel, source: Path) -> None:
        claim, sub_path = self._locate(channel)
        packed = pack_directory(source, workdir=source.parent)
        try:
            self._upload(claim, sub_path, packed)
        finally:
            packed.cleanup()

    def put_file(self, channel: task_models.IOChannel, name: str, content: bytes) -> None:
        claim, sub_path = self._locate(channel)
        parent = PurePosixPath(sub_path).parent.as_posix()
        if parent == ".":
            raise ValueError(f"channel {channel.name!r} has no directory of its own task to write {name!r} to")

        handle, tar_name = tempfile.mkstemp(suffix=".tar")
        os.close(handle)
        path = Path(tar_name)
        try:
            with tarfile.open(path, "w") as tar:
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
            self._upload(claim, parent, describe_archive(path))
        finally:
            path.unlink(missing_ok=True)
