import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS stagings (
    staging_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    job_id TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    spec_digest TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    staging_id TEXT NOT NULL,
    external_job_id TEXT,
    state TEXT NOT NULL,
    provider_state TEXT,
    provider_detail TEXT,
    exit_code INTEGER,
    failure_reason TEXT,
    submitted_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    manifest_json TEXT,
    last_seen_at REAL,
    log_cursor TEXT,
    log_complete INTEGER
);
"""

JOB_FIELDS = (
    "external_job_id",
    "state",
    "provider_state",
    "provider_detail",
    "exit_code",
    "failure_reason",
    "started_at",
    "finished_at",
    "manifest_json",
    "last_seen_at",
    "log_cursor",
    "log_complete",
)


class DuplicateKey(Exception):
    pass


class StagingTaken(Exception):
    pass


class JobStore:
    """
    Persistent job and staging records, so the gateway can reconstruct every job after a restart.
    """

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)

    def _one(self, query: str, *params) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._db.execute(query, params).fetchone()
        return dict(row) if row else None

    def create_staging(self, staging_id: str, created_at: float, expires_at: float) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO stagings (staging_id, created_at, expires_at) VALUES (?, ?, ?)",
                (staging_id, created_at, expires_at),
            )

    def get_staging(self, staging_id: str) -> Optional[Dict[str, Any]]:
        return self._one("SELECT * FROM stagings WHERE staging_id = ?", staging_id)

    def expired_stagings(self, now: float) -> List[str]:
        with self._lock:
            rows = self._db.execute("SELECT staging_id FROM stagings WHERE expires_at < ?", (now,)).fetchall()
        return [row["staging_id"] for row in rows]

    def delete_staging(self, staging_id: str) -> None:
        """
        Delete a staging area and the job that used it. The audit log keeps the job's history.
        """
        with self._lock:
            self._db.execute("DELETE FROM jobs WHERE staging_id = ?", (staging_id,))
            self._db.execute("DELETE FROM stagings WHERE staging_id = ?", (staging_id,))

    def insert_job(self, job: Dict[str, Any]) -> None:
        """
        Insert a job and claim its staging area in one transaction.
        Raises DuplicateKey if a job with the same idempotency key exists,
        StagingTaken if another job claimed the staging area first.
        """
        columns = ", ".join(job)
        placeholders = ", ".join("?" for _ in job)
        with self._lock:
            self._db.execute("BEGIN")
            try:
                self._db.execute(f"INSERT INTO jobs ({columns}) VALUES ({placeholders})", tuple(job.values()))
                claimed = self._db.execute(
                    "UPDATE stagings SET job_id = ? WHERE staging_id = ? AND job_id IS NULL",
                    (job["job_id"], job["staging_id"]),
                ).rowcount
                if not claimed:
                    raise StagingTaken(job["staging_id"])
                self._db.execute("COMMIT")
            except BaseException as error:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                if isinstance(error, sqlite3.IntegrityError):
                    raise DuplicateKey(str(error)) from error
                raise

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        return self._one("SELECT * FROM jobs WHERE job_id = ?", job_id)

    def get_job_by_key(self, idempotency_key: str) -> Optional[Dict[str, Any]]:
        return self._one("SELECT * FROM jobs WHERE idempotency_key = ?", idempotency_key)

    def jobs_in_states(self, states: List[str]) -> List[Dict[str, Any]]:
        placeholders = ", ".join("?" for _ in states)
        with self._lock:
            rows = self._db.execute(f"SELECT * FROM jobs WHERE state IN ({placeholders})", tuple(states)).fetchall()
        return [dict(row) for row in rows]

    def jobs_with_unread_logs(self) -> List[Dict[str, Any]]:
        """
        Jobs that started on the scheduler and whose log the gateway hasn't read to the end yet.
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM jobs WHERE external_job_id IS NOT NULL AND state != 'QUEUED' "
                "AND COALESCE(log_complete, 0) = 0"
            ).fetchall()
        return [dict(row) for row in rows]

    def update_job(self, job_id: str, if_state: Optional[str] = None, **fields) -> bool:
        """
        Update fields of a job and return whether it changed. With if_state, only if the job is still in that state,
        so a check working from an older reading can't overwrite a newer state.
        """
        unknown = set(fields) - set(JOB_FIELDS)
        if unknown:
            raise ValueError(f"unknown job fields: {unknown}")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        query, params = f"UPDATE jobs SET {assignments} WHERE job_id = ?", (*fields.values(), job_id)
        if if_state is not None:
            query, params = query + " AND state = ?", (*params, if_state)
        with self._lock:
            return self._db.execute(query, params).rowcount > 0
