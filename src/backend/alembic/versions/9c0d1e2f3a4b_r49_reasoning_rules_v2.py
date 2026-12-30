"""R49: versioned unified reasoning rule table (rule.v2).

Revision ID: 9c0d1e2f3a4b
Revises: 8b9c0d1e2f3a
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "9c0d1e2f3a4b"
down_revision = "8b9c0d1e2f3a"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    if _has_table("reasoning_rules_v2"):
        return
    op.create_table(
        "reasoning_rules_v2",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("rule_key", sa.String(160), nullable=False, server_default=""),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("origin", sa.String(32), nullable=False, server_default="manual"),
        sa.Column("state", sa.String(24), nullable=False, server_default="candidate"),
        sa.Column("name", sa.String(255), nullable=False, server_default=""),
        sa.Column("spec", sa.JSON(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False,
                  server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=False,
                  server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.UniqueConstraint("project_id", "fingerprint", name="uk_reasoning_rule_v2_fp"),
    )
    op.create_index("ix_reasoning_rules_v2_project_id", "reasoning_rules_v2", ["project_id"])
    op.create_index("ix_reasoning_rules_v2_fingerprint", "reasoning_rules_v2", ["fingerprint"])


def downgrade() -> None:
    # Only drop the new table; legacy ontology_rules and graph data are untouched.
    if _has_table("reasoning_rules_v2"):
        op.drop_table("reasoning_rules_v2")
