from uuid import UUID

from sqlalchemy import delete, func, select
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


async def count_releases_of_content(db: AsyncSession, project_id: UUID, content_name: str) -> int:
    query = (
        select(func.count())
        .select_from(Release)
        .join(Chart, Chart.id == Release.chart_id)
        .where(Release.project_id == project_id, Chart.content["name"].as_string() == content_name)
    )
    return await db.scalar(query) or 0


async def release_name_exists(db: AsyncSession, project_id: UUID, name: str) -> bool:
    release_id = await db.scalar(
        select(Release.id).where(Release.project_id == project_id, Release.name == name).limit(1)
    )
    return release_id is not None


async def create_release(db: AsyncSession, release: Release) -> None:
    db.add(release)
    await db.commit()


async def set_release_failure(db: AsyncSession, release: Release, failure_reason: str) -> None:
    release.failure_reason = failure_reason
    await db.commit()


async def lock_project_content(db: AsyncSession, project_id: UUID, content_name: str) -> None:
    """Hold a lock until the end of the transaction, so that one install at a time checks the limits of a chart.

    Postgres only. The unit tests run on SQLite, which has no advisory locks.
    """
    if db.get_bind().dialect.name == "postgresql":
        key = func.hashtextextended(f"{project_id}/{content_name}", 0)
        await db.execute(select(func.pg_advisory_xact_lock(key)))
