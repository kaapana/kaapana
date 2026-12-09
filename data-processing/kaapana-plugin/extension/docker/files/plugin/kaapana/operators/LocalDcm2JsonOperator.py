# !!! DEPRECATION WARNING: Local Operators are deprecated and will be replaced with operators that run in Kubernetes pods in the next release v0.7.0.
# If you have a custom Local Operator, it should be migrated to a processing container based operator.
import contextlib
import html
import json
import logging
import math
import os
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Union

import pydicom
import pytz
import requests
from airflow.models import Variable
from dateutil import parser
from kaapana.operators.HelperCaching import cache_operator_output
from kaapana.operators.KaapanaPythonBaseOperator import KaapanaPythonBaseOperator
from kaapanapy.settings import KaapanaSettings
from pydicom.tag import Tag

TIMEZONE = KaapanaSettings().timezone
SERVICES_NAMESPACE = KaapanaSettings().services_namespace
# Largest value a 32-bit OpenSearch float field stores without becoming Infinity.
OPENSEARCH_FLOAT_MAX = 3.4028234663852886e38

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(message)s")


class LocalDcm2JsonOperator(KaapanaPythonBaseOperator):
    """
    Operator to convert DICOM files to JSON.
    Additionally some keywords and values are transformed to increase the usability to find/search key-values.

    **Inputs:**

    * exit_on_error: exit with error, when some key/values are missing or mismatching.
    * delete_pixel_data: uses dcmtk's dcmodify to remove some specific to be known private tags
    * bulk: process all files, writing one json per input subfolder, or only the first one (default)

    **Outputs:**

    * json file: output json file. DICOM tags are converted to a json file.
    """

    MODALITY_TAG = "00080060 Modality_keyword"
    IMAGE_TYPE_TAG = "00080008 ImageType_keyword"
    KAAPANA_TIME_FORMAT = "%H:%M:%S.%f"
    KAAPANA_DATE_FORMAT = "%Y-%m-%d"
    KAAPANA_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S.%f"
    DCM_DATETIME_FORMAT = "%Y%m%d%H%M%S.%f"
    DCM_DATE_FORMAT = "%Y%m%d"
    DCM_TIME_FORMAT = "%H%M%S.%f"

    def load_dicom_tag_dict(self):
        # kaapana/services/flow/airflow/docker/files/scripts/dicom_tag_dict.json
        dicom_tag_dict_path = os.getenv("DICT_PATH", None)
        if dicom_tag_dict_path is None:
            raise KeyError("DICT_PATH ENV NOT FOUND")

        else:
            with open(dicom_tag_dict_path, encoding="utf-8") as dict_data:
                self.dicom_tag_dict = json.load(dict_data)

    def __init__(
        self,
        dag,
        exit_on_error=False,
        delete_pixel_data=True,
        data_type="dcm",
        bulk=False,
        **kwargs,
    ):
        """
        :param exit_on_error: 'True' or 'False' (default). Exit with error, when some key/values are missing or mismatching.
        :param delete_pixel_data: 'True' (default) or 'False'. removes pixel-data from DICOM.
        :param bulk: 'True' or 'False' (default). Process all files of a series or only the first one.
        """

        self.bulk = bulk
        self.exit_on_error = exit_on_error
        self.delete_pixel_data = delete_pixel_data
        self.data_type = data_type
        self.admin_project_short_id: str = "admin"

        os.environ["PYTHONIOENCODING"] = "utf-8"
        self.load_dicom_tag_dict()

        super().__init__(
            dag=dag,
            name="dcm2json",
            python_callable=self.start,
            ram_mem_mb=10,
            **kwargs,
        )

    def _is_radiotherapy_modality(self, metadata: Dict) -> bool:
        """Check if the modality is either RTSTRUCT or SEG."""
        modality_tag = metadata.get("00080060")
        return bool(modality_tag and modality_tag["Value"][0] in ("RTSTRUCT", "SEG"))

    @cache_operator_output
    def start(self, **kwargs):
        logger.info("Starting module dcm2json...")
        config = kwargs["dag_run"].conf
        self.default_project_short_id = config.get("project_form", {}).get(
            "short_id", self.admin_project_short_id
        )
        # Fetched once per task run; every series of the run is resolved against it.
        self._projects = self._fetch_projects()
        self._notified_external_ids = set()

        run_dir: Path = Path(self.airflow_workflow_dir, kwargs["dag_run"].run_id)
        batch_folders: List[Path] = list((run_dir / self.batch_name).glob("*"))
        logger.info(f"Number of series: {len(batch_folders)}")
        for batch_element_dir in batch_folders:
            files: List[Path] = sorted(
                list(
                    (batch_element_dir / self.operator_in_dir).rglob(
                        f"*.{self.data_type}"
                    )
                )
            )

            if len(files) == 0:
                raise FileNotFoundError(
                    f"No dicom file found in {batch_element_dir / self.operator_in_dir}"
                )

            logger.info(f"length {len(files)}")
            for dcm_file_path in files:
                logger.info(f"Extracting metadata: {dcm_file_path}")

                target_dir: Path = batch_element_dir / self.operator_out_dir
                target_dir.mkdir(exist_ok=True)
                # In bulk mode one batch element can hold several series, each in
                # its own subfolder (e.g. get-ref-series with search_policy
                # "study_uid"). One JSON per subfolder keeps them from all being
                # written to the same file, where only the last one would survive.
                json_name = batch_element_dir.name
                in_dir = batch_element_dir / self.operator_in_dir
                if self.bulk and dcm_file_path.parent != in_dir:
                    json_name = dcm_file_path.parent.name
                json_file_path = target_dir / f"{json_name}.json"
                if self.data_type == "dcm":
                    dcm = pydicom.read_file(dcm_file_path, stop_before_pixels=True)
                    if self.delete_pixel_data:
                        dcm = self._delete_pixel_data(dcm)
                    # pydicom raises on a DS or IS value that is no number (e.g.
                    # "1,5"); suppressing drops and logs that one tag instead of
                    # failing the extraction for the whole series.
                    json_dict = dcm.to_json_dict(suppress_invalid_tags=True)
                    del dcm
                elif self.data_type == "json":
                    with open(dcm_file_path, "r", encoding="utf-8") as f:
                        json_dict = json.load(f)
                else:
                    raise NotImplementedError(
                        f"Unsupported input data_type {self.data_type}. Only `json` and `dcm` supported."
                    )
                json_dict = self._clean_json(json_dict)
                with open(json_file_path, "w", encoding="utf-8") as jsonData:
                    json.dump(
                        json_dict,
                        jsonData,
                        indent=4,
                        sort_keys=True,
                        ensure_ascii=True,
                    )

                if not self.bulk:
                    break

    def _delete_pixel_data(self, dcm: pydicom.Dataset) -> pydicom.Dataset:
        # (0014,3080) Bad Pixel Image
        # (7FE0,0008) Float Pixel Data
        # (7FE0,0009) Double Float Pixel Data
        # (7FE0,0010) Pixel Data
        pixel_data_elements = [
            (0x0014, 0x3080),
            (0x7FE0, 0x0008),
            (0x7FE0, 0x0009),
            (0x7FE0, 0x0010),
        ]

        for elem in pixel_data_elements:
            tag = Tag(*elem)
            if tag in dcm:
                del dcm[tag]
        return dcm

    def _clean_json(self, metadata: Dict) -> Dict:
        annotations_dict = {}
        if self._is_radiotherapy_modality(metadata):
            # Preprocess annotations into simplified tags
            annotations_dict = self._process_annotation_tags(metadata)

        # Tag normalization
        # 00080020 -> 00080020 DcmTagKeyword_type for all tags.
        metadata = self._normalize_tags(metadata)

        # Adding RTSTRUCT and SEG labels if present.
        metadata.update(annotations_dict)

        # Processing datetime, date and time tags
        metadata = self._process_time_tags(metadata)

        # Processing - deducting and validating patient age from multiple tags
        metadata = self._process_patient_age(metadata)

        # Process aetitles used for kaapana datasets titles
        metadata = self._process_clinical_trial_protocol_id(metadata)

        # Change modality from CT to XR under specific conditions
        metadata = self._process_modality(metadata)

        # TODO Why is this necessary?
        metadata["predicted_bodypart_string"] = "N/A"

        self._sanitize_project_and_dataset(
            metadata, default_project_short_id=self.default_project_short_id
        )
        return metadata

    def _fetch_projects(self) -> List[Dict]:
        """Return all projects from the access-information-interface, or [] if it is unreachable."""
        try:
            response = requests.get(
                f"http://aii-service.{SERVICES_NAMESPACE}.svc:8080/projects", timeout=30
            )
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.warning(f"Could not fetch projects; every series goes to the default project: {e}")
            return []

    def _matching_projects(self, identifier: str) -> List[Dict]:
        """
        The projects the value a sender wrote into ClinicalTrialProtocolID addresses.

        In RACOON the tag carries the study shortcode, which sites store as the project's
        external_id, so name and short_id stay untouched. A short_id or name is accepted as
        well so data from other Kaapana instances still routes. Archived projects are ignored.
        The first key any project matches decides. Names and short ids are unique, so only
        an external_id that several projects share returns more than one project.
        """
        active = [p for p in self._projects if not p.get("is_archived")]
        for key in ("external_id", "short_id", "name"):
            matches = [p for p in active if p.get(key) and str(p[key]) == identifier]
            if matches:
                return matches
        return []

    def _notify_ambiguous_external_id(self, identifier: str, matches: List[Dict]) -> None:
        """
        Notify the admin project's members that an external_id matches several projects.
        At most once a day per value, remembered in an Airflow Variable, because one
        shipment is processed in many runs; after a failed send the next run tries again.
        Errors are only logged: ingest goes on.
        """
        if identifier in self._notified_external_ids:
            return
        self._notified_external_ids.add(identifier)
        today = datetime.now(pytz.timezone(TIMEZONE)).date().isoformat()
        variable = f"dcm2json_ambiguous_external_id_notified_{identifier}"
        claimed = False
        try:
            if Variable.get(variable, default_var=None) == today:
                return
            # Set before sending, so parallel runs rarely send it twice.
            Variable.set(variable, today)
            claimed = True
            admin_project = next(
                p
                for p in self._projects
                if p.get("short_id") == self.admin_project_short_id
            )
            # The bell renders the description as HTML and the title as text.
            names = ", ".join(f"'{html.escape(p['name'])}'" for p in matches)
            # Posted directly rather than through kaapanapy's NotificationService,
            # which sets no timeout: a hanging service would stall ingest.
            response = requests.post(
                f"http://notification-service.{SERVICES_NAMESPACE}.svc:80"
                f"/v2/{admin_project['id']}",
                json={
                    "topic": "Ambiguous external ID",
                    "title": f"External ID '{identifier}' matches {len(matches)} projects",
                    "description": (
                        f"Projects {names} all have the external ID "
                        f"'{html.escape(identifier)}', so incoming series that name it "
                        f"go to the admin project. Give each project its own external ID."
                    ),
                    "icon": "mdi-alert",
                    "link": "/web/system/projects",
                },
                timeout=30,
            )
            response.raise_for_status()
        except Exception as e:
            if claimed:
                with contextlib.suppress(Exception):
                    Variable.delete(variable)
            logger.warning(f"Could not send the notification about '{identifier}': {e}")

    def _sanitize_project_and_dataset(
        self, metadata, default_project_short_id: str = "", default_dataset: str = None
    ):
        """
        Set ClinicalTrialProtocolID to the short_id of the project the sender addressed
        and keep the addressed value in RequestedClinicalTrialProtocolID_keyword, so the
        incoming DAG can name the dataset after it even if the series falls back to the
        default project. A dataset name the sender set as kp-<name> in
        ClinicalTrialSponsorName (the upload workflows do) takes its place: such data is
        assigned to its project already, and the shortcode dataset only serves to find
        data of projects that do not exist on this platform yet.
        """
        default_project_short_id = (
            default_project_short_id
            if default_project_short_id != ""
            else self.admin_project_short_id
        )
        sanitized_project_id = default_project_short_id
        sanitized_dataset = default_dataset or datetime.now(
            pytz.timezone(TIMEZONE)
        ).strftime("%y-%m-%d-%H:%M:%S%f")

        if (
            dataset := metadata.get("00120010 ClinicalTrialSponsorName_keyword")
        ) and dataset.startswith("kp-"):
            named_dataset = sanitized_dataset = dataset[3:]  # Remove "kp-" prefix
        else:
            named_dataset = ""

        requested_project = metadata.get("00120020 ClinicalTrialProtocolID_keyword")
        if isinstance(requested_project, list):
            requested_project = requested_project[0] if requested_project else None
        requested_project = str(requested_project).strip() if requested_project else ""
        if requested_project.startswith("kp-"):
            requested_project = requested_project[3:]  # legacy Kaapana AE-title prefix

        if requested_project:
            matches = self._matching_projects(requested_project)
            if len(matches) == 1:
                sanitized_project_id = matches[0]["short_id"]
            elif matches:
                # Taking one of them would pick a project by list order, and its
                # members would see data meant for another project.
                names = ", ".join(f"'{p['name']}'" for p in matches)
                logger.warning(
                    f"Projects {names} all have external_id '{requested_project}'; "
                    f"assigning to project '{sanitized_project_id}'."
                )
                self._notify_ambiguous_external_id(requested_project, matches)
            else:
                logger.warning(
                    f"No project has external_id/short_id/name '{requested_project}'; "
                    f"assigning to project '{sanitized_project_id}'."
                )

        metadata["RequestedClinicalTrialProtocolID_keyword"] = (
            named_dataset or requested_project or sanitized_dataset
        )
        metadata["00120010 ClinicalTrialSponsorName_keyword"] = sanitized_dataset
        metadata["00120020 ClinicalTrialProtocolID_keyword"] = sanitized_project_id
        return metadata

    def _process_annotation_tags(self, metadata: Dict) -> Dict:
        update_metadata = {}
        annotation_label_list = []

        # RTSTRUCT: ROI Structures
        label_entries = metadata.get("30060020", {}).get("Value", [])
        for label_entry in label_entries:
            if "30060026" in label_entry:
                value = label_entry["30060026"]["Value"][0].replace(",", "-")
                annotation_label_list.append(value)

        # SEG: Segments
        segment_entries = metadata.get("00620002", {}).get("Value", [])
        if segment_entries:
            update_metadata["00620002 SegmentSequence_object_object"] = {}
            for label_entry in segment_entries:
                # setting alg_name, alg_type and value default to None if they do not exist.
                alg_name = label_entry.get("00620009", {}).get("Value", [None])[0]
                alg_type = label_entry.get("00620008", {}).get("Value", [None])[0]
                value = (
                    label_entry.get("00620005", {})
                    .get("Value", [""])[0]
                    .replace(",", "-")
                    .strip()
                )

                if alg_name:
                    update_metadata["00620002 SegmentSequence_object_object"][
                        "00620009 SegmentAlgorithmName_keyword"
                    ] = alg_name
                if alg_type:
                    update_metadata["00620002 SegmentSequence_object_object"][
                        "00620008 SegmentAlgorithmType_keyword"
                    ] = alg_type
                if value:
                    annotation_label_list.append(value)

        update_metadata["00000000 AnnotationLabelsList_keyword"] = (
            ",".join(sorted(annotation_label_list)) if annotation_label_list else None
        )
        update_metadata["00000000 AnnotationLabel_keyword"] = annotation_label_list
        return update_metadata

    def _normalize_tag(
        self, new_tag: str, vr: str, value_str: Any, metadata: Dict
    ) -> Dict:
        if vr in (
            "AE",
            "AS",
            "AT",
            "CS",
            "LO",
            "LT",
            "OB",
            "OW",
            "SH",
            "ST",
            "UC",
            "UI",
            "UN",
            "UT",
            "UR",
        ):
            new_tag += "_keyword"
            metadata[new_tag] = value_str

        elif vr == "DT":
            datetime_formatted = self._format_datetime_value(new_tag, value_str)
            if datetime_formatted is not None:
                new_tag += "_datetime"
                metadata[new_tag] = datetime_formatted

        elif vr == "DA":
            date_formatted = self._format_date_value(value_str)
            if date_formatted is not None:
                new_tag += "_date"
                metadata[new_tag] = date_formatted

        elif vr == "TM":
            time_formatted = self._format_time_value(value_str)
            if time_formatted is not None:
                new_tag += "_time"
                metadata[new_tag] = time_formatted

        elif vr in ("DS", "FL", "FD", "OD", "OF"):
            checked_val = convert(value_str, float)
            # meta-init maps *_float fields to 32-bit OpenSearch floats. A larger FD, OD
            # or DS value, NaN or Infinity makes OpenSearch reject the whole series
            # document in json2meta, so such a tag is skipped like "nan" values are.
            values = checked_val if isinstance(checked_val, list) else [checked_val]
            if any(
                isinstance(v, float)
                and (not math.isfinite(v) or abs(v) > OPENSEARCH_FLOAT_MAX)
                for v in values
            ):
                logger.warning(f"Skipping {new_tag}: {value_str} exceeds float range.")
            elif checked_val is not None:
                new_tag += "_float"
                metadata[new_tag] = checked_val

        elif vr in ("IS", "SL", "SS", "UL", "US"):
            checked_val = convert(value_str, int)
            if checked_val is not None:
                new_tag += "_integer"
                metadata[new_tag] = checked_val

        elif vr == "SQ":
            checked_val = self._process_sequence_value(value_str)
            if checked_val is not None:
                new_tag += "_object"
                metadata[new_tag] = checked_val

        elif vr == "PN":
            # Person Name
            # A character string encoded using a 5 component convention. The character code 5CH (the BACKSLASH "\"
            # in ISO-IR 6) shall not be present, as it is used as the delimiter between values in multiple valued data
            # elements. The string may be padded with trailing spaces. For human use, the five components in their order
            # of occurrence are: family name complex, given name complex, middle name, name prefix, name suffix.
            new_tag += "_keyword"
            subcategories = ["Alphabetic", "Ideographic", "Phonetic"]

            for cat in subcategories:
                if cat in value_str:
                    new_cat_tag = f"{new_tag}_{cat.lower()}"
                    metadata[new_cat_tag] = value_str[cat]

        else:
            logger.warning(highlight_message("UNKNOWN VR"))
            logger.warning(f"Tag: {new_tag}")
            logger.warning(f"VR: {vr}")
            logger.warning(f"Value: {value_str}")

            new_tag += "_keyword"
            metadata[new_tag] = value_str
        return metadata

    def _normalize_tags(self, metadata: Dict) -> Dict:
        new_meta_data = {}

        for tag, tag_metadata in metadata.items():
            new_tag = self.dicom_tag_dict.get(tag, None)

            if new_tag is None:
                logger.info(f"Tag {tag} not found in DICOM TAG database. Skipping ...")
                continue

            if "vr" in tag_metadata and "Value" in tag_metadata:
                vr = str(tag_metadata["vr"])
                value_str = tag_metadata["Value"]
                value_str = strip_if_possible(value_str)

                if "nan" in value_str:
                    logger.info(f"Found NAN in value_str: {value_str}. Skipping ...")
                    continue

                if isinstance(value_str, list):
                    if len(value_str) == 1:
                        value_str = value_str[0]

                try:
                    new_meta_data = self._normalize_tag(
                        new_tag, vr, value_str, new_meta_data
                    )
                except Exception as e:
                    logger.error(highlight_message("KNOWN VR EXCEPTION"))
                    logger.error(f"Tag: {new_tag}")
                    logger.error(f"Tag metadata: {tag_metadata}")
                    logger.error(traceback.format_exc())
                    logger.error(e)
                    raise ValueError(tag_metadata)

            else:
                logger.info(f"New tag: {new_tag}")
                handle_incomplete_tag_metadata(tag_metadata)

        return new_meta_data

    def _process_modality(self, metadata: Dict) -> Dict:
        """
        If dicom modality tag is "CT" and ImageType tag contains "Localizer", "CT" (3D) is changed to "XR" (2D)
        :param dcm_file: path to first slice of dicom image
        :param modality: dicom modality tag
        :return: _description_
        """
        assert self.MODALITY_TAG in metadata
        modality = metadata[self.MODALITY_TAG]

        metadata.update({"00000000 CuratedModality_keyword": modality})
        if self.IMAGE_TYPE_TAG in metadata:
            image_type = metadata[self.IMAGE_TYPE_TAG]
            if isinstance(image_type, list):
                if (
                    modality == "CT"
                    and "LOCALIZER" in image_type
                    and len(image_type) >= 3
                ):
                    metadata.update({"00000000 CuratedModality_keyword": "XR"})

        return metadata

    def _process_time_tags(self, metadata: Dict) -> Dict:
        time_tag_used = ""
        extracted_date = None
        extracted_time = None

        # Check for AcquisitionDateTime
        if "0008002A AcquisitionDateTime_datetime" in metadata:
            time_tag_used = "AcquisitionDateTime_datetime"
            datetime_formatted = metadata["0008002A AcquisitionDateTime_datetime"]

        else:
            # Define a mapping of date and time tags
            date_tags = (
                "00080022 AcquisitionDate_date",
                "00080021 SeriesDate_date",
                "00080023 ContentDate_date",
                "00080020 StudyDate_date",
            )
            time_tags = (
                "00080032 AcquisitionTime_time",
                "00080031 SeriesTime_time",
                "00080033 ContentTime_time",
                "00080030 StudyTime_time",
            )

            for tag in date_tags:
                if tag in metadata:
                    time_tag_used = get_tag_stem(tag)
                    extracted_date = metadata[tag]
                    break

            for tag in time_tags:
                if tag in metadata:
                    time_tag_used += " + " + get_tag_stem(tag)
                    extracted_time = metadata[tag]
                    break

            if extracted_date is None:
                logger.warning("NO AcquisitionDate! -> set to today")
                time_tag_used += "date not found -> arriving date"
                extracted_date = datetime.now().strftime(self.KAAPANA_DATE_FORMAT)

            if extracted_time is None:
                logger.warning("NO AcquisitionTime! -> set to now")
                time_tag_used += " + time not found -> arriving time"
                extracted_time = datetime.now().strftime(self.KAAPANA_TIME_FORMAT)

            datetime_string = f"{extracted_date} {extracted_time}"
            datetime_formatted = parser.parse(datetime_string).strftime(
                self.KAAPANA_DATETIME_FORMAT
            )

        # TODO NAIVE! Expects BerlinTime datetime and convert to UTC
        datetime_formatted = self.convert_time_to_utc(
            datetime_formatted, self.KAAPANA_DATETIME_FORMAT
        )

        # Update the metadata with the formatted datetime
        metadata["00000000 Timestamp_datetime"] = datetime_formatted

        # Update the metadata with arrival time
        current_utc_datetime = datetime.utcnow()
        formatted_utc_datetime = current_utc_datetime.strftime(
            self.KAAPANA_DATETIME_FORMAT
        )
        formatted_utc_date = current_utc_datetime.strftime(self.KAAPANA_DATE_FORMAT)

        # Formatted strings
        metadata["00000000 TimestampArrived_datetime"] = formatted_utc_datetime
        metadata["00000000 TimestampArrived_date"] = formatted_utc_date

        # Integers
        metadata["00000000 TimestampArrivedHour_integer"] = current_utc_datetime.hour
        metadata["00000000 DayOfWeek_integer"] = datetime.strptime(
            datetime_formatted, self.KAAPANA_DATETIME_FORMAT
        ).weekday()

        # Keywords
        metadata["00000000 TimeTagUsed_keyword"] = time_tag_used
        return metadata

    def _calculate_patient_age(self, metadata: Dict) -> int:
        birthdate = metadata["00100030 PatientBirthDate_date"]
        birthday_datetime = datetime.strptime(birthdate, self.KAAPANA_DATE_FORMAT)
        series_datetime = datetime.strptime(
            metadata["00000000 Timestamp_datetime"],
            self.KAAPANA_DATETIME_FORMAT,
        )
        patient_age_scan = (
            series_datetime.year
            - birthday_datetime.year
            - (
                (series_datetime.month, series_datetime.day)
                < (birthday_datetime.month, birthday_datetime.day)
            )
        )
        return patient_age_scan

    def _process_patient_age(self, metadata: Dict) -> Dict:
        if "00101010 PatientAge_keyword" in metadata:
            dcm_patient_age = process_age_string(
                metadata["00101010 PatientAge_keyword"]
            )
        else:
            dcm_patient_age = None

        if "00100030 PatientBirthDate_date" in metadata:
            calculated_patient_age = self._calculate_patient_age(metadata)
            metadata["00000000 DerivedPatientAge_integer"] = calculated_patient_age

            if dcm_patient_age and calculated_patient_age != dcm_patient_age:
                logger.error(highlight_message("Patient AGE inconsistency"))
                logger.error(
                    f"00000000 Timestamp: {metadata['00000000 Timestamp_datetime']}"
                )
                logger.error(
                    f"00100030 PatientBirthDate: {metadata['00100030 PatientBirthDate_date']}"
                )
                logger.error(f"Timestamp - PatientBirthDate: {calculated_patient_age}")
                logger.error(
                    f"00101010 PatientAge_keyword: {metadata['00101010 PatientAge_keyword']}"
                )
                logger.error(f"PatientAge: {dcm_patient_age}")

        elif "00101010 PatientAge_keyword" in metadata and dcm_patient_age:
            metadata["00000000 DerivedPatientAge_integer"] = dcm_patient_age
        return metadata

    def _process_clinical_trial_protocol_id(self, metadata: Dict) -> Dict:
        if "00120020 ClinicalTrialProtocolID_keyword" in metadata:
            protocol_ids = metadata["00120020 ClinicalTrialProtocolID_keyword"].split(
                ";"
            )
            logger.info(f"ClinicalTrialProtocolIDs: {protocol_ids}")
            metadata["00120020 ClinicalTrialProtocolID_keyword"] = protocol_ids
        return metadata

    def _format_datetime_value(self, new_tag, value_str):
        # Date Time
        # A concatenated date-time character string in the format:
        # YYYYMMDDHHMMSS.FFFFFF&ZZXX
        # 20020904000000.000000
        # "%Y-%m-%d %H:%M:%S.%f"
        try:
            datetime_formatted = None
            if validate_format(value_str, self.DCM_DATETIME_FORMAT):
                datetime_formatted = datetime.strptime(
                    value_str, self.DCM_DATETIME_FORMAT
                ).strftime(self.KAAPANA_DATETIME_FORMAT)
            else:
                logger.info(f"Value: {value_str} not complete dcm date time.")
                logger.info(f"Dicom Standard Format: {self.DCM_DATETIME_FORMAT}")

            if datetime_formatted is None:
                if len(value_str) > 8:
                    logger.info("Trying to parse long datetime format.")
                    datetime_formatted = parser.parse(value_str).strftime(
                        self.KAAPANA_DATETIME_FORMAT
                    )
                else:
                    logger.info("Trying to parse short date format with default time.")
                    date = parser.parse(value_str).date()
                    time = parser.parse("01:00:00").time()
                    datetime_formatted = datetime.combine(date, time).strftime(
                        self.KAAPANA_DATETIME_FORMAT
                    )

            datetime_formatted = self.convert_time_to_utc(
                datetime_formatted, self.KAAPANA_DATETIME_FORMAT
            )
            return datetime_formatted
        except Exception as e:
            logger.error(highlight_message("COULD NOT EXTRACT DATETIME"))
            logger.error(f"Tag  : {new_tag}")
            logger.error(f"Value: {value_str}")
            logger.error(f"Size : {len(value_str)}")
            logger.error(traceback.format_exc())
            logger.error(e)

            if self.exit_on_error:
                raise ValueError("COULD NOT EXTRACT DATETIME")

    def _format_date_value(self, value_str):
        # date
        # A string of characters of the format YYYYMMDD; where YYYY shall contain year,
        # MM shall contain the month, and DD shall contain the day, interpreted as a date of the Gregorian calendar system.
        # Example:
        # "19930822" would represent August 22, 1993.
        # Note:
        # The ACR-NEMA Standard 300 (predecessor to DICOM) supported a string of characters of the format
        # YYYY.MM.DD for this VR. Use of this format is not compliant.
        # See also DT VR in this table.
        try:
            if isinstance(value_str, list):
                date_formatted = [
                    parser.parse(date_str).strftime(self.KAAPANA_DATE_FORMAT)
                    for date_str in value_str
                    if date_str != ""
                ]
            elif isinstance(value_str, str):
                date_formatted = parser.parse(value_str).strftime(
                    self.KAAPANA_DATE_FORMAT
                )
            else:
                raise TypeError(
                    f"Not supported type {type(value_str)} of value {value_str}"
                )
            return date_formatted

        except Exception as e:
            logger.error(highlight_message("COULD NOT EXTRACT DATE"))
            logger.error(f"Value: {value_str}")
            logger.error(f"Size : {len(value_str)}")
            logger.error(traceback.format_exc())
            logger.error(e)

            if self.exit_on_error:
                raise ValueError("COULD NOT EXTRACT DATE")

    def _format_time_value(self, value_str):
        # Time
        # A string of characters of the format HHMMSS.FFFFFF; where HH contains hours (range "00" - "23"), MM contains minutes (range "00" - "59"),
        # SS contains seconds (range "00" - "60"), and FFFFFF contains a fractional part of a second as small as 1 millionth of a second (range "000000" - "999999").
        # A 24-hour clock is used. Midnight shall be represented by only "0000" since "2400" would violate the hour range. The string may be padded with trailing spaces.
        # Leading and embedded spaces are not allowed. One or more of the components MM, SS, or FFFFFF may be unspecified as long as every component
        # to the right of an unspecified component is also unspecified, which indicates that the value is not precise to the precision of those unspecified components.
        # The FFFFFF component, if present, shall contain 1 to 6 digits. If FFFFFF is unspecified the preceding "." shall not be included.

        # Examples:
        # "070907.0705 " represents a time of 7 hours, 9 minutes and 7.0705 seconds.
        # "1010" represents a time of 10 hours, and 10 minutes.
        # "021 " is an invalid value.
        # Note
        # The ACR-NEMA Standard 300 (predecessor to DICOM) supported a string of characters of the format HH:MM:SS.frac for this VR. Use of this format is not compliant.
        # See also DT VR in this table.
        # The SS component may have a value of 60 only for a leap second.
        if isinstance(value_str, list):
            time_formatted = []

            for time_str in value_str:
                if time_str == "" or time_str is None:
                    continue
                time_formatted.append(self._get_time(time_str))
        else:
            time_formatted = self._get_time(value_str)

        return time_formatted

    def _get_time(self, time_str):
        if validate_format(time_str, self.DCM_TIME_FORMAT):
            return datetime.strptime(time_str, self.DCM_TIME_FORMAT).strftime(
                self.KAAPANA_TIME_FORMAT
            )

        hour = 0
        minute = 0
        sec = 0
        fsec = 0
        if "." in time_str:
            time_str = time_str.split(".")
            if time_str[1] != "":
                fsec = int(time_str[1])
            time_str = time_str[0]

        if len(time_str) == 6:
            hour = int(time_str[:2])
            minute = int(time_str[2:4])
            sec = int(time_str[4:6])
        elif len(time_str) == 4:
            hour = int(time_str[:2])
            minute = int(time_str[2:4])
        elif len(time_str) == 2:
            hour = int(time_str)

        else:
            logger.error(highlight_message("COULD NOT EXTRACT TIME"))
            logger.error(f"Value: {time_str}")

            if self.exit_on_error:
                raise ValueError("COULD NOT EXTRACT TIME")

        # HH:mm:ss.SSSSS
        time_string = f"{hour:02}:{minute:02}:{sec:02}.{fsec:06}"
        time_formatted = parser.parse(time_string).strftime(self.KAAPANA_TIME_FORMAT)

        return time_formatted

    def _process_sequence_value(self, value_str):
        if isinstance(value_str, dict):
            return self._normalize_tags(value_str)

        elif isinstance(value_str, list):
            processed_values = self._check_list(value_str)
            if isinstance(processed_values, dict):
                return processed_values

            elif isinstance(processed_values, list):
                for value in processed_values:
                    if isinstance(value, dict):
                        logger.info("Sequence value is nested too much. Skipping...")
                        logger.info("Nesting: dict -> list -> dict -> ... ")

                    else:
                        logger.error("Unexpected nested sequence")
                        if self.exit_on_error:
                            raise ValueError("Unexpected nested sequence")
            else:
                logger.error("Unexpected nested sequence")
                if self.exit_on_error:
                    raise ValueError("Unexpected nested sequence")
        else:
            return None

    def _check_list(self, value_list):
        tmp_data = []
        for element in value_list:
            if isinstance(element, dict):
                tags_replaced = self._normalize_tags(element)
                tmp_data.append(tags_replaced)

            elif isinstance(element, list):
                tmp_data.append(self._check_list(element))

            else:
                tmp_data.append(element)

        return tmp_data

    @staticmethod
    def convert_time_to_utc(time_berlin: str, date_format: str):
        local = pytz.timezone("Europe/Berlin")
        naive = datetime.strptime(time_berlin, date_format)
        local_dt = local.localize(naive, is_dst=None)
        utc_dt = local_dt.astimezone(pytz.utc)

        return utc_dt.strftime(date_format)


