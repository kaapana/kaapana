"""
Send DICOM series with dcmsend, stamping the RACOON routing tags first.

Kaapana routes incoming data by DICOM tag (0012,0020) ClinicalTrialProtocolID. In RACOON
that tag carries the study shortcode, stored as the project's external_id, so before
sending every file gets the target project's external_id (short_id if none is set)
written into (0012,0020); the AE titles are plain connection parameters.
"""
import glob
import os
from pathlib import Path
from subprocess import PIPE, run
from typing import Dict, List

import pydicom
import requests
from kaapanapy.helper import get_opensearch_client, load_workflow_config
from kaapanapy.settings import KaapanaSettings, OpensearchSettings

DEFAULT_SCP = "ANY-SCP"
DEFAULT_SCU = os.getenv("WORKFLOW_NAME", "KAAPANA")
SERVICES_NAMESPACE = KaapanaSettings().services_namespace

LEVEL = os.getenv("LEVEL", "element")
WORKFLOW_CONFIG = load_workflow_config()
PROJECT = WORKFLOW_CONFIG.get("project_form") or {}

# if PACS_HOST is "", it will send to the platform itself
PACS_HOST = os.getenv("PACS_HOST") or f"ctp-dicom-service.{SERVICES_NAMESPACE}.svc"
IS_LOCAL_PACS = PACS_HOST == f"ctp-dicom-service.{SERVICES_NAMESPACE}.svc"
PACS_PORT = os.getenv("PACS_PORT", "11112")
CALLED_AE_TITLE_SCP = os.getenv("CALLED_AE_TITLE_SCP", DEFAULT_SCP)
CALLING_AE_TITLE_SCU = os.getenv("CALLING_AE_TITLE_SCU") or DEFAULT_SCU
# Set by the "project_id" field of the send-dicom form (a project name); defaults to the
# project the workflow runs in.
TARGET_PROJECT_ID = os.getenv("PROJECT_ID") or PROJECT.get("short_id") or "admin"


