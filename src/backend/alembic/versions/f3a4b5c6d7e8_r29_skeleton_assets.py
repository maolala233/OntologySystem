"""R29: 骨架资产表 + projects.skeleton_id（非专家模式「骨架管理」）

骨架是可复用 TBox 资产；项目应用时复制成 schema 快照并锁定，构建跳过骨架提炼。
Revision ID: f3a4b5c6d7e8
Revises: d4e5f6a7b8c9
Create Date: 2026-12-02
"""
from alembic import op
import sqlalchemy as sa

revision: str = "f3a4b5c6d7e8"
down_revision: str | None = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def _table_exists(table: str) -> bool:
    row = op.get_bind().execute(
        sa.text("SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = :t"),
        {"t": table},
    ).scalar()
    return bool(row and row > 0)


def _column_exists(table: str, column: str) -> bool:
    row = op.get_bind().execute(
        sa.text("SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :t AND column_name = :c"),
        {"t": table, "c": column},
    ).scalar()
    return bool(row and row > 0)


def upgrade() -> None:
    if not _table_exists("skeleton_templates"):
        op.create_table(
            "skeleton_templates",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("name", sa.String(200), nullable=False),
            sa.Column("description", sa.String(1000), nullable=True),
            sa.Column("schema", sa.JSON(), nullable=True),
            sa.Column("class_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("relation_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("property_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("source", sa.String(32), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_skeleton_templates_owner_id", "skeleton_templates", ["owner_id"])
        op.create_index("ix_skeleton_templates_name", "skeleton_templates", ["name"])
    if not _column_exists("projects", "skeleton_id"):
        op.add_column("projects", sa.Column("skeleton_id", sa.Integer(), nullable=True))
        op.create_index("ix_projects_skeleton_id", "projects", ["skeleton_id"])


def downgrade() -> None:
    if _column_exists("projects", "skeleton_id"):
        try:
            op.drop_index("ix_projects_skeleton_id", table_name="projects")
        except Exception:  # noqa: BLE001
            pass
        op.drop_column("projects", "skeleton_id")
    if _table_exists("skeleton_templates"):
        op.drop_table("skeleton_templates")