def handle_incomplete_tag_metadata(tag_metadata: Dict):
    if "InlineBinary" in tag_metadata:
        logger.info(highlight_message("SKIPPING BINARY"))
    elif "Value" not in tag_metadata:
        logger.info(
            f"No value found in entry: {str(tag_metadata).strip('[]').encode('utf-8')}"
        )
    elif "vr" not in tag_metadata:
        logger.info(
            f"No vr found in entry: {str(tag_metadata).strip('[]').encode('utf-8')}"
        )
    else:
        logger.error(highlight_message("IMPOSSIBLE REACH"))
        logger.error("Value or vr missing but present at the same time.")
        if "vr" in tag_metadata:
            logger.error(f"VR: {tag_metadata['vr'].encode('utf-8')}")
        if "Value" in tag_metadata:
            entry_value = str(tag_metadata["Value"]).strip("[]").encode("utf-8")
            logger.error(f"value: {entry_value}")


def get_tag_stem(tag: str) -> str:
    # Example 000800016 SomethingVeryImportant_datetime -> SomethingVeryImportant
    return tag.split(" ")[-1].split("_")[0]


def highlight_message(message: str) -> str:
    highlight = "#" * 10
    highlighted_message = f"{highlight} {message} {highlight}"
    return highlighted_message


def can_be_type(value, value_type):
    try:
        value_type(value)
        return True
    except ValueError:
        return False


