"""R48: projects.graph_version for snapshot/cursor/cache invalidation.

Revision ID: 8b9c0d1e2f3a
Revises: 7a8b9c0d1e2f
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "8b9c0d1e2f3a"
down_revision = "7a8b9c0d1e2f"
branch_labels = None
depends_on = None


def _column_exists(table: str, column: str) -> bool:
    row = op.get_bind().execute(
        sa.text(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": column},
    ).scalar()
    return bool(row)


def upgrade() -> None:
    if not _column_exists("projects", "graph_version"):
        op.add_column(
            "projects",
            sa.Column("graph_version", sa.BigInteger(), nullable=False, server_default="1"),
        )


def downgrade() -> None:
    # Keep the column on application rollback: old releases ignore it and
    # dropping it would discard generations needed by newer cursors.
    pass
