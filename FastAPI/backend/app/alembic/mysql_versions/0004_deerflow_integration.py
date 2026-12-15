"""Add nullable A4 task scope and private remote execution metadata."""

import sqlalchemy as sa
from alembic import op

revision = "0004_deerflow_integration"
down_revision = "0003_identity_collation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("analysis_options", sa.JSON(), nullable=True))
    op.add_column("tasks", sa.Column("remote_execution", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("tasks", "remote_execution")
    op.drop_column("tasks", "analysis_options")