def convert(obj: Any, val_type: type):
    if isinstance(obj, val_type):
        return obj

    if isinstance(obj, list):
        return [val_type(element) for element in obj]

    if can_be_type(obj, val_type):
        return val_type(obj)

    if val_type is int and can_be_type(obj, float):
        return val_type(float(obj))

    logger.error("Cannot convert!")
    logger.error(f"Value: {obj}")
    logger.error(f"Needed-Type: {val_type}")
    logger.error(f"Found-Type:  {type(obj)}")
    return obj


def validate_format(value_str, format_str):
    try:
        datetime.strptime(value_str, format_str)
        return True
    except ValueError:
        return False


def strip_if_possible(value_str):
    if isinstance(value_str, str):
        return value_str.strip()
    elif isinstance(value_str, list):
        return [strip_if_possible(value) for value in value_str]
    else:
        return value_str


def process_age_string(age_string: str) -> Union[int, None]:
    try:
        unit = age_string[-1]  # Unit can be 'D', 'M', or 'Y'
        quantity = age_meta = int(age_string[:-1])
        if unit == "D":
            age_meta = quantity // 365
        elif unit == "M":
            age_meta = quantity // 12
        elif unit == "W":
            age_meta = quantity // 7
        elif unit == "Y":
            age_meta = quantity
        else:
            raise ValueError(f"Unknown patient age unit {age_string}")
        return age_meta

    except Exception as e:
        logger.error(f"Could not extract age-int from metadata. {age_string}")
        logger.error(traceback.format_exc())
        logger.error(e)
        return None
