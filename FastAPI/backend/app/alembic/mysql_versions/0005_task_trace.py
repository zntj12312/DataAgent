"""Persist a task's start request identity and stage of failure."""

import sqlalchemy as sa
from alembic import op

revision = "0005_task_trace"
down_revision = "0004_deerflow_integration"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("run_request_id", sa.Uuid(), nullable=True))
    op.add_column("tasks", sa.Column("failure_stage", sa.String(48), nullable=True))
    op.add_column("tasks", sa.Column("failure_code", sa.String(48), nullable=True))


def downgrade() -> None:
    op.drop_column("tasks", "failure_code")
    op.drop_column("tasks", "failure_stage")
    op.drop_column("tasks", "run_request_id")
