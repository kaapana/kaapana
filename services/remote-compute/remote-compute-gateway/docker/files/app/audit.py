import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional


class AuditLog:
    """
    Append-only JSON lines linking the Kaapana run and task to the gateway job and the scheduler job id.
    Contains no request payloads, so no data or environment values end up here.
    """

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def record(self, event: str, job: Optional[Dict[str, Any]] = None, **details) -> None:
        entry = {"time": datetime.now(timezone.utc).isoformat(), "event": event}
        if job is not None:
            entry.update(
                job_id=job.get("job_id"),
                staging_id=job.get("staging_id"),
                external_job_id=job.get("external_job_id"),
                kaapana=job.get("kaapana"),
            )
        entry.update(details)
        with self._lock, open(self.path, "a") as log:
            log.write(json.dumps(entry, default=str) + "\n")
