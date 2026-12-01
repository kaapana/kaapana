"""The ``dicomweb`` entry of a DICOM series in data-api, its search record: what a DICOMweb search needs.

The entry is one flat object of the study and the series attributes under their DICOM keywords, read from the header
of one representative instance; NumberOfSeriesRelatedInstances is the number of the series' files. Values keep their
DICOM form (dates ``YYYYMMDD``, times as stored, UIDs and codes as strings), a person name is its alphabetic
component, and the numeric value representations are JSON numbers. An attribute whose value multiplicity is exactly 1
is a scalar, any other a list, whatever the header holds; an empty value in a list stays in its place as null. An
attribute absent or empty in the header is left out, as is a value pydicom cannot convert.

The entry's JSON schema is derived from the same attributes, and each property names its level, ``study`` or
``series``, in ``x-level``: a search learns from the schema which attributes it can match and answer at which level.
data-api sorts and aggregates by number only the paths the schema declares numeric.
"""

import asyncio
import json
import math
import traceback
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pydicom
from data_api import DataClient
from kaapanapy.helper import get_project_user_access_token
from pydicom import datadict

from kaapana.operators.KaapanaPythonBaseOperator import KaapanaPythonBaseOperator

ENTRY_KEY = "dicomweb"
LEVEL = "x-level"
INSTANCE_COUNT = "NumberOfSeriesRelatedInstances"
STUDY_CORE = ("StudyInstanceUID",)
SERIES_CORE = ("SeriesInstanceUID", "Modality", INSTANCE_COUNT)
STUDY_ATTRIBUTES = (
    "StudyInstanceUID",
    "StudyDate",
    "StudyTime",
    "AccessionNumber",
    "StudyDescription",
    "StudyID",
    "ReferringPhysicianName",
    "PatientName",
    "PatientID",
    "PatientBirthDate",
    "PatientSex",
)
SERIES_ATTRIBUTES = ("SeriesInstanceUID", "Modality", "SeriesNumber", "SeriesDescription", "SeriesDate", "SeriesTime")
# data-api's limit per aggregate request.
MAX_AGGREGATES = 32

_JSON_TYPES = {
    **dict.fromkeys(
        ["AE", "AS", "CS", "DA", "DT", "LO", "LT", "PN", "SH", "ST", "TM", "UC", "UI", "UR", "UT"], "string"
    ),
    **dict.fromkeys(["IS", "SL", "SS", "UL", "US"], "integer"),
    **dict.fromkeys(["DS", "FD", "FL"], "number"),
}


@dataclass(frozen=True)
class Attribute:
    keyword: str
    tag: str
    """The attribute's key in DICOM JSON."""
    json_type: str
    is_name: bool
    multiple: bool

    @classmethod
    def of(cls, keyword: str) -> "Attribute":
        """ValueError unless ``keyword`` names an attribute of the DICOM dictionary whose values are strings or
        numbers."""
        tag = datadict.tag_for_keyword(keyword)
        if tag is None:
            raise ValueError(f"{keyword!r} is not a keyword of the DICOM dictionary")
        vr = datadict.dictionary_VR(tag)
        if vr not in _JSON_TYPES:
            raise ValueError(f"{keyword} has value representation {vr}, which the search record cannot hold")
        return cls(keyword, f"{tag:08X}", _JSON_TYPES[vr], vr == "PN", datadict.dictionary_VM(tag) != "1")

    def schema(self) -> dict:
        if self.multiple:
            return {"type": "array", "items": {"type": [self.json_type, "null"]}}
        return {"type": self.json_type}

    def read(self, dataset: dict) -> Any:
        """The attribute's value in the DICOM JSON ``dataset``, None if absent or empty; ValueError if the header
        gives it in a form the entry cannot hold."""
        element = dataset.get(self.tag, {})
        if not isinstance(element, dict):
            raise ValueError(f"{self.keyword} is not a DICOM JSON attribute")
        values = element.get("Value")
        if values is None:
            return None
        if not isinstance(values, list):
            raise ValueError(f"{self.keyword} has no list of values")
        values = [self._value(value) for value in values]
        if all(value is None for value in values):
            return None
        return values if self.multiple else values[0]

    def _value(self, value: Any) -> Any:
        if self.is_name and isinstance(value, dict):
            value = value.get("Alphabetic")
        if value is None or value == "":
            return None
        if self.json_type == "string":
            if isinstance(value, str):
                return value
        elif isinstance(value, (int, float, str)) and not isinstance(value, bool):
            try:
                number = float(value)
            except (ValueError, OverflowError):
                number = math.nan
            if math.isfinite(number) and (self.json_type == "number" or number.is_integer()):
                return number if self.json_type == "number" else int(number)
        raise ValueError(f"{self.keyword} cannot hold the value {value!r}")


