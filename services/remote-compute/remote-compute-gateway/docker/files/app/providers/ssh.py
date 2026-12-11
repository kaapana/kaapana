import shlex
from typing import List

from app.config import SshConfig


class SshTransport:
    """
    Runs a command on another machine. ssh hands the remote shell a single string, so every argument is quoted.
    An unknown host key is refused, not trusted on first use.
    """

    def __init__(self, config: SshConfig):
        self.config = config

    def wrap(self, command: List[str]) -> List[str]:
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={self.config.known_hosts_file}",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ConnectTimeout=10",
            "-i",
            str(self.config.key_file),
            "-p",
            str(self.config.port),
            f"{self.config.user}@{self.config.host}",
            shlex.join(command),
        ]
