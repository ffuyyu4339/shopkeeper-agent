"""Create tenant-scoped access control tables."""

import sqlalchemy as sa
from alembic import op

revision = "20260730_01"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "access_tenant",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_key", sa.String(128), nullable=False, unique=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_table(
        "access_subject",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.Column("issuer", sa.String(255), nullable=False),
        sa.Column("external_subject", sa.String(255), nullable=False),
        sa.Column("display_name", sa.String(128)),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["access_tenant.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint(
            "issuer", "external_subject", name="uq_access_subject_identity"
        ),
        sa.UniqueConstraint("id", "tenant_id", name="uq_access_subject_tenant"),
    )
    op.create_table(
        "access_role",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("scopes", sa.JSON(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["access_tenant.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("tenant_id", "name", name="uq_access_role_tenant_name"),
        sa.UniqueConstraint("id", "tenant_id", name="uq_access_role_tenant"),
    )
    op.create_table(
        "access_subject_role",
        sa.Column("subject_id", sa.String(36), primary_key=True),
        sa.Column("role_id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.ForeignKeyConstraint(
            ["subject_id", "tenant_id"],
            ["access_subject.id", "access_subject.tenant_id"],
            ondelete="CASCADE",
            name="fk_subject_role_subject_tenant",
        ),
        sa.ForeignKeyConstraint(
            ["role_id", "tenant_id"],
            ["access_role.id", "access_role.tenant_id"],
            ondelete="CASCADE",
            name="fk_subject_role_role_tenant",
        ),
    )
    op.create_table(
        "access_grant",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.Column("role_id", sa.String(36), nullable=False),
        sa.Column("resource_type", sa.String(16), nullable=False),
        sa.Column("resource_id", sa.String(255), nullable=False),
        sa.Column("action", sa.String(16), nullable=False, server_default="query"),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["role_id", "tenant_id"],
            ["access_role.id", "access_role.tenant_id"],
            ondelete="CASCADE",
            name="fk_access_grant_role_tenant",
        ),
        sa.UniqueConstraint(
            "role_id",
            "resource_type",
            "resource_id",
            "action",
            name="uq_access_grant_exact",
        ),
        sa.CheckConstraint(
            "resource_type IN ('table', 'column', 'metric')",
            name="ck_access_grant_resource_type",
        ),
        sa.CheckConstraint("action = 'query'", name="ck_access_grant_action"),
        sa.CheckConstraint(
            "resource_id NOT LIKE '%*%'", name="ck_access_grant_no_wildcard"
        ),
    )


def downgrade() -> None:
    op.drop_table("access_grant")
    op.drop_table("access_subject_role")
    op.drop_table("access_role")
    op.drop_table("access_subject")
    op.drop_table("access_tenant")
