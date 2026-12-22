import socket

from asyncpg import CannotConnectNowError, TooManyConnectionsError
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings

# A pooled connection is checked before use, because a restart of the database closes all of them.
engine = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
async_session = async_sessionmaker(engine, expire_on_commit=False)

# All these errors are needed. SQLAlchemy raises its own errors when an open connection breaks. It does not wrap the
# errors that Python and asyncpg raise when a connection cannot be opened. CannotConnectNowError means that Postgres
# is still starting. TooManyConnectionsError means that Postgres has no free connection, and PoolTimeoutError means
# the same for the pool of this service.
UNREACHABLE_ERRORS = (
    InterfaceError,
    OperationalError,
    ConnectionError,
    TimeoutError,
    socket.gaierror,
    CannotConnectNowError,
    TooManyConnectionsError,
    PoolTimeoutError,
)
