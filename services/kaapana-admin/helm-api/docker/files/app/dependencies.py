from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession

from app.aii import Aii
from app.database import async_session
from app.helm import Helm


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session() as session:
        yield session


def get_helm() -> Helm:
    """The routes receive helm through this dependency, so that a test can replace it."""
    return Helm()


def get_aii() -> Aii:
    """The routes receive AII through this dependency, so that a test can replace it."""
    return Aii()