def resolve_project(identifier: str) -> Dict:
    """Resolve a project UUID / short_id / name via the access-information-interface."""
    response = requests.get(
        f"http://aii-service.{SERVICES_NAMESPACE}.svc:8080/projects/{identifier}",
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


TARGET_PROJECT = resolve_project(TARGET_PROJECT_ID)
# The value written into (0012,0020): the study shortcode if the project has one.
PROTOCOL_ID = TARGET_PROJECT.get("external_id") or TARGET_PROJECT["short_id"]
# Only the upload workflows have this form field, the dataset name the user entered.
# Sent as kp-<name> in (0012,0010), it names the dataset the incoming DAG adds the
# series to, in place of the study shortcode.
DATASET_NAME = (
    (WORKFLOW_CONFIG.get("workflow_form") or {}).get("aetitle") if IS_LOCAL_PACS else None
)

print(f"PACS_HOST: {PACS_HOST}")
print(f"PACS_PORT: {PACS_PORT}")
print(f"CALLED_AE_TITLE_SCP: {CALLED_AE_TITLE_SCP}")
print(f"CALLING_AE_TITLE_SCU: {CALLING_AE_TITLE_SCU}")
print(f"LEVEL: {LEVEL}")
print(f"TARGET_PROJECT: {TARGET_PROJECT.get('name')} -> (0012,0020)={PROTOCOL_ID}")
print(f"DATASET_NAME: {DATASET_NAME}")

dicom_sent_count = 0


def get_list_of_tags(series_uid: str) -> List[str]:
    """Return the Kaapana tags of the series from the source project's OpenSearch index."""
    os_client = get_opensearch_client()
    opensearch_index = PROJECT.get(
        "opensearch_index", OpensearchSettings().default_index
    )
    for attempt in range(3):
        try:
            response = os_client.get(
                index=opensearch_index,
                id=series_uid,
                _source_includes=["00000000 Tags_keyword"],
            )
            return response["_source"].get("00000000 Tags_keyword", [])
        except Exception as e:
            print(f"Attempt {attempt + 1} to fetch tags failed: {e}")
    return []


def tags_to_cs(tags: List[str]) -> str:
    """CS value representation: uppercase, <=16 chars per value, backslash separated."""
    clean_tags = []
    for tag in tags:
        clean_tag = "".join(
            c.upper() if c.isalnum() or c == "_" else "_" for c in str(tag)
        )[:16]
        if clean_tag:
            clean_tags.append(clean_tag)
    return "\\".join(clean_tags)


def stamp_routing_tags(dicom_files: List[Path], cs_tags: str) -> None:
    for dicom in dicom_files:
        dcm_file = pydicom.dcmread(dicom, force=True)
        dcm_file.add_new("0x00120020", "LO", PROTOCOL_ID)
        # The receiving Kaapana derives project and dataset from its own rules; stale
        # sponsor/protocol names from a previous hop must not leak into them.
        dcm_file.add_new(
            "0x00120010", "LO", f"kp-{DATASET_NAME}" if DATASET_NAME else ""
        )
        dcm_file.add_new("0x00120021", "LO", "")
        # Carry the Kaapana tags along in a private block:
        # (0029,0010) LO private creator, (0029,1001) CS tag list.
        dcm_file.add_new((0x0029, 0x0010), "LO", "RACOON-JIP Tags")
        dcm_file.add_new((0x0029, 0x1001), "CS", cs_tags)
        dcm_file.save_as(dicom)


def send_dicom_data(send_dir, timeout=60):
    global dicom_sent_count

    dicom_list: List[Path] = [
        f for f in Path(send_dir).rglob("*") if f.is_file() and pydicom.misc.is_dicom(f)
    ]

    if len(dicom_list) == 0:
        print(send_dir)
        print("############### No dicoms found...! Skipping to next Batch.")
        # raise FileNotFoundError # Not very elegant, but it still fails if nothing is processed. Maybe would be better if the dag would specify an "allow partial fail" parameter.
        return

    for dicom_dir, _, _ in os.walk(send_dir):
        dicom_list = [
            f
            for f in Path(dicom_dir).glob("*")
            if f.is_file() and pydicom.misc.is_dicom(f)
        ]

        if len(dicom_list) == 0:
            continue

        dcm_file = pydicom.dcmread(dicom_list[0], stop_before_pixels=True)
        series_uid = str(dcm_file[0x0020, 0x000E].value)
        print(
            f"Found {len(dicom_list)} file(s) in {dicom_dir}. Will use series_uuid {series_uid}"
        )

        cs_tags = tags_to_cs(get_list_of_tags(series_uid))
        stamp_routing_tags(dicom_list, cs_tags)
        print(f"Set (0012,0020) ClinicalTrialProtocolID to {PROTOCOL_ID}, (0029,1001) tags to '{cs_tags}'.")

        env = dict(os.environ)
        # To process even if the input contains non-DICOM files the --no-halt option is needed (e.g. zip-upload functionality)
        command = [
            "dcmsend",
            "-v",
            f"{PACS_HOST}",
            f"{PACS_PORT}",
            "-aet",
            CALLING_AE_TITLE_SCU,
            "-aec",
            CALLED_AE_TITLE_SCP,
            "--scan-directories",
            "--no-halt",
            f"{dicom_dir}",
        ]
        print(" ".join(command))
        max_retries = 5
        try_count = 0
        while try_count < max_retries:
            print("Try: {}".format(try_count))
            try_count += 1
            try:
                output = run(
                    command,
                    stdout=PIPE,
                    stderr=PIPE,
                    universal_newlines=True,
                    env=env,
                    timeout=timeout,
                )
                if output.returncode != 0 or "with status SUCCESS" not in str(output):
                    print("############### Something went wrong with dcmsend!")
                    for line in str(output).split("\\n"):
                        print(line)
                    print("##################################################")
                    # exit(1)
                else:
                    print(f"Success! output: {output}")
                    print("")
                    break
            except Exception as e:
                print(f"Something went wrong: {e}, trying again!")

        if try_count >= max_retries:
            print("------------------------------------")
            print("Max retries reached!")
            print("------------------------------------")
            raise ValueError(f"Something went wrong with dcmsend!")

        dicom_sent_count += 1


if LEVEL == "element":
    batch_folders = sorted(
        [
            f
            for f in glob.glob(
                os.path.join(
                    "/", os.environ["WORKFLOW_DIR"], os.environ["BATCH_NAME"], "*"
                )
            )
            if os.path.isdir(f)
        ]
    )

    for batch_element_dir in batch_folders:
        element_input_dir = os.path.join(
            batch_element_dir, os.environ["OPERATOR_IN_DIR"]
        )
        send_dicom_data(element_input_dir, timeout=600)

elif LEVEL == "batch":
    batch_input_dir = os.path.join(
        "/", os.environ["WORKFLOW_DIR"], os.environ["OPERATOR_IN_DIR"]
    )
    print(f"Sending DICOM data from batch-level: {batch_input_dir}")
    send_dicom_data(batch_input_dir, timeout=3600)
else:
    raise NameError(
        'level must be either "element" or "batch". \
        If batch, an operator folder next to the batch folder with .dcm files is expected. \
        If element, *.dcm are expected in the corresponding operator with .dcm files is expected.'
    )

if dicom_sent_count == 0:
    print("##################################################")
    print("#")
    print("############### Something went wrong!")
    print("# --> no DICOM sent !")
    print("# ABORT")
    print("#")
    print("##################################################")
    exit(1)
