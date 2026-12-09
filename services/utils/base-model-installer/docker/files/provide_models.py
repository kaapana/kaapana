from contextlib import contextmanager
from pathlib import Path
import fcntl
import os
import json
import logging
import requests
from requests.adapters import HTTPAdapter, Retry
import zipfile
import sys
from multiprocessing.pool import ThreadPool
import threading
from typing import Optional
import tqdm
import argparse

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)

# Archives extracted into the same directory can share folders (e.g. the top-level
# __MACOSX of macOS-made zips). zipfile checks for and creates a folder in two steps,
# so two extractions at once can fail with "File exists" (kaapana#2387). Downloads
# run in parallel; extractions into one directory run one at a time, across threads
# (extraction_lock) and across pods of parallel workflow runs (extraction_dir_lock).
extraction_lock = threading.Lock()


@contextmanager
def extraction_dir_lock(extraction_dir: Path):
    # flock alone does not order threads everywhere: on NFS it is a per-process lock.
    with open(Path(extraction_dir, ".extraction.lock"), "a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield


def download_file(
    url: str,
    dest_path: Path,
    chunk_size: int = 8192,
    show_progress: bool = True,
    max_retries: int = 5,
    timeout: int = 7200,
    resume: bool = True,
):
    """
    Download file from url to dest_path.
    Show progress bar and make download robust.

    Args:
        url (str): URL to download from.
        dest_path (str): Destination path for the file.
        chunk_size (int, optional): Chunk size in bytes. Default 8KB.
        show_progress (bool, optional): Display tqdm progress bar. Default True.
        max_retries (int, optional): Number of automatic retries for transient errors.
        timeout (int, optional): Timeout (in seconds) for each request.
        resume (bool, optional): Try to resume partial downloads. Default True.

    Raises:
        requests.exceptions.RequestException: If the download fails permanently.
        IOError: If writing to file fails.

    Returns:
        str: Path to the downloaded file.
    """

    # Ensure destination directory exists
    dest_path.absolute().parent.mkdir(exist_ok=True, parents=True)

    # Session with retry strategy
    session = requests.Session()
    retries = Retry(
        total=max_retries,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    session.mount("https://", HTTPAdapter(max_retries=retries))
    session.mount("http://", HTTPAdapter(max_retries=retries))

    # Determine if we can resume
    resume_header = {}
    file_mode = "wb"
    existing_size = 0

    if resume and dest_path.exists():
        existing_size = dest_path.stat().st_size
        resume_header = {"Range": f"bytes={existing_size}-"}
        file_mode = "ab"

    with session.get(
        url, stream=True, headers=resume_header, timeout=timeout
    ) as response:
        # If resuming, handle HTTP 206 (partial content)
        if response.status_code == 416:
            logger.info("Download already complete.")
            return dest_path
        response.raise_for_status()

        total_size = int(response.headers.get("content-length", 0))
        total_size += existing_size

        progress = tqdm.tqdm(
            total=total_size,
            initial=existing_size,
            unit="B",
            unit_scale=True,
            desc=f"Downloading {dest_path.name}",
            disable=not show_progress,
        )

        with open(dest_path, file_mode) as f:
            for chunk in response.iter_content(chunk_size=chunk_size):
                if chunk:
                    f.write(chunk)
                    progress.update(len(chunk))
        progress.close()

    return dest_path


def download_and_extract(
    task_id: str,
    model_download_link: str,
    download_dir: Path,
    extract_model: bool = False,
    extraction_dir: Path = Path("/models"),
    check_path: Optional[Path] = None,
):
    model_zip_file = Path(download_dir, f"{task_id}.zip")
    if not model_zip_file.is_file():
        logger.debug(f"Download model for {task_id} from {model_download_link}")
        try:
            download_file(url=model_download_link, dest_path=model_zip_file)
        except (requests.exceptions.RequestException, OSError) as e:
            logger.error(
                f"Failed to download model for {task_id=} from {model_download_link}!"
                f" Error: {e}"
            )
            return False, task_id
    else:
        logger.debug(f"Model archive for {task_id=} already exists -> Skip download!")

    if extract_model:
        logger.debug(f"Extract file {model_zip_file} into {extraction_dir}")
        try:
            with extraction_lock, extraction_dir_lock(extraction_dir):
                # Another workflow run may have provided the model meanwhile.
                if check_path is not None and check_path.exists():
                    logger.info(f"Model for {task_id=} was provided meanwhile.")
                    return True, task_id
                with zipfile.ZipFile(model_zip_file, "r") as zip_ref:
                    zip_ref.extractall(extraction_dir)
                if check_path is not None:
                    check_path.parent.mkdir(parents=True, exist_ok=True)
                    check_path.touch()
        except Exception as e:
            logger.error(f"Failed to extract model for {task_id=}! Error: {str(e)}")
            if model_zip_file.is_file():
                model_zip_file.unlink()
            return False, task_id

    return True, task_id


def parse_arguments():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--all",
        "-a",
        default="false",
        action="store",
        choices=["true", "false"],
        help="Wether to download all models found in /model_lookup.json",
    )
    parser.add_argument(
        "--task-ids",
        default=os.getenv("TASK_IDS", ""),
        help="Comma separated list of task ids that should be downloaded",
    )
    parser.add_argument(
        "--download-dir",
        default="/kaapana/app/models",
        help="Path to the directory, where model archives should be downloaded to.",
    )

    parser.add_argument(
        "--extract-models",
        "-e",
        action="store_true",
        help="Wheter to extract the model archives.",
    )
    parser.add_argument(
        "--extraction-dir",
        "-ed",
        default=os.getenv("MODEL_DIR", "/models"),
        help="The path to where the models shoud be extracted to.",
    )

    return parser.parse_args()


if __name__ == "__main__":
    logger.info("Start main process.")
    args = parse_arguments()
    try:
        from kaapanapy.services.NotificationService import (
            NotificationService,
            Notification,
        )
        from kaapanapy.helper import load_workflow_config

        kaapana_notifier = NotificationService()
        wf_config = load_workflow_config()
        project_form = wf_config["project_form"]
        kaapana_project_id = project_form["id"]
    except:
        kaapana_notifier = None
        kaapana_project_id = None
        logger.info("Notifications are disabled.")

    with open(Path("/model_lookup.json"), "r") as f:
        model_lookup = json.load(f)

    if args.all.lower() == "true":
        task_ids = model_lookup.keys()
    else:
        task_ids = args.task_ids.split(",")

    if len(task_ids) == 0:
        logger.warning(f"No task_ids specified!")
        sys.exit(0)

    Path(args.download_dir).mkdir(exist_ok=True, parents=True)
    if args.extract_models:
        Path(args.extraction_dir).mkdir(exist_ok=True, parents=True)

    worker_args = []
    for task_id in task_ids:
        try:
            model_info = model_lookup[task_id]
            model_download_link = model_info.get("download_link")
        except KeyError:
            msg = f"No information found in model_lookup.json for {task_id=}."
            logger.error(msg)
            if kaapana_project_id:
                notification = Notification(
                    title="Model download",
                    topic="Model download failed",
                    description=msg,
                )
                try:
                    kaapana_notifier.send(
                        project_id=kaapana_project_id, notification=notification
                    )
                except Exception as e:
                    logger.warning(f"Failed to send notification: {e}")
            continue

        for model in model_info["models"]:
            model_target_dir = Path(args.extraction_dir, model)
            check_path = Path(model_target_dir, task_id, model_info.get("check_file"))
            if check_path.exists():
                logger.info(f"Model for {task_id} already already exists.")
            else:
                if args.extract_models:
                    model_target_dir.mkdir(parents=True, exist_ok=True)
                worker_args.append(
                    {
                        "task_id": task_id,
                        "model_download_link": model_download_link,
                        "extraction_dir": model_target_dir,
                        "check_path": check_path,
                    }
                )

    def worker(worker_arg: dict):
        return download_and_extract(
            task_id=worker_arg.get("task_id"),
            model_download_link=worker_arg.get("model_download_link"),
            download_dir=Path(args.download_dir),
            extract_model=args.extract_models,
            extraction_dir=worker_arg.get("extraction_dir"),
            check_path=worker_arg.get("check_path"),
        )

    failed_task_ids = []
    with ThreadPool(min(len(task_ids), 4)) as threadpool:
        results = threadpool.imap_unordered(worker, worker_args)
        for success, task_id in results:
            if success:
                logger.info(f"Model for {task_id=} provided successfully!")
                topic = "Model download"
                title = "Model download finished"
                description = f"Model download for {task_id} finished"

            else:
                failed_task_ids.append(task_id)
                topic = "Model download"
                title = "Model download failed"
                description = f"Model download for {task_id} failed"

            if kaapana_project_id:
                notification = Notification(
                    topic=topic,
                    title=title,
                    description=description,
                )
                try:
                    kaapana_notifier.send(
                        project_id=kaapana_project_id, notification=notification
                    )
                except Exception as e:
                    logger.warning(f"Failed to send notification: {e}")

    # A missing model only shows up later, in the task that loads it, with no hint
    # at the cause; fail here instead so the workflow stops at this task.
    if failed_task_ids:
        logger.error(f"Models could not be provided: {', '.join(failed_task_ids)}")
        sys.exit(1)
