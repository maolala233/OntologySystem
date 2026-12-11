"""R42: Term 家族表 + 扩展表标记

Revision ID: 1a2b3c4d5e6f
Revises: 0f1e2d3c4b5a
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "1a2b3c4d5e6f"
down_revision = "0f1e2d3c4b5a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "data_catalog_tables",
        sa.Column("extension_of_table_id", sa.Integer(), nullable=True),
    )
    op.create_table(
        "sem_term_families",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), nullable=False, index=True),
        sa.Column("source_id", sa.Integer(), nullable=False, index=True),
        sa.Column("schema_name", sa.String(128), nullable=False, server_default=""),
        sa.Column("prefix", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "sem_term_family_members",
        sa.Column(
            "family_id",
            sa.Integer(),
            sa.ForeignKey("sem_term_families.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "table_id",
            sa.Integer(),
            sa.ForeignKey("data_catalog_tables.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("term_id", sa.String(36), nullable=True),
        sa.Column("base_name", sa.String(255), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("sem_term_family_members")
    op.drop_table("sem_term_families")
    op.drop_column("data_catalog_tables", "extension_of_table_id")
