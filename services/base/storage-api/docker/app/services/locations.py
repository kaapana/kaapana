from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional
from uuid import UUID

from sqlalchemy import any_, bindparam, func, select
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import LocationORM


async def add_location(session: AsyncSession, entity_id: UUID, store_id: str, locator: Dict[str, Any]) -> None:
    """Record a location of the entity's bytes; recording one that is already there makes it the newest again."""
    # Of an entity's top stores, a download takes a name from the newest location: a prefix written again after
    # another one (the entity moved to another project and back) must win over that other one.
    await session.execute(
        insert(LocationORM)
        .values(entity_id=entity_id, store_id=store_id, locator=locator)
        .on_conflict_do_update(constraint="uq_locations_entity_store_locator", set_={"created_at": func.now()})
    )
    await session.commit()


async def list_locations(session: AsyncSession, entity_ids: Iterable[UUID]) -> List[LocationORM]:
    """The locations of the entities, oldest first."""
    result = await session.execute(
        select(LocationORM)
        # One array parameter: asyncpg binds at most 32767 parameters, ``in_`` one per id.
        .where(LocationORM.entity_id == any_(bindparam("entity_ids", list(entity_ids), ARRAY(PGUUID(as_uuid=True)))))
        .order_by(LocationORM.created_at, LocationORM.id)
    )
    return list(result.scalars())


async def get_location(session: AsyncSession, entity_id: UUID, location_id: UUID) -> Optional[LocationORM]:
    """The entity's location ``location_id``, None if the entity has no location of that id."""
    return await session.scalar(
        select(LocationORM).where(LocationORM.id == location_id, LocationORM.entity_id == entity_id)
    )
