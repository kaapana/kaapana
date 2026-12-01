"""The search record of a DICOM series: its ``dicomweb`` metadata entry in data-api, which ingest writes
(``LocalDataApiDicomwebEntryOperator`` of the kaapana plugin, which also describes the record).

A search matches and answers the attributes of the record's schema registered in data-api, each at the level, study or
series, its property names in ``x-level``; tag, value representation and multiplicity follow from the keyword. Each
worker process reads the schema at most once per ``SCHEMA_SECONDS`` and keeps what it read, no schema included, so a
replaced or first registered schema applies within that time.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from time import monotonic
from typing import Any, Optional, Tuple

from data_api import DataClient
from pydicom import datadict

ENTRY_KEY = "dicomweb"
INSTANCE_COUNT = "NumberOfSeriesRelatedInstances"
SCHEMA_SECONDS = 60.0
_LEVEL = "x-level"
_CORE = {"study": ("StudyInstanceUID",), "series": ("SeriesInstanceUID", "Modality", INSTANCE_COUNT)}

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
    vr: str
    json_type: str
    is_name: bool
    multiple: bool

    @classmethod
    def of(cls, keyword: str) -> Attribute:
        """ValueError unless ``keyword`` names an attribute of the DICOM dictionary whose values are strings or
        numbers."""
        tag = datadict.tag_for_keyword(keyword)
        if tag is None:
            raise ValueError(f"{keyword!r} is not a keyword of the DICOM dictionary")
        vr = datadict.dictionary_VR(tag)
        if vr not in _JSON_TYPES:
            raise ValueError(f"{keyword} has value representation {vr}, which the search record cannot hold")
        return cls(keyword, f"{tag:08X}", vr, _JSON_TYPES[vr], vr == "PN", datadict.dictionary_VM(tag) != "1")

    def _value(self, value: Any) -> Any:
        """One value as the record holds it: a person name by its alphabetic component, a number of a numeric value
        representation as a JSON number; None for an empty one. ValueError for one the record cannot hold."""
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

    def write(self, value: Any) -> dict:
        """The DICOM JSON attribute of the record ``value``; for None one without a value."""
        if value is None:
            return {"vr": self.vr}
        values = value if self.multiple else [value]
        if self.is_name:
            values = [None if name is None else {"Alphabetic": name} for name in values]
        return {"vr": self.vr, "Value": values}


Levels = Tuple[Tuple[Attribute, ...], Tuple[Attribute, ...]]


def levels_of(schema: dict) -> Levels:
    """The study and the series attributes of the record's ``schema``; ValueError for a property that names no level
    or no attribute the record can hold, or for a level without its core attributes."""
    found: dict = {level: [] for level in _CORE}
    for keyword, node in schema.get("properties", {}).items():
        level = node.get(_LEVEL) if isinstance(node, dict) else None
        if level not in found:
            raise ValueError(f"the {ENTRY_KEY} schema names no level of {keyword}")
        found[level].append(Attribute.of(keyword))
    for level, core in _CORE.items():
        if missing := sorted(set(core) - {attribute.keyword for attribute in found[level]}):
            raise ValueError(f"the {ENTRY_KEY} schema has no {level} attribute {', '.join(missing)}")
    return tuple(found["study"]), tuple(found["series"])


_read: Optional[Tuple[float, Optional[Levels]]] = None
"""When this process last read the schema, and the attributes it read, None for no schema."""


async def search_attributes(data: DataClient) -> Optional[Levels]:
    """The study and the series attributes of the registered schema, None while there is none; read anew once
    ``SCHEMA_SECONDS`` have passed. ValueError, and nothing kept, for a schema ``levels_of`` refuses."""
    global _read
    if _read is None or monotonic() - _read[0] >= SCHEMA_SECONDS:
        schema = await data.get_metadata_schema(ENTRY_KEY)
        _read = monotonic(), None if schema is None else levels_of(schema)
    return _read[1]
