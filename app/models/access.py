"""Tenant, subject, role and exact data grant ORM models."""

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class AccessTenantMySQL(Base):
    __tablename__ = "access_tenant"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class AccessSubjectMySQL(Base):
    __tablename__ = "access_subject"
    __table_args__ = (
        UniqueConstraint(
            "issuer", "external_subject", name="uq_access_subject_identity"
        ),
        UniqueConstraint("id", "tenant_id", name="uq_access_subject_tenant"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("access_tenant.id", ondelete="CASCADE"), nullable=False
    )
    issuer: Mapped[str] = mapped_column(String(255), nullable=False)
    external_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(128))
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class AccessRoleMySQL(Base):
    __tablename__ = "access_role"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_access_role_tenant_name"),
        UniqueConstraint("id", "tenant_id", name="uq_access_role_tenant"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("access_tenant.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    scopes: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class AccessSubjectRoleMySQL(Base):
    __tablename__ = "access_subject_role"
    __table_args__ = (
        ForeignKeyConstraint(
            ["subject_id", "tenant_id"],
            ["access_subject.id", "access_subject.tenant_id"],
            ondelete="CASCADE",
            name="fk_subject_role_subject_tenant",
        ),
        ForeignKeyConstraint(
            ["role_id", "tenant_id"],
            ["access_role.id", "access_role.tenant_id"],
            ondelete="CASCADE",
            name="fk_subject_role_role_tenant",
        ),
    )

    subject_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    role_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)


class AccessGrantMySQL(Base):
    __tablename__ = "access_grant"
    __table_args__ = (
        ForeignKeyConstraint(
            ["role_id", "tenant_id"],
            ["access_role.id", "access_role.tenant_id"],
            ondelete="CASCADE",
            name="fk_access_grant_role_tenant",
        ),
        UniqueConstraint(
            "role_id",
            "resource_type",
            "resource_id",
            "action",
            name="uq_access_grant_exact",
        ),
        CheckConstraint(
            "resource_type IN ('table', 'column', 'metric')",
            name="ck_access_grant_resource_type",
        ),
        CheckConstraint("action = 'query'", name="ck_access_grant_action"),
        CheckConstraint(
            "resource_id NOT LIKE '%*%'", name="ck_access_grant_no_wildcard"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    role_id: Mapped[str] = mapped_column(String(36), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(16), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(255), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False, default="query")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
