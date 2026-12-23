from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.models import Chart, Release


async def get_chart(db: AsyncSession, chart_id: str) -> Chart | None:
    return await db.get(Chart, chart_id)


async def get_charts(db: AsyncSession) -> list[Chart]:
    charts = await db.scalars(select(Chart).order_by(Chart.id))
    return list(charts)


async def create_chart(db: AsyncSession, chart: Chart) -> None:
    db.add(chart)
    await db.flush()


async def delete_chart(db: AsyncSession, chart_id: str) -> None:
    await db.execute(delete(Chart).where(Chart.id == chart_id))


async def chart_has_releases(db: AsyncSession, chart_id: str) -> bool:
    release_id = await db.scalar(select(Release.id).where(Release.chart_id == chart_id).limit(1))
    return release_id is not None


async def get_chart_with_archive(db: AsyncSession, chart_id: str) -> Chart | None:
    return await db.get(Chart, chart_id, options=[undefer(Chart.chart_archive)])


async def lock_chart(db: AsyncSession, chart: Chart) -> bool:
    """Keep other requests from deleting the chart until the transaction ends.

    The result is False when the chart is no longer registered with the same file.
    """
    query = select(Chart.id).where(Chart.id == chart.id, Chart.chart_archive == chart.chart_archive)
    return await db.scalar(query.with_for_update(read=True, key_share=True)) is not None


async def project_has_chart(db: AsyncSession, project_id: UUID, chart_id: str) -> bool:
    query = select(Release.id).where(Release.project_id == project_id, Release.chart_id == chart_id).limit(1)
    return await db.scalar(query) is not None


async def get_releases(db: AsyncSession, project_id: UUID | None = None) -> list[Release]:
    query = select(Release).order_by(Release.installed_at, Release.id)
    if project_id is not None:
        query = query.where(Release.project_id == project_id)
    releases = await db.scalars(query)
    return list(releases)


async def get_release(db: AsyncSession, release_id: UUID) -> Release | None:
    return await db.get(Release, release_id)


async def release_exists(db: AsyncSession, release_id: UUID) -> bool:
    return await db.scalar(select(Release.id).where(Release.id == release_id)) is not None


async def create_release(db: AsyncSession, release: Release) -> None:
    db.add(release)
    await db.flush()


async def delete_release(db: AsyncSession, release_id: UUID) -> None:
    await db.execute(delete(Release).where(Release.id == release_id))
