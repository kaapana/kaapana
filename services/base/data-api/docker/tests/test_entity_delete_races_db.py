"""An entity deleted while another request writes it or its links: the answers a serial order gives, never a 500.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
import tokens
from app.api.v1.endpoints import entities, links
from app.api.v1.endpoints.helpers import pg_sqlstate
from app.db.models import DataEntityORM, EntityLinkORM
from app.models.domain import EntityLinkCreate
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
ADMIN = tokens.admin_access()

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the entity delete race tests",
)


@pytest_asyncio.fixture
async def ctx():
    """Session factory and two entities, the first linked to the second; removed afterwards."""
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    ids = [uuid4(), uuid4()]
    async with factory() as session:
        session.add_all([DataEntityORM(id=entity_id) for entity_id in ids])
        await session.flush()
        session.add(EntityLinkORM(source_id=ids[0], target_id=ids[1], link_type="contains"))
        await session.commit()
    yield factory, ids
    async with factory() as session:
        await session.execute(delete(DataEntityORM).where(DataEntityORM.id.in_(ids)))
        await session.commit()
    await engine.dispose()


async def _exists(factory, entity_id) -> bool:
    async with factory() as session:
        return await session.scalar(select(DataEntityORM.id).where(DataEntityORM.id == entity_id)) is not None


async def _waits_for_a_lock(factory, pid: int) -> bool:
    waiting = text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND NOT granted")
    for _ in range(40):
        async with factory() as session:
            if await session.scalar(waiting, {"pid": pid}):
                return True
        await asyncio.sleep(0.05)
    return False


async def _paused_delete(factory, entity_id):
    """Starts deleting the entity and holds the delete right before its DELETE; set the event to let it go on."""
    db, paused, go_on = factory(), asyncio.Event(), asyncio.Event()
    orm_delete = db.delete

    async def delete_when_told(instance) -> None:
        paused.set()
        await go_on.wait()
        await orm_delete(instance)

    db.delete = delete_when_told
    task = asyncio.create_task(entities.delete_entity(entity_id, access=ADMIN, db=db))
    await paused.wait()
    return task, go_on, db


@pytest.mark.asyncio
async def test_an_entity_delete_locks_its_links_before_it_deletes(ctx) -> None:
    factory, (entity_id, _) = ctx
    async with factory() as session:
        link_id = await session.scalar(select(EntityLinkORM.id).where(EntityLinkORM.source_id == entity_id))
    task, go_on, db = await _paused_delete(factory, entity_id)
    try:
        async with factory() as other:
            with pytest.raises(DBAPIError) as exc:
                await other.execute(
                    select(EntityLinkORM.id).where(EntityLinkORM.id == link_id).with_for_update(nowait=True)
                )
    finally:
        go_on.set()
        response = await task
        await db.close()
    assert pg_sqlstate(exc.value) == "55P03"  # lock_not_available
    assert response.status_code == 204


@pytest.mark.asyncio
async def test_a_link_to_an_entity_being_deleted_waits_and_then_finds_it_gone(ctx) -> None:
    # Created meanwhile, the delete's cascade would meet it outside the order the delete locked the others in.
    factory, (entity_id, peer) = ctx
    task, go_on, db = await _paused_delete(factory, entity_id)
    try:
        async with factory() as creator:
            pid = await creator.scalar(select(func.pg_backend_pid()))
            link = EntityLinkCreate(target_id=entity_id, link_type="new")
            create = asyncio.create_task(links.create_link(peer, link, access=ADMIN, db=creator))
            waited = await _waits_for_a_lock(factory, pid)
            go_on.set()
            [outcome] = await asyncio.gather(create, return_exceptions=True)
    finally:
        go_on.set()
        await task
        await db.close()
    assert waited, "the link was created while the delete held the entity's links"
    assert isinstance(outcome, HTTPException) and outcome.status_code == 404, outcome


@pytest.mark.asyncio
async def test_entities_that_all_link_to_each_other_can_be_deleted_at_once(ctx) -> None:
    factory, _ = ctx

    async def delete_one(entity_id) -> int:
        async with factory() as db:
            return (await entities.delete_entity(entity_id, access=ADMIN, db=db)).status_code

    for _ in range(10):
        ids = [uuid4() for _ in range(5)]
        async with factory() as session:
            session.add_all([DataEntityORM(id=entity_id) for entity_id in ids])
            await session.flush()
            session.add_all(
                [EntityLinkORM(source_id=a, target_id=b, link_type="ref") for a in ids for b in ids if a != b]
            )
            await session.commit()
        assert await asyncio.gather(*(delete_one(entity_id) for entity_id in ids)) == [204] * 5


@pytest.mark.asyncio
async def test_a_link_whose_end_is_deleted_right_after_its_commit_is_still_answered(ctx) -> None:
    factory, (source, target) = ctx
    async with factory() as db:
        commit = db.commit

        async def commit_then_delete_the_target() -> None:
            await commit()
            async with factory() as rival:
                await rival.execute(delete(DataEntityORM).where(DataEntityORM.id == target))
                await rival.commit()

        db.commit = commit_then_delete_the_target
        link = await links.create_link(
            source, EntityLinkCreate(target_id=target, link_type="related"), access=ADMIN, db=db
        )
    assert (link.source_id, link.target_id, link.link_type) == (source, target, "related")
    assert link.created_at is not None
    assert not await _exists(factory, target)
