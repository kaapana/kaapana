from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from remote_compute_contract import Manifest


class RemoteComputeError(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None, code: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class RemoteJobFailed(RemoteComputeError):
    def __init__(self, message: str, manifest: Optional["Manifest"] = None):
        super().__init__(message)
        self.manifest = manifest
