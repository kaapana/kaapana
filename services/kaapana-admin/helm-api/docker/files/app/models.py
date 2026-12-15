from datetime import datetime
from uuid import UUID

from sqlalchemy import JSON, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """All database tables derive from this class. Alembic reads the tables from its metadata."""


class Chart(Base):
    """A row is one registered helm chart.

    The caller chooses the id at registration. A chart has one version, so a new version of the
    same chart is registered under another id.
    """

    __tablename__ = "charts"

    id: Mapped[str] = mapped_column(primary_key=True)
    version: Mapped[str]
    content: Mapped[dict] = mapped_column(JSON)
    chart_archive: Mapped[bytes] = mapped_column(deferred=True)


class Release(Base):
    """A row is one installed helm release of a chart.

    The foreign key keeps a chart from being deleted while a release of it exists.
    """

    __tablename__ = "releases"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_releases_project_id_name"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    chart_id: Mapped[str] = mapped_column(ForeignKey("charts.id"))
    # The user chooses the name. Only helm_release_name identifies the release in the cluster.
    name: Mapped[str]
    # Helm allows at most 53 characters for the name of a release.
    helm_release_name: Mapped[str] = mapped_column(String(53), unique=True)
    namespace: Mapped[str]
    parameters: Mapped[dict] = mapped_column(JSON)
    installed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    project_id: Mapped[UUID]
    failure_reason: Mapped[str | None] = mapped_column(default=None)
