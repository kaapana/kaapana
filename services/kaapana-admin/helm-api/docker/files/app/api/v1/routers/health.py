import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Health"])


@router.get("/health")
async def health() -> dict[str, str]:
    """Report that the service is up."""
    return {"status": "ok"}


@router.get("/health/db", responses={503: {"description": "The database does not answer."}})
async def database_health(db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    """Report that the service reaches its database."""
    try:
        await db.execute(text("SELECT 1"))
    except Exception as error:
        logger.exception("The database health check failed.")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "The database does not answer.") from error
    return {"status": "ok"}