_SOP_INSTANCE_UID = Attribute.of("SOPInstanceUID")
_SERIES_INSTANCE_UID = Attribute.of("SeriesInstanceUID")
_INSTANCE_NUMBER = Attribute.of("InstanceNumber")

Levels = tuple[tuple[Attribute, ...], tuple[Attribute, ...]]


def _level(keywords: Sequence[str], core: tuple[str, ...]) -> tuple[Attribute, ...]:
    return tuple(Attribute.of(keyword) for keyword in dict.fromkeys([*keywords, *core]))


def entry_attributes(study_keywords: Sequence[str], series_keywords: Sequence[str]) -> Levels:
    """The study and the series attributes: each level's keywords, then those of its core not among them.

    ValueError for a keyword ``Attribute.of`` refuses, one in both levels, or more single-valued attributes than a
    search can aggregate.
    """
    study = _level(study_keywords, STUDY_CORE)
    series = _level(series_keywords, SERIES_CORE)
    if both := sorted({attribute.keyword for attribute in study} & {attribute.keyword for attribute in series}):
        raise ValueError(f"{', '.join(both)} is in both the study and the series attributes")
    # The largest aggregate request is a series search across studies: one aggregate per single-valued attribute but
    # its group key. A study search's, one per study attribute but its key plus three, is smaller by the series core.
    if (excess := sum(not attribute.multiple for attribute in [*study, *series]) - 1 - MAX_AGGREGATES) > 0:
        raise ValueError(
            f"{excess} single-valued attribute(s) too many: a series search aggregates all but SeriesInstanceUID, "
            f"and data-api at most {MAX_AGGREGATES} per request"
        )
    return study, series


def entry_schema(study: Sequence[Attribute], series: Sequence[Attribute]) -> dict:
    levels = [(attribute, "study") for attribute in study] + [(attribute, "series") for attribute in series]
    return {
        "type": "object",
        "properties": {attribute.keyword: {**attribute.schema(), LEVEL: level} for attribute, level in levels},
        "required": [*STUDY_CORE, *SERIES_CORE],
        "additionalProperties": False,
    }


def _header(path: Path, attributes: Sequence[Attribute]) -> dict:
    """The DICOM JSON of ``attributes`` in the file's header, as storage-api answers it for a stored file."""
    dataset = pydicom.dcmread(
        path, stop_before_pixels=True, specific_tags=[attribute.keyword for attribute in attributes]
    )
    header = {}
    for attribute in attributes:
        tag = int(attribute.tag, 16)
        if tag not in dataset:
            continue
        try:
            element = dataset[tag].to_json_dict(None, 1024)
        except Exception:  # what pydicom raises for a value it cannot convert
            continue
        # JSON has no NaN or infinity, so such a value cannot be converted either.
        if not any(isinstance(value, float) and not math.isfinite(value) for value in element.get("Value", ())):
            header[attribute.tag] = element
    return header


def representative(instances: list[dict]) -> dict:
    """The header of the instance with the lowest InstanceNumber, of the lowest SOPInstanceUID among those with that
    number or, if none has a number, among all."""

    def order(instance: dict) -> tuple:
        number: int | None = _INSTANCE_NUMBER.read(instance)
        return number is None, number or 0, _SOP_INSTANCE_UID.read(instance)

    return min(instances, key=order)


def build_entry(header: dict, instance_count: int, study: Sequence[Attribute], series: Sequence[Attribute]) -> dict:
    """The entry from the DICOM JSON ``header`` of the representative instance; ValueError unless it has every core
    attribute."""
    entry = {}
    for attribute in [*study, *series]:
        value = instance_count if attribute.keyword == INSTANCE_COUNT else attribute.read(header)
        if value is not None:
            entry[attribute.keyword] = value
    if missing := [keyword for keyword in [*STUDY_CORE, *SERIES_CORE] if keyword not in entry]:
        raise ValueError(f"the header has no {', '.join(missing)}")
    return entry


def series_entry(
    paths: Sequence[Path], series_uid: str, study: Sequence[Attribute], series: Sequence[Attribute]
) -> dict:
    """The entry of the series from those of the DICOM files at ``paths`` that are of it, the series taken as complete;
    ValueError if none is."""
    read = [*study, *series, _SOP_INSTANCE_UID, _SERIES_INSTANCE_UID, _INSTANCE_NUMBER]
    instances = [
        header for header in (_header(path, read) for path in paths) if _SERIES_INSTANCE_UID.read(header) == series_uid
    ]
    if not instances:
        raise ValueError(f"no DICOM file of series {series_uid}")
    return build_entry(representative(instances), len(instances), study, series)


async def ensure_schema(data_api: DataClient, schema: dict) -> None:
    """Register ``schema`` for the entry if data-api has none for the key. One registered already stays as it is,
    as the upload keeps those of its keys: replacing it is an admin's decision."""
    if await data_api.get_metadata_schema(ENTRY_KEY) is None:
        await data_api.register_metadata_schema(ENTRY_KEY, schema)
        print(f"Registered the {ENTRY_KEY} metadata schema")


