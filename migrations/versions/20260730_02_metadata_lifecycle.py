"""Baseline metadata tables and add knowledge index lifecycle state."""

import sqlalchemy as sa
from alembic import context, op

revision = "20260730_02"
down_revision = "20260730_01"
branch_labels = None
depends_on = None


def _create_metadata_baseline(existing_tables: set[str]) -> None:
    if "table_info" not in existing_tables:
        op.create_table(
            "table_info",
            sa.Column("id", sa.String(64), primary_key=True, comment="表编号"),
            sa.Column("name", sa.String(128), comment="表名称"),
            sa.Column("role", sa.String(32), comment="表类型(fact/dim)"),
            sa.Column("description", sa.Text(), comment="表描述"),
        )
    if "column_info" not in existing_tables:
        op.create_table(
            "column_info",
            sa.Column("id", sa.String(64), primary_key=True, comment="列编号"),
            sa.Column("name", sa.String(128), comment="列名称"),
            sa.Column("type", sa.String(64), comment="数据类型"),
            sa.Column(
                "role",
                sa.String(32),
                comment="列类型(primary_key,foreign_key,measure,dimension)",
            ),
            sa.Column("examples", sa.JSON(), comment="数据示例"),
            sa.Column("description", sa.Text(), comment="列描述"),
            sa.Column("alias", sa.JSON(), comment="列别名"),
            sa.Column("table_id", sa.String(64), comment="所属表编号"),
        )
    if "metric_info" not in existing_tables:
        op.create_table(
            "metric_info",
            sa.Column("id", sa.String(64), primary_key=True, comment="指标编码"),
            sa.Column("name", sa.String(128), comment="指标名称"),
            sa.Column("description", sa.Text(), comment="指标描述"),
            sa.Column("relevant_columns", sa.JSON(), comment="关联字段"),
            sa.Column("alias", sa.JSON(), comment="指标别名"),
        )
    if "column_metric" not in existing_tables:
        op.create_table(
            "column_metric",
            sa.Column("column_id", sa.String(64), primary_key=True, comment="列编号"),
            sa.Column("metric_id", sa.String(64), primary_key=True, comment="指标编号"),
        )


def upgrade() -> None:
    existing_tables = (
        set()
        if context.is_offline_mode()
        else set(sa.inspect(op.get_bind()).get_table_names())
    )
    _create_metadata_baseline(existing_tables)

    op.create_table(
        "knowledge_build",
        sa.Column("build_id", sa.String(64), primary_key=True),
        sa.Column("schema_version", sa.String(64), nullable=False),
        sa.Column("embedding_model", sa.String(255), nullable=False),
        sa.Column("embedding_dimensions", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column(
            "started_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("completed_at", sa.DateTime()),
        sa.Column("activated_at", sa.DateTime()),
        sa.Column("object_counts", sa.JSON(), nullable=False),
        sa.Column("failure_class", sa.String(128)),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("qdrant_collections", sa.JSON(), nullable=False),
        sa.Column("es_indices", sa.JSON(), nullable=False),
        sa.Column("validation_summary", sa.JSON()),
        sa.CheckConstraint(
            "status IN ('building', 'built', 'validated', 'active', "
            "'ready', 'failed', 'cleaned')",
            name="ck_knowledge_build_status",
        ),
    )
    op.create_table(
        "knowledge_index_state",
        sa.Column("environment", sa.String(32), primary_key=True),
        sa.Column("active_build_id", sa.String(64)),
        sa.Column("previous_build_id", sa.String(64)),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(["active_build_id"], ["knowledge_build.build_id"]),
        sa.ForeignKeyConstraint(["previous_build_id"], ["knowledge_build.build_id"]),
    )


def downgrade() -> None:
    op.drop_table("knowledge_index_state")
    op.drop_table("knowledge_build")
