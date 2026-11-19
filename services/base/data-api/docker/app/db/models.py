from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class DataEntityORM(Base):
    __tablename__ = "data_entities"
    __table_args__ = (
        # fastupdate off: inserts go to the GIN entry tree and conflict (SSI) only on
        # their leaf page; pending-list inserts would conflict with the metapage
        # predicate lock that every index scan takes.
        Index(
            "ix_data_entities_alternative_identifiers",
            "alternative_identifiers",
            postgresql_using="gin",
            postgresql_with={"fastupdate": "off"},
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )
    alternative_identifiers: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    # Insertion order: a coordinate's index addresses it in the remove endpoint. The ids grow with each insert, and
    # the entity's lock keeps its writers from inserting at once.
    storage_coordinates: Mapped[list[StorageCoordinateORM]] = relationship(
        back_populates="entity",
        cascade="all, delete-orphan",
        order_by="StorageCoordinateORM.id",
    )
    metadata_entries: Mapped[list[MetadataEntryORM]] = relationship(
        back_populates="entity",
        cascade="all, delete-orphan",
    )
    outgoing_links: Mapped[list[EntityLinkORM]] = relationship(
        "EntityLinkORM",
        foreign_keys="EntityLinkORM.source_id",
        back_populates="source",
        cascade="all, delete",
        passive_deletes=True,
    )
    incoming_links: Mapped[list[EntityLinkORM]] = relationship(
        "EntityLinkORM",
        foreign_keys="EntityLinkORM.target_id",
        back_populates="target",
        cascade="all, delete",
        passive_deletes=True,
    )


class StorageCoordinateORM(Base):
    __tablename__ = "storage_coordinates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entity_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("data_entities.id", ondelete="CASCADE"),
        index=True,
    )

    type: Mapped[str] = mapped_column(String(32), nullable=False)

    # Store type-specific details as JSON so we don't overfit the schema early.
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    entity: Mapped[DataEntityORM] = relationship(back_populates="storage_coordinates")


class EntityLinkORM(Base):
    __tablename__ = "entity_links"
    __table_args__ = (
        UniqueConstraint("source_id", "target_id", "link_type", name="uq_entity_links_triple"),
        CheckConstraint("source_id <> target_id", name="ck_entity_links_no_self_loop"),
        Index("ix_entity_links_source_type_target", "source_id", "link_type", "target_id"),
        Index("ix_entity_links_target_type_source", "target_id", "link_type", "source_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    source_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("data_entities.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("data_entities.id", ondelete="CASCADE"),
        nullable=False,
    )
    link_type: Mapped[str] = mapped_column(String(64), nullable=False)
    properties: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    source: Mapped[DataEntityORM] = relationship(
        "DataEntityORM",
        foreign_keys=[source_id],
        back_populates="outgoing_links",
    )
    target: Mapped[DataEntityORM] = relationship(
        "DataEntityORM",
        foreign_keys=[target_id],
        back_populates="incoming_links",
    )


class MetadataEntryORM(Base):
    __tablename__ = "metadata_entries"
    __table_args__ = (UniqueConstraint("entity_id", "key", name="uq_metadata_entries_entity_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entity_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("data_entities.id", ondelete="CASCADE"),
        index=True,
    )

    key: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    entity: Mapped[DataEntityORM] = relationship(back_populates="metadata_entries")
    # Insertion order, so every answer lists them alike.
    artifacts: Mapped[list[ArtifactORM]] = relationship(
        back_populates="metadata_entry",
        cascade="all, delete-orphan",
        order_by="ArtifactORM.id",
    )


class ArtifactORM(Base):
    __tablename__ = "artifacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    metadata_entry_id: Mapped[int] = mapped_column(
        ForeignKey("metadata_entries.id", ondelete="CASCADE"),
        index=True,
    )

    artifact_id: Mapped[str] = mapped_column(String(255), nullable=False)
    filename: Mapped[str | None] = mapped_column(String(512), nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # The file's name in its key's folder, generated by the service and never part of an answer.
    # None: uploaded before such names, the file is named after artifact_id.
    stored_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    metadata_entry: Mapped[MetadataEntryORM] = relationship(back_populates="artifacts")


class MetadataSchemaORM(Base):
    __tablename__ = "metadata_schemas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    schema: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
