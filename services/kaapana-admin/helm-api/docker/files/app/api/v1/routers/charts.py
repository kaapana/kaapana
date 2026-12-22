from typing import Annotated

from fastapi import APIRouter, File, Form, UploadFile, status

from app.api.v1.services import chart_service
from app.config import settings
from app.dependencies import Database, HelmClient
from app.schemas import ChartId, ErrorDetail, RegisteredChart

router = APIRouter(tags=["Charts"])

NewChartId = Annotated[
    ChartId,
    Form(description="Chosen by the caller. Lowercase letters, digits, dots, underscores and hyphens."),
]
ChartFile = Annotated[
    UploadFile,
    File(description="A tar.gz file that holds exactly `helm-chart-content.json` and the `chart/` folder at its root."),
]

CHART_NOT_FOUND = {"model": ErrorDetail, "description": "No chart with this id is registered."}
DATABASE_UNREACHABLE = {"model": ErrorDetail, "description": "The database does not answer."}


@router.get("/charts", responses={status.HTTP_503_SERVICE_UNAVAILABLE: DATABASE_UNREACHABLE})
async def get_charts(db: Database) -> list[RegisteredChart]:
    """Get all registered charts, ordered by id. The answer holds the content of each chart, not its file."""
    return await chart_service.get_charts(db)


@router.get(
    "/charts/{chart_id}",
    responses={
        status.HTTP_404_NOT_FOUND: CHART_NOT_FOUND,
        status.HTTP_503_SERVICE_UNAVAILABLE: DATABASE_UNREACHABLE,
    },
)
async def get_chart(chart_id: ChartId, db: Database) -> RegisteredChart:
    """Get one registered chart. The answer holds the content of the chart, not its file."""
    return await chart_service.get_chart(db, chart_id)


@router.post(
    "/charts",
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": ErrorDetail,
            "description": "The chart file is invalid. The detail says why.",
        },
        status.HTTP_409_CONFLICT: {"model": ErrorDetail, "description": "A chart with this id is already registered."},
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ErrorDetail,
            "description": "Helm could not check the chart, or the database does not answer.",
        },
    },
)
async def register_chart(
    chart_id: NewChartId, chart_file: ChartFile, db: Database, helm: HelmClient
) -> RegisteredChart:
    """Register a chart under an id. The Extension Manager calls this.

    The tar.gz file holds exactly `helm-chart-content.json` and the folder `chart` at its root.
    The Helm API first answers 409 if the id is taken. Then it checks the file in this order and answers 400
    at the first check that fails: a readable tar.gz file within the limits, only files and folders, no paths
    that lead out of it or cannot be created, entries at the root, schema of `helm-chart-content.json`,
    `values.yaml` of the chart, the parameters, `helm lint`. The answer names all problems of the schema or of
    the parameters at once.
    Helm gets the defaults of the parameters and the values of the platform, with an example release and project.

    An id can be registered only once, also when the same file is sent again.
    """
    chart_bytes = await chart_file.read(settings.MAX_CHART_FILE_BYTES + 1)
    return await chart_service.register_chart(db, helm, chart_id, chart_bytes)


@router.delete(
    "/charts/{chart_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_404_NOT_FOUND: CHART_NOT_FOUND,
        status.HTTP_409_CONFLICT: {"model": ErrorDetail, "description": "Releases of the chart exist."},
        status.HTTP_503_SERVICE_UNAVAILABLE: DATABASE_UNREACHABLE,
    },
)
async def unregister_chart(chart_id: ChartId, db: Database) -> None:
    """Unregister a chart. The Extension Manager calls this. It fails while releases of the chart exist."""
    await chart_service.unregister_chart(db, chart_id)
