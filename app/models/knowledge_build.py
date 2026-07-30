"""Versioned knowledge-base build and activation state models."""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class KnowledgeBuildMySQL(Base):
    """Immutable build inputs plus mutable validation and lifecycle state."""

    __tablename__ = "knowledge_build"

    build_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    schema_version: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(255), nullable=False)
    embedding_dimensions: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime)
    object_counts: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False)
    failure_class: Mapped[str | None] = mapped_column(String(128))
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    qdrant_collections: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False)
    es_indices: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False)
    validation_summary: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class KnowledgeIndexStateMySQL(Base):
    """Per-environment pointer to current and rollback-safe builds."""

    __tablename__ = "knowledge_index_state"

    environment: Mapped[str] = mapped_column(String(32), primary_key=True)
    active_build_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("knowledge_build.build_id")
    )
    previous_build_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("knowledge_build.build_id")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
