"""Keep derived report and CQ metadata off the graph write path."""
from alembic import op
import sqlalchemy as sa

revision = "ad1e2f3a4b5c"
down_revision = "9c0d1e2f3a4b"
branch_labels = depends_on = None


def upgrade():
    op.create_table("project_build_artifacts",
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("graph_version", sa.BigInteger()),
        sa.Column("report", sa.JSON()),
        sa.Column("cq_cache", sa.JSON()))


def downgrade():
    op.drop_table("project_build_artifacts")
