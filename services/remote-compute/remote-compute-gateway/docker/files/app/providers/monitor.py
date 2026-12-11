import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Mapping, Optional

from remote_compute_contract import JobState

from app.config import MonitorConfig
from app.providers.base import ProviderStatus

logger = logging.getLogger(__name__)

Fetch = Callable[[str, Mapping[str, str], int], bytes]

REVISION = "2026-10-29"
STATUSES = {"cpu": "running,pending,suspended,finished", "gpu": "running,pending,finished"}


def fetch_url(url: str, headers: Mapping[str, str], timeout: int) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=dict(headers)), timeout=timeout) as response:
        return response.read()


def _parse_time(value) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


class ClusterMonitor:
    """
    Reads the state of the gateway's LSF jobs from the DKFZ cluster-monitor API, so that waiting and running jobs
    need no command on the cluster. It answers only for waiting, running and suspended jobs of a recent poll.
    Finished jobs, jobs it doesn't list and every failure of the monitor are left to LSF.
    """

    def __init__(
        self,
        config: MonitorConfig,
        queues: Iterable[str],
        fetch: Fetch = fetch_url,
        clock: Callable[[], float] = time.time,
    ):
        self.config = config
        self.kinds = sorted(kind for kind, names in config.queues.items() if set(names) & set(queues))
        if not self.kinds:
            logger.warning("The cluster monitor tracks none of the profiles' queues, asking LSF instead")
        self.fetch = fetch
        self.clock = clock
        self._token = config.token_file.read_text().strip()
        self._notice_logged = False

    def statuses(self, lsf_ids: Iterable[str]) -> Dict[str, ProviderStatus]:
        wanted = set(lsf_ids)
        result = {}
        if not wanted:
            return result
        for kind in self.kinds:
            for entry in self._jobs(kind):
                lsf_id = str(entry.get("id"))
                if lsf_id in wanted and lsf_id not in result:
                    status = self.job_status(entry)
                    if status is not None:
                        result[lsf_id] = status
        return result

    def _jobs(self, kind: str) -> List[dict]:
        query = urllib.parse.urlencode({"status": STATUSES[kind], "since": "3d", "name": "kc-", "limit": "2000"})
        url = f"{self.config.url.rstrip('/')}/{kind}/jobs?{query}"
        headers = {"Authorization": f"Bearer {self._token}", "X-Api-Revision": REVISION, "Accept": "application/json"}
        try:
            body = json.loads(self.fetch(url, headers, self.config.timeout_s))
        except urllib.error.HTTPError as error:
            logger.warning(f"The cluster monitor answered {error.code} on /{kind}/jobs, asking LSF instead")
            return []
        except (OSError, ValueError) as error:
            logger.warning(f"The cluster monitor is not usable ({type(error).__name__}), asking LSF instead")
            return []
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            logger.warning(f"The cluster monitor sent no job list for /{kind}/jobs, asking LSF instead")
            return []
        if body.get("notice") and not self._notice_logged:
            logger.warning(f"The cluster monitor says: {str(body['notice'])[:500]}")
            self._notice_logged = True
        polled = _parse_time(body.get("asOf"))
        age_s = self.clock() - polled.timestamp() if polled else None
        if age_s is None or age_s > self.config.max_age_s:
            logger.warning("The cluster monitor's data is too old or undated, asking LSF instead")
            return []
        return [entry for entry in body["data"] if isinstance(entry, dict)]

    @staticmethod
    def job_status(entry: dict) -> Optional[ProviderStatus]:
        status = entry.get("status")
        if status == "pending":
            pending = entry.get("pendReason")
            reason = pending.get("text") if isinstance(pending, dict) else None
            parts = [f"queue {entry['queue']}" if entry.get("queue") else None]
            parts.append(reason.rstrip(";").strip() if isinstance(reason, str) and reason.strip() else None)
            detail = ": ".join(part for part in parts if part)
            estimate = entry.get("startEstimate")
            start = _parse_time(estimate.get("p50Time")) if isinstance(estimate, dict) else None
            if start:
                detail = f"{detail}, expected to start around {start.strftime('%H:%M')} UTC".lstrip(", ")
            return ProviderStatus(state=JobState.QUEUED, provider_state="PEND", detail=detail or None)
        if status in ("running", "suspended"):
            hosts = [host for host in entry.get("hosts") or [] if isinstance(host, str)]
            hosts += [gpu.get("host") for gpu in entry.get("gpus") or [] if isinstance(gpu, dict)]
            host = next((host for host in hosts if isinstance(host, str) and host), None)
            return ProviderStatus(
                state=JobState.RUNNING,
                provider_state="RUN" if status == "running" else "SSUSP",
                detail=f"on {host}" if host else None,
            )
        return None
