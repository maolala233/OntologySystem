"""R28: review_items.item_type 增加 schema_change —— 增量骨架演化审核项

语义：文档新增/修改后与已有骨架冲突（父类/定义/关系端点变化），或文档删除后
仅由该文档支撑的元素待确认移除；人工确认后才应用，避免破坏骨架稳定性。

Revision ID: d4e5f6a7b8c9
Revises: e2f3a4b5c6d7
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa

revision: str = "d4e5f6a7b8c9"
down_revision: str | None = "e2f3a4b5c6d7"
branch_labels = None
depends_on = None

_OLD = ("entity_merge", "new_class", "new_predicate", "low_confidence_entity",
        "low_confidence_relation", "conflict_value", "conflict_type",
        "conflict_relationship", "missing_evidence", "conflict_axiom",
        "axiom_suggestion", "schema_match_suggestion", "cq_suggestion",
        "mapping_issue")
_NEW = _OLD + ("schema_change",)


def _column_exists(table: str, column: str) -> bool:
    row = op.get_bind().execute(
        sa.text("SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :t AND column_name = :c"),
        {"t": table, "c": column},
    ).scalar()
    return bool(row and row > 0)


def upgrade() -> None:
    op.alter_column(
        "review_items", "item_type",
        existing_type=sa.Enum(*_OLD, name="review_item_type"),
        type_=sa.Enum(*_NEW, name="review_item_type"),
        existing_nullable=False,
    )
    if not _column_exists("projects", "schema_locked"):
        op.add_column("projects", sa.Column("schema_locked", sa.Boolean(),
                                            nullable=False, server_default=sa.text("0")))
    if not _column_exists("projects", "schema_locked_at"):
        op.add_column("projects", sa.Column("schema_locked_at", sa.DateTime(), nullable=True))
    if not _column_exists("projects", "schema_locked_by"):
        op.add_column("projects", sa.Column("schema_locked_by", sa.Integer(), nullable=True))
    if not _column_exists("projects", "schema_lock_source"):
        op.add_column("projects", sa.Column("schema_lock_source", sa.String(32), nullable=True))


def downgrade() -> None:
    for col in ("schema_lock_source", "schema_locked_by", "schema_locked_at", "schema_locked"):
        if _column_exists("projects", col):
            op.drop_column("projects", col)
    op.alter_column(
        "review_items", "item_type",
        existing_type=sa.Enum(*_NEW, name="review_item_type"),
        type_=sa.Enum(*_OLD, name="review_item_type"),
        existing_nullable=False,
    )
