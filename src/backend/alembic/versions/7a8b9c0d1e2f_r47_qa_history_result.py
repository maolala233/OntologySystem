"""R47: qa_history 增加 result（topology.v1 统一输出契约随会话留存）

Revision ID: 7a8b9c0d1e2f
Revises: 6e7f8091a2b3
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "7a8b9c0d1e2f"
down_revision = "6e7f8091a2b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("qa_history", sa.Column("result", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("qa_history", "result")
