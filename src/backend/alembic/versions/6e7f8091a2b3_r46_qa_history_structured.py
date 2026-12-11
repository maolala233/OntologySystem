"""R46: qa_history 增加 structured（结构化问答的步骤 / SQL / 结果表随会话留存）

Revision ID: 6e7f8091a2b3
Revises: 5d6e7f8091a2

为什么需要：结构化问答的答案卡（过程 → SQL → 结果表）原来只活在前端内存里，
`qa_history` 只存了问答文本与一条 tool_query 引用。于是点开历史会话回看时，
卡片退化成"结论 + 溯源引用"，过程、SQL、结果表全没了（2026-12-11 用户反馈）。
这里把这部分结构化结果整体存 JSON，回看时原样渲染。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "6e7f8091a2b3"
down_revision = "5d6e7f8091a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("qa_history", sa.Column("structured", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("qa_history", "structured")
