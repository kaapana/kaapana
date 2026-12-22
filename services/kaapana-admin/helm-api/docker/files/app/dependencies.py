from collections.abc import AsyncGenerator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.aii import Aii
from app.config import settings
from app.database import async_session
from app.helm import Helm


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session() as session:
        yield session


def get_helm() -> Helm:
    """The routes receive helm through this dependency, so that a test can replace it.

    The helm module does not read the settings itself, so the time limits are passed on here.
    """
    return Helm(
        change_timeout_s=settings.HELM_CHANGE_TIMEOUT_S,
        check_timeout_s=settings.HELM_CHECK_TIMEOUT_S,
        grace_s=settings.HELM_GRACE_S,
    )


def get_aii() -> Aii:
    """The routes receive AII through this dependency, so that a test can replace it.

    The AII client does not read the settings itself, so the address is passed on here.
    """
    return Aii(settings.AII_SERVICE_URL)


Database = Annotated[AsyncSession, Depends(get_db)]
HelmClient = Annotated[Helm, Depends(get_helm)]
AiiClient = Annotated[Aii, Depends(get_aii)]
