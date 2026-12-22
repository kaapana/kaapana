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
    await db.commit()


async def delete_chart(db: AsyncSession, chart_id: str) -> None:
    await db.execute(delete(Chart).where(Chart.id == chart_id))
    await db.commit()


async def chart_has_releases(db: AsyncSession, chart_id: str) -> bool:
    release_id = await db.scalar(select(Release.id).where(Release.chart_id == chart_id).limit(1))
    return release_id is not None


async def get_chart_with_archive(db: AsyncSession, chart_id: str) -> Chart | None:
    return await db.get(Chart, chart_id, options=[undefer(Chart.chart_archive)])


async def project_has_chart(db: AsyncSession, project_id: UUID, chart_id: str) -> bool:
    query = select(Release.id).where(Release.project_id == project_id, Release.chart_id == chart_id).limit(1)
    return await db.scalar(query) is not None


async def create_release(db: AsyncSession, release: Release) -> None:
    db.add(release)
    await db.commit()


async def set_release_failure(db: AsyncSession, release: Release, failure_reason: str) -> None:
    release.failure_reason = failure_reason
    await db.commit()
