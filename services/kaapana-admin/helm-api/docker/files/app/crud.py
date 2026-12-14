from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Chart, Release


async def get_chart(db: AsyncSession, chart_id: str) -> Chart | None:
    return await db.get(Chart, chart_id)


async def get_charts(db: AsyncSession) -> list[Chart]:
    charts = await db.scalars(select(Chart).order_by(Chart.id))
    return list(charts)


async def create_chart(db: AsyncSession, chart: Chart) -> None:
    db.add(chart)
    await db.commit()


async def delete_chart(db: AsyncSession, chart_id: str) -> None:
    await db.execute(delete(Chart).where(Chart.id == chart_id))
    await db.commit()


async def chart_has_releases(db: AsyncSession, chart_id: str) -> bool:
    release_id = await db.scalar(select(Release.id).where(Release.chart_id == chart_id).limit(1))
    return release_id is not None
