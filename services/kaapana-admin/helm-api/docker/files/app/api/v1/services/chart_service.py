from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud
from app.api.v1.services.chart_validation import validate_chart_file
from app.api.v1.services.errors import ChartAlreadyRegisteredError, ChartInUseError, ChartNotFoundError
from app.helm import Helm
from app.models import Chart
from app.schemas import HelmChartContent, RegisteredChart


async def get_charts(db: AsyncSession) -> list[RegisteredChart]:
    charts = await crud.get_charts(db)
    return [_to_registered_chart(chart) for chart in charts]


async def get_chart(db: AsyncSession, chart_id: str) -> RegisteredChart:
    chart = await crud.get_chart(db, chart_id)
    if chart is None:
        raise ChartNotFoundError(chart_id)
    return _to_registered_chart(chart)


async def register_chart(db: AsyncSession, helm: Helm, chart_id: str, chart_bytes: bytes) -> RegisteredChart:
    if await crud.get_chart(db, chart_id) is not None:
        raise ChartAlreadyRegisteredError(chart_id)

    chart_content = await validate_chart_file(chart_bytes, helm)
    chart = Chart(
        id=chart_id,
        name=chart_content.name,
        version=chart_content.version,
        content=chart_content.model_dump(mode="json", exclude_unset=True),
        chart_archive=chart_bytes,
    )

    try:
        await crud.create_chart(db, chart)
    except IntegrityError:
        await db.rollback()
        if await crud.get_chart(db, chart_id) is not None:
            raise ChartAlreadyRegisteredError(chart_id) from None
        raise

    return _to_registered_chart(chart)


async def unregister_chart(db: AsyncSession, chart_id: str) -> None:
    if await crud.get_chart(db, chart_id) is None:
        raise ChartNotFoundError(chart_id)
    if await crud.chart_has_releases(db, chart_id):
        raise ChartInUseError(chart_id)

    try:
        await crud.delete_chart(db, chart_id)
    except IntegrityError:
        await db.rollback()
        raise ChartInUseError(chart_id) from None


def _to_registered_chart(chart: Chart) -> RegisteredChart:
    return RegisteredChart(
        id=chart.id,
        version=chart.version,
        content=HelmChartContent.model_validate(chart.content),
    )
