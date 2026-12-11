"""R44: sem_metrics.source_id（指标按数据源过滤）

历史 SQL 指标与桥表指标没有 owner_term_id，之前按源查询会被过滤掉，
前端「指标」页只能看到 LLM 生成的表级指标。

Revision ID: 3c4d5e6f7081
Revises: 2b3c4d5e6f70
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "3c4d5e6f7081"
down_revision = "2b3c4d5e6f70"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sem_metrics",
        sa.Column("source_id", sa.Integer(), nullable=True),
    )
    op.create_index(
        "ix_sem_metrics_source_id", "sem_metrics", ["source_id"], unique=False
    )
    # 回填：已有指标通过 owner_term 找到 term 的 source
    op.execute(
        """
        UPDATE sem_metrics m
        JOIN sem_terms t ON t.id = m.owner_term_id
        SET m.source_id = t.source_id
        WHERE m.source_id IS NULL
        """
    )


def downgrade() -> None:
    op.drop_index("ix_sem_metrics_source_id", table_name="sem_metrics")
    op.drop_column("sem_metrics", "source_id")
