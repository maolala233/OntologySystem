"""R41: snapshot_json 扩为 LONGTEXT（项目级映射包会超过 64KB）

Revision ID: d1e2f3a4b5c6
Revises: c0d1e2f3a4b5
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import LONGTEXT

revision = "0f1e2d3c4b5a"
down_revision = "c0d1e2f3a4b5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "data_ontology_versions",
        "snapshot_json",
        existing_type=sa.Text(),
        type_=LONGTEXT(),
        existing_nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "data_ontology_versions",
        "snapshot_json",
        existing_type=LONGTEXT(),
        type_=sa.Text(),
        existing_nullable=True,
    )
