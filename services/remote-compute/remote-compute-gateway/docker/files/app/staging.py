import os
import shutil
from pathlib import Path
from typing import List, Optional

from remote_compute_contract import ManifestFile, OutputManifest
from remote_compute_contract.archive import pack_directory, safe_extract, sha256_of_file


class StagingAreas:
    """
    One directory per staging area: inputs/<channel>/ (unpacked uploads), outputs/<channel>/
    (written by the job) and archives/<channel>.tar (served to Kaapana).
    """

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.root.chmod(0o700)

    def path(self, staging_id: str) -> Path:
        return self.root / staging_id

    def create(self, staging_id: str) -> Path:
        path = self.path(staging_id)
        for sub in ("inputs", "outputs", "archives"):
            (path / sub).mkdir(parents=True)
        return path

    def store_input(self, staging_id: str, channel: str, archive: Path, max_bytes: int) -> int:
        inputs = self.path(staging_id) / "inputs"
        incoming = inputs / f".incoming-{channel}"
        shutil.rmtree(incoming, ignore_errors=True)
        try:
            file_count = len(safe_extract(archive, incoming, max_bytes=max_bytes))
        except BaseException:
            shutil.rmtree(incoming, ignore_errors=True)
            raise
        target = inputs / channel
        if target.exists():
            shutil.rmtree(target)
        os.replace(incoming, target)
        return file_count

    def input_channels(self, staging_id: str) -> List[str]:
        return sorted(
            p.name for p in (self.path(staging_id) / "inputs").iterdir() if p.is_dir() and not p.name.startswith(".")
        )

    def input_bytes(self, staging_id: str, exclude: Optional[str] = None) -> int:
        total = 0
        for channel in self.input_channels(staging_id):
            if channel != exclude:
                total += sum(
                    p.stat().st_size for p in (self.path(staging_id) / "inputs" / channel).rglob("*") if p.is_file()
                )
        return total

    def prepare_outputs(self, staging_id: str, channels: List[str]) -> None:
        for channel in channels:
            (self.path(staging_id) / "outputs" / channel).mkdir(parents=True, exist_ok=True)

    def archive_output(self, staging_id: str, channel: str) -> OutputManifest:
        directory = self.path(staging_id) / "outputs" / channel
        if not directory.is_dir():
            raise FileNotFoundError(f"output channel {channel} is missing")
        archives = self.path(staging_id) / "archives"
        packed = pack_directory(directory, workdir=archives)
        os.replace(packed.path, archives / f"{channel}.tar")
        files = [
            ManifestFile(
                path=path.relative_to(directory).as_posix(),
                sha256=sha256_of_file(path),
                size_bytes=path.stat().st_size,
            )
            for path in sorted(directory.rglob("*"))
            if path.is_file()
        ]
        return OutputManifest(
            channel=channel,
            sha256=packed.sha256,
            size_bytes=packed.size_bytes,
            file_count=packed.file_count,
            files=files,
        )

    def output_archive(self, staging_id: str, channel: str) -> Path:
        return self.path(staging_id) / "archives" / f"{channel}.tar"

    def delete(self, staging_id: str) -> None:
        shutil.rmtree(self.path(staging_id), ignore_errors=True)