def _listed(list_dir: Path) -> list:
    """The entities the data-api upload listed in ``list_dir``, one JSON object per line of its ``*.jsonl`` files."""
    return [
        json.loads(line) for path in sorted(list_dir.glob("*.jsonl")) for line in path.read_text().splitlines() if line
    ]


async def _attach(data_api: DataClient, entity_id: str, entry: dict) -> None:
    try:
        await data_api.attach_metadata(entity_id, ENTRY_KEY, entry)
    except httpx.HTTPStatusError as e:
        if e.response.status_code != 400:
            raise
        raise RuntimeError(
            f"data-api refused the {ENTRY_KEY} entry of entity {entity_id}: {_detail(e.response)}. If the registered "
            f"{ENTRY_KEY} schema does not hold this operator's attributes, an admin must update it"
        ) from e


def _detail(response: httpx.Response) -> str:
    try:
        return str(response.json()["detail"])
    except (ValueError, KeyError, TypeError):
        return response.text


def _failure(label: str, error: Exception) -> str:
    # httpx adds a documentation link as a second line
    reason = str(error).partition("\n")[0]
    return f"{label}: {type(error).__name__}: {reason}"


class LocalDataApiDicomwebEntryOperator(KaapanaPythonBaseOperator):
    """
    Writes the ``dicomweb`` entry (see the module docstring) of each series of the run to exactly the entities its
    input operator, the data-api upload (``LocalDataApiUploadOperator``), lists for the series in its output dir. The
    entry is read from the series' DICOM files in ``dicom_dir``; a series is taken as complete. An entity's earlier
    entry is replaced.

    First it registers the entry's schema of ``study_attributes`` and ``series_attributes`` if data-api has none for
    the key; one registered already is kept. If that one does not hold these attributes, data-api refuses the entries
    until an admin updates it.

    A batch element without a list, whose series the upload did not finish, is passed over: the upload has failed the
    run already. A failing series does not keep the others from their entries unless data-api is unreachable, which
    leaves the rest unprocessed; the task fails at the end and names them.
    """

    def start(self, ds, **kwargs):
        asyncio.run(self._write(kwargs["dag_run"]))

    async def _write(self, dag_run):
        batch_dir = Path(self.airflow_workflow_dir) / dag_run.run_id / self.batch_name
        elements = sorted(batch_dir.iterdir())
        failed = []
        # No project: a batch spans projects, and the system user, a realm admin, is unrestricted without one.
        async with DataClient(access_token=get_project_user_access_token) as data_api:
            await ensure_schema(data_api, entry_schema(*self.levels))
            for index, element in enumerate(elements):
                try:
                    listed = _listed(element / self.operator_in_dir)
                    if not listed:
                        print(f"No entities listed for {element.name}: the upload did not finish its series")
                        continue
                    paths = sorted((element / self.dicom_dir).rglob("*.dcm"))
                    for series_uid in dict.fromkeys(entity["series_uid"] for entity in listed):
                        entry = series_entry(paths, series_uid, *self.levels)
                        for entity in listed:
                            if entity["series_uid"] == series_uid:
                                await _attach(data_api, entity["entity_id"], entry)
                                print(f"Wrote the {ENTRY_KEY} entry of series {series_uid} to {entity['entity_id']}")
                except httpx.TransportError as e:
                    # data-api is unreachable even after the client's retries; each further series would wait as long.
                    traceback.print_exc()
                    failed.append(_failure(element.name, e))
                    failed += [f"{rest.name}: not processed" for rest in elements[index + 1 :]]
                    break
                except Exception as e:
                    traceback.print_exc()
                    failed.append(_failure(element.name, e))
        if failed:
            raise RuntimeError(
                f"{ENTRY_KEY} entry failed for {len(failed)} of {len(elements)} series: " + "; ".join(failed)
            )

    def __init__(
        self,
        dag,
        input_operator,
        dicom_dir: str,
        study_attributes: Sequence[str] = STUDY_ATTRIBUTES,
        series_attributes: Sequence[str] = SERIES_ATTRIBUTES,
        name: str = "add-dicomweb-entry",
        **kwargs,
    ):
        """
        :param input_operator: the data-api upload, whose output dir holds the list of each series' entities.
        :param dicom_dir: out-dir of the operator whose output holds the series' DICOM files.
        :param study_attributes: DICOM keywords of the entry's study level; StudyInstanceUID is always one.
        :param series_attributes: DICOM keywords of its series level; SeriesInstanceUID, Modality and
            NumberOfSeriesRelatedInstances always are.
        """
        # Checked here, so that a DAG with lists the entry cannot hold fails to load and says why.
        self.levels = entry_attributes(study_attributes, series_attributes)
        self.dicom_dir = dicom_dir
        super().__init__(dag=dag, name=name, input_operator=input_operator, python_callable=self.start, **kwargs)
