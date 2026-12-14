from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Chart


async def get_chart(db: AsyncSession, chart_id: str) -> Chart | None:
    return await db.get(Chart, chart_id)


async def create_chart(db: AsyncSession, chart: Chart) -> None:
    db.add(chart)
    await db.commit()
