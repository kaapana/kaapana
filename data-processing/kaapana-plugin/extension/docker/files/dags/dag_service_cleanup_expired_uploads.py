import time
from datetime import timedelta
from pathlib import Path

import pendulum
from airflow.decorators import task
from airflow.models import DAG
from airflow.utils.log.logging_mixin import LoggingMixin

log = LoggingMixin().log

UPLOAD_DIR = Path("/kaapana/app/uploads")
# Same retention as the workflow data in service-daily-cleanup-jobs.
EXPIRED_PERIOD = timedelta(days=14)

args = {
    "ui_visible": False,
    "owner": "system",
    "depends_on_past": False,
    "start_date": pendulum.datetime(2024, 1, 1, tz="UTC"),
    "retries": 1,
    "retry_delay": timedelta(minutes=5),
}

dag = DAG(
    dag_id="service-cleanup-expired-uploads",
    default_args=args,
    schedule_interval="@daily",
    catchup=False,
    concurrency=1,
    max_active_runs=1,
    tags=["service"],
)


@task(dag=dag, task_id="remove-expired-uploads")
def remove_expired_uploads():
    """
    Delete files in the uploads volume that were last modified more than
    EXPIRED_PERIOD ago, then remove directories left empty.

    Uploads whose import failed are not removed by the import DAG, so this is
    what eventually deletes them.
    """
    cutoff = time.time() - EXPIRED_PERIOD.total_seconds()
    removed = 0

    for path in sorted(UPLOAD_DIR.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        try:
            if path.is_symlink() or path.is_file():
                if path.lstat().st_mtime < cutoff:
                    log.info("Removing expired upload %s", path)
                    path.unlink()
                    removed += 1
            elif path.is_dir() and not any(path.iterdir()):
                path.rmdir()
        except FileNotFoundError:
            continue
        except OSError as e:
            log.warning("Could not remove %s: %s", path, e)

    log.info("Removed %d expired upload(s) from %s", removed, UPLOAD_DIR)


remove_expired_uploads()
