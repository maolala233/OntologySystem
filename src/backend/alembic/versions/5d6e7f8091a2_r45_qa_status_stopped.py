"""R45: qa_history.status 增加 stopped（用户中途停止生成也要留痕）

Revision ID: 5d6e7f8091a2
Revises: 3c4d5e6f7081
"""

from __future__ import annotations

from alembic import op

revision = "5d6e7f8091a2"
down_revision = "3c4d5e6f7081"
branch_labels = None
depends_on = None

_ENUM_OLD = "ENUM('ok','repaired','failed')"
_ENUM_NEW = "ENUM('ok','repaired','failed','stopped')"


def upgrade() -> None:
    # 2026-12-11：问答被用户停掉时，这条会话原来既不落库、也不出现在左侧历史里；
    # SSE 生成器在客户端断开时会走 stopped 分支落一条部分答案的记录（可回看）。
    op.execute(
        f"ALTER TABLE qa_history MODIFY COLUMN status {_ENUM_NEW} NOT NULL DEFAULT 'ok'"
    )


def downgrade() -> None:
    op.execute("UPDATE qa_history SET status = 'failed' WHERE status = 'stopped'")
    op.execute(
        f"ALTER TABLE qa_history MODIFY COLUMN status {_ENUM_OLD} NOT NULL DEFAULT 'ok'"
    )
