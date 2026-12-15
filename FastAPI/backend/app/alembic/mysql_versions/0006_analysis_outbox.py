"""Persist analysis admission, delivery and execution ownership."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import DATETIME

revision = "0006_analysis_outbox"
down_revision = "0005_task_trace"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tasks",
        sa.Column("queue_generation", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column("tasks", sa.Column("queued_at", DATETIME(fsp=6)))
    op.add_column("tasks", sa.Column("execution_started_at", DATETIME(fsp=6)))
    op.add_column("tasks", sa.Column("execution_owner", sa.Uuid()))
    op.add_column("tasks", sa.Column("lease_expires_at", DATETIME(fsp=6)))
    op.create_index(
        "ix_tasks_queue_lease",
        "tasks",
        ["status", "queue_generation", "lease_expires_at"],
    )
    gate = op.create_table(
        "analysis_queue_gate", sa.Column("id", sa.Integer(), primary_key=True)
    )
    op.bulk_insert(gate, [{"id": 1}])
    op.create_table(
        "analysis_outbox",
        sa.Column(
            "task_id",
            sa.Uuid(),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", DATETIME(fsp=6), nullable=False),
        sa.Column("claim_token", sa.Uuid()),
        sa.Column("claim_until", DATETIME(fsp=6)),
        sa.Column("published_at", DATETIME(fsp=6)),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_index("ix_outbox_due", "analysis_outbox", ["next_attempt_at", "task_id"])


def downgrade() -> None:
    op.drop_table("analysis_outbox")
    op.drop_table("analysis_queue_gate")
    op.drop_index("ix_tasks_queue_lease", table_name="tasks")
    for name in (
        "lease_expires_at",
        "execution_owner",
        "execution_started_at",
        "queued_at",
        "queue_generation",
    ):
        op.drop_column("tasks", name)
