from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base class of the database tables. Alembic reads the tables from its metadata."""
