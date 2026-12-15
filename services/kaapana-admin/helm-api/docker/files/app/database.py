from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings

# A pooled connection is checked before use, because a restart of the database closes all of them.
engine = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
async_session = async_sessionmaker(engine, expire_on_commit=False)
