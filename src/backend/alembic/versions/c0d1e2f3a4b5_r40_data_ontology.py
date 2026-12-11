"""R40: 数据本体构建（独立 bounded context）

新增 data_* / sem_* 表，全部为增量建表；不改任何既有表与枚举。
Revision ID: a9b0c1d2e3f4
Revises: b1c2d3e4f5a6
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c0d1e2f3a4b5"
down_revision = "b1c2d3e4f5a6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "data_sources",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), nullable=False, index=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False, server_default="file"),
        sa.Column("dialect", sa.String(32), nullable=False, server_default="sqlite"),
        sa.Column("file_path", sa.String(512), nullable=True),
        sa.Column("dsn_encrypted", sa.Text(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="ready"),
        sa.Column("last_scan_at", sa.DateTime(), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )

    op.create_table(
        "data_catalog_tables",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "source_id",
            sa.Integer(),
            sa.ForeignKey("data_sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("schema_name", sa.String(128), nullable=False, server_default=""),
        sa.Column("table_name", sa.String(255), nullable=False),
        sa.Column("table_type", sa.String(16), nullable=False, server_default="table"),
        sa.Column("pk", sa.JSON(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=True),
        sa.Column("is_junction", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("scanned_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("source_id", "schema_name", "table_name", name="uq_data_table"),
    )

    op.create_table(
        "data_catalog_columns",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "table_id",
            sa.Integer(),
            sa.ForeignKey("data_catalog_tables.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("column_name", sa.String(255), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=True),
        sa.Column("data_type", sa.String(64), nullable=True),
        sa.Column("ordinal", sa.Integer(), nullable=True),
        sa.Column("is_nullable", sa.Boolean(), nullable=True),
        sa.Column("sample_values", sa.JSON(), nullable=True),
        sa.Column("distinct_values", sa.JSON(), nullable=True),
        sa.Column("is_unique", sa.Boolean(), nullable=True),
        sa.Column("distinct_ratio", sa.Float(), nullable=True),
        sa.Column("format", sa.String(64), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_pii", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("is_not_useful", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("fk_target_table", sa.String(255), nullable=True),
        sa.Column("fk_target_column", sa.String(255), nullable=True),
        sa.UniqueConstraint("table_id", "column_name", name="uq_data_column"),
        sa.Index("ix_data_column_table", "table_id"),
    )

    op.create_table(
        "sem_terms",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.Integer(), nullable=False, index=True),
        sa.Column("source_id", sa.Integer(), nullable=False, index=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("name_normalized", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("synonyms", sa.JSON(), nullable=True),
        sa.Column("concept_uri", sa.String(512), nullable=False),
        sa.Column("class_id", sa.Integer(), nullable=True),
        sa.Column("generation_status", sa.String(16), nullable=False, server_default="generated"),
        sa.Column("generation_note", sa.Text(), nullable=True),
        sa.Column("certified", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("project_id", "source_id", "name", name="uq_sem_term_name"),
    )

    op.create_table(
        "sem_table_terms",
        sa.Column(
            "table_id",
            sa.Integer(),
            sa.ForeignKey("data_catalog_tables.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "term_id",
            sa.String(36),
            sa.ForeignKey("sem_terms.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )

    op.create_table(
        "sem_column_attributes",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "term_id",
            sa.String(36),
            sa.ForeignKey("sem_terms.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("table_id", sa.Integer(), nullable=False, index=True),
        sa.Column("source_column", sa.String(255), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=True),
        sa.Column("datatype", sa.String(64), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("certified", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.UniqueConstraint("term_id", "table_id", "source_column", name="uq_sem_attr_column"),
    )

    op.create_table(
        "sem_relationships",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), nullable=False, index=True),
        sa.Column("source_column_id", sa.Integer(), nullable=False, index=True),
        sa.Column("target_attribute_id", sa.Integer(), nullable=False, index=True),
        sa.Column("method", sa.String(24), nullable=False, server_default="declared"),
        sa.Column("containment", sa.Float(), nullable=True),
        sa.Column("vector_distance", sa.Float(), nullable=True),
        sa.Column("join_verified", sa.Boolean(), nullable=True),
        sa.Column("rationale", sa.Text(), nullable=True),
        sa.Column("use_in_join_paths", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint(
            "source_column_id", "target_attribute_id", name="uq_sem_rel"
        ),
    )

    op.create_table(
        "sem_metrics",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), nullable=False, index=True),
        sa.Column("owner_term_id", sa.String(36), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("expression", sa.Text(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False, server_default="manual"),
        sa.Column("certified", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("project_id", "name", name="uq_sem_metric_name"),
    )

    op.create_table(
        "data_compile_runs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), nullable=False, index=True),
        sa.Column("source_id", sa.Integer(), nullable=False, index=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="running"),
        sa.Column("stages", sa.JSON(), nullable=True),
        sa.Column("stats", sa.JSON(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )

    op.create_table(
        "data_review_items",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), nullable=False, index=True),
        sa.Column("item_type", sa.String(32), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.Column("reason", sa.String(255), nullable=True),
        sa.Column("priority", sa.String(16), nullable=False, server_default="medium"),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("decided_by", sa.Integer(), nullable=True),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )

    op.create_table(
        "data_ontology_versions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), nullable=False, index=True),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False, server_default="snapshot"),
        sa.Column("snapshot_key", sa.String(512), nullable=True),
        sa.Column("snapshot_json", sa.Text(), nullable=True),
        sa.Column("checksum", sa.String(64), nullable=True),
        sa.Column("stats", sa.JSON(), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("project_id", "version_no", name="uq_data_version"),
    )

    op.create_table(
        "data_outbox_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), nullable=False, index=True),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    for table in (
        "data_outbox_events",
        "data_ontology_versions",
        "data_review_items",
        "data_compile_runs",
        "sem_metrics",
        "sem_relationships",
        "sem_column_attributes",
        "sem_table_terms",
        "sem_terms",
        "data_catalog_columns",
        "data_catalog_tables",
        "data_sources",
    ):
        op.drop_table(table)
