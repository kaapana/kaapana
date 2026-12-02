from datetime import datetime
from uuid import UUID

from sqlalchemy import JSON, DateTime
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Base class of the database tables. Alembic reads the tables from its metadata."""


class ApplicationVersion(Base):
    """One registered version of a helm-chart content.

    An application has no table of its own. It is derived from its versions, so that it cannot
    disagree with them.
    """

    __tablename__ = "application_versions"

    application_id: Mapped[str] = mapped_column(primary_key=True)
    version: Mapped[str] = mapped_column(primary_key=True)
    content: Mapped[dict] = mapped_column(JSON)
    chart_archive: Mapped[bytes] = mapped_column(deferred=True)
    digest: Mapped[str]
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deregistered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EnabledApplication(Base):
    __tablename__ = "enabled_applications"

    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    application_id: Mapped[str] = mapped_column(primary_key=True)
