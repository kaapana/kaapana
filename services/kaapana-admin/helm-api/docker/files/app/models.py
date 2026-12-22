from datetime import datetime
from uuid import UUID

from sqlalchemy import JSON, DateTime, ForeignKey, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """All database tables derive from this class. Alembic reads the tables from its metadata."""


class Chart(Base):
    """A row is one registered helm chart.

    The caller chooses the id at registration. A chart has one version, so a new version of the
    same chart is registered under another id.

    The name and the version are copies of the same fields in the content, so that a query can
    filter on them without reading the JSON.
    """

    __tablename__ = "charts"

    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    version: Mapped[str]
    content: Mapped[dict] = mapped_column(JSON)
    chart_archive: Mapped[bytes] = mapped_column(deferred=True)


class Release(Base):
    """A row is one release of a chart that a user asked for.

    It is stored before helm installs it, and it stays stored when a failed install can have left objects in the
    cluster. So a row does not mean that the release runs.

    The foreign key keeps a chart from being deleted while a release of it exists.
    """

    __tablename__ = "releases"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    chart_id: Mapped[str] = mapped_column(ForeignKey("charts.id"))
    # The user chooses the name as a label, so several releases can have the same one. The id identifies the
    # release in the Helm API, and helm_release_name identifies it in the cluster.
    name: Mapped[str]
    # Helm allows at most 53 characters for the name of a release.
    helm_release_name: Mapped[str] = mapped_column(String(53), unique=True)
    namespace: Mapped[str]
    parameters: Mapped[dict] = mapped_column(JSON)
    installed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    project_id: Mapped[UUID]
