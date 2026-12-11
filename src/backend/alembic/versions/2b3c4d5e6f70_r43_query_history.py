"""R43: 数据查询历史表（历史 SQL 指标来源）

Revision ID: 2b3c4d5e6f70
Revises: 1a2b3c4d5e6f
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "2b3c4d5e6f70"
down_revision = "1a2b3c4d5e6f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "data_query_history",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), nullable=False, index=True),
        sa.Column("source_id", sa.Integer(), nullable=False, index=True),
        sa.Column("sql_text", sa.Text(), nullable=False),
        sa.Column("question", sa.String(512), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("data_query_history")
