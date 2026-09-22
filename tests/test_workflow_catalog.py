"""Pins the workflow catalog the Run Workflow page draws its picker from.

The landing page has no JavaScript test setup, and the two things that can go
wrong with ``src/static/workflowCatalog.ts`` both fail silently in the browser:

* an entry whose ``category`` is not in ``WORKFLOW_CATEGORY_ORDER`` still
  renders, but as a heading appended after all the ordered ones, so a typo in a
  category name simply moves a workflow to the bottom of the list;
* a duplicate DAG id is legal JavaScript - the later object literal wins and the
  earlier title disappears without any error.

The third class is the important one: the catalog is a lookup, never a filter.
Sites install extensions and author DAG Studio workflows this file has never
heard of, and those must still be offered by the picker. If ``WorkflowPicker``
ever iterates the catalog instead of the DAG ids the backend returned, every
unknown workflow becomes unstartable from this page - with nothing on screen
saying so.

Reads the sources as text; needs no cluster, no node and no build.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_SRC = REPO_ROOT / "services/utils/base-landing-page/files/kaapana_app/src"
CATALOG = APP_SRC / "static/workflowCatalog.ts"
PICKER = APP_SRC / "components/WorkflowPicker.vue"

ENTRY_START = re.compile(r'^  (?:"(?P<quoted>[^"]+)"|(?P<bare>[A-Za-z_][\w-]*)): \{$')


def catalog_source() -> str:
    return CATALOG.read_text(encoding="utf-8")


def catalog_entries() -> dict[str, str]:
    """DAG id -> the body of its catalog entry, in file order."""
    source = catalog_source()
    start = source.index("export const WORKFLOW_CATALOG")
    block = source[start:]
    block = block[: block.index("\n};")]

    entries: dict[str, str] = {}
    current: str | None = None
    lines: list[str] = []
    for line in block.splitlines():
        match = ENTRY_START.match(line)
        if match:
            assert current is None, f"nested entry while reading {current}"
            current = match.group("quoted") or match.group("bare")
            lines = []
            continue
        if current is not None:
            if line == "  },":
                assert current not in entries, f"duplicate catalog entry for {current}"
                entries[current] = "\n".join(lines)
                current = None
            else:
                lines.append(line)
    assert current is None, f"unterminated catalog entry {current}"
    return entries


def declared_categories() -> list[str]:
    source = catalog_source()
    block = source[source.index("WORKFLOW_CATEGORY_ORDER: string[] = [") :]
    block = block[: block.index("];")]
    categories = re.findall(r'"([^"]+)"', block)
    assert "OTHER_CATEGORY" in block, "the fallback category must be part of the order"
    return categories


def test_catalog_is_not_empty():
    assert len(catalog_entries()) > 10


def test_every_entry_has_title_category_and_description():
    for dag_id, body in catalog_entries().items():
        assert re.search(r'^    title: "[^"]+",$', body, re.M), f"{dag_id} has no title"
        assert re.search(r'^    category: "[^"]+",$', body, re.M), f"{dag_id} has no category"
        assert "description:" in body, f"{dag_id} has no description"


def test_every_used_category_is_ordered():
    ordered = set(declared_categories()) | {"Other"}
    for dag_id, body in catalog_entries().items():
        category = re.search(r'^    category: "([^"]+)",$', body, re.M).group(1)
        assert category in ordered, (
            f"{dag_id} uses category {category!r}, which is missing from "
            "WORKFLOW_CATEGORY_ORDER and would sort behind every other group"
        )


def test_other_is_the_last_category():
    source = catalog_source()
    block = source[source.index("WORKFLOW_CATEGORY_ORDER: string[] = [") :]
    block = block[: block.index("];")]
    last = [line.strip() for line in block.splitlines() if line.strip()][-1]
    assert last == "OTHER_CATEGORY,", "unknown workflows must be listed last, not in the middle"


def test_unknown_dag_ids_keep_a_title_and_a_category():
    source = catalog_source()
    fallback = source[source.index("export function workflowMeta") :]
    assert "WORKFLOW_CATALOG[dagId] ||" in fallback, "workflowMeta must fall back"
    assert "humanizeDagId(dagId)" in fallback
    assert "category: OTHER_CATEGORY" in fallback


def test_picker_lists_the_dags_the_backend_offered():
    picker = PICKER.read_text(encoding="utf-8")
    assert "this.dags.filter(" in picker, (
        "the picker must build its list from the dags prop; building it from "
        "WORKFLOW_CATALOG would hide every workflow this file does not know"
    )
    assert "WORKFLOW_CATALOG" not in picker
