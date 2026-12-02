"""
Migrates the series that reached the PACS before data-api into it; started by an admin, as often as needed.

A run gives every series that dicom-web-filter maps to a project what ingest gives a series it receives, read from
the old stores (dicom-web-filter, OpenSearch, MinIO) without downloading a DICOM file: an entity in each project the
series is mapped to (in the admin project only for a series mapped to nothing else), its PACS location, the
``dicomweb`` entry the viewers find it by, the ``dicom-series`` entry from its OpenSearch document, its thumbnail and
its validation result. It writes only what an entity lacks and deletes nothing. The task log ends with a report:
counts, and each incomplete or failed series with its reason. A run with a failed series fails.

Then every dataset kaapana-backend keeps for a project of the run, each user's private ones included, becomes a
dataset entity of the same project: a project dataset keeps its name, a private one is named ``<name> (<username>)``
and, if Keycloak still knows its user, owned by them. A dataset entity of that name already in the project, ingest's
for example, is used as it is, owner and filing included. It contains the entity of each of its series in that
project; of a series with none there, its entities in the other projects; of a series on the platform nowhere (mapped
to no project, or without an instance in the PACS), nothing. Its ``migration-report`` entry names the last two kinds
and the dataset it came from. A link whose series has left the dataset stays. A run with a failed dataset fails. A
later run puts back what users changed on a migrated dataset in the Data view meanwhile: a member link they removed
is created again, and a dataset they renamed is created again under its old name.

- A series is complete when each of its entities has its location, the ``dicomweb``, ``dicom-series`` (with a
  thumbnail, unless its modality has none) and ``dicom-series-validation`` (with each report it names) entries. A run
  keeps nothing of an earlier one: every run looks at every series again, and tries an incomplete or failed one again.
- Each run lists every series' instances in the PACS before writing to it. A series dicom-web-filter maps but the
  PACS has no instance of gets nothing, even where it has complete entities; the report names it, and it is no
  failure.
- The validation entry is a reduced one: the old stores kept only the error and warning counts and the time of the
  validator's summary, and the HTML report.
- dicom-web-filter's mapping decides which projects see a series, as it does for the old viewer path.
- A run migrates a dataset only once it knows the entities of each of its series: one left by ``limit``, failed before
  its entity was made, or with entities in a project outside ``projects`` leaves the dataset for a later run, and the
  report names it. Datasets do not count for ``limit``.

Params (trigger form or run conf):

- ``limit``: the most series one run writes to (default: no limit); a series the run writes nothing to does not
  count. Run again for the rest.
- ``projects``: short ids of the projects this run writes in (default: all).
"""

from airflow.models import DAG
from airflow.models.param import Param
from airflow.utils.dates import days_ago
from kaapana.operators.LocalDataApiMigrationOperator import LocalDataApiMigrationOperator

args = {
    "ui_visible": False,
    "owner": "system",
    "start_date": days_ago(0),
    # A retry would repeat the whole pass; the report names what failed, and the next run repairs it.
    "retries": 0,
}

dag = DAG(
    dag_id="service-migrate-pacs-to-data-api",
    default_args=args,
    schedule_interval=None,
    concurrency=1,
    max_active_runs=1,
    tags=["service"],
    doc_md=__doc__,
    params={
        "limit": Param(
            None, type=["null", "integer"], minimum=1, description="The most series this run writes to; empty for all."
        ),
        "projects": Param(
            [],
            type="array",
            items={"type": "string"},
            description="Short ids of the projects this run writes in; empty for all.",
        ),
    },
)

migrate = LocalDataApiMigrationOperator(dag=dag)
