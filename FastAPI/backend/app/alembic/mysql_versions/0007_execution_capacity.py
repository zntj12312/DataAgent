"""Coordinate worker claims and retain reservations through remote teardown."""

import sqlalchemy as sa
from alembic import op

revision: str = "0007_execution_capacity"
down_revision: str = "0006_analysis_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tasks",
        sa.Column(
            "remote_capacity_held",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_index("ix_tasks_remote_capacity", "tasks", ["remote_capacity_held"])
    op.execute("INSERT INTO analysis_queue_gate (id) VALUES (2)")
    op.execute(
        """
        UPDATE tasks
        SET remote_capacity_held = TRUE
        WHERE queue_generation > 0 AND status = 'running'
          AND JSON_UNQUOTE(JSON_EXTRACT(remote_execution, '$.phase'))
              IN ('remote_submission', 'remote_execution', 'evidence_validation')
        """
    )


def downgrade() -> None:
    op.execute("DELETE FROM analysis_queue_gate WHERE id = 2")
    op.drop_index("ix_tasks_remote_capacity", table_name="tasks")
    op.drop_column("tasks", "remote_capacity_held")
