"""Require exact task state names, including trailing spaces."""

from alembic import op

revision = "0002_exact_status"
down_revision = "0001_dataagent"
branch_labels = None
depends_on = None


def _set_status_collation(collation: str) -> None:
    # MySQL checks the existing data when replacing the constraint in this ALTER.
    op.execute(
        "ALTER TABLE tasks DROP CHECK ck_tasks_status, "
        f"MODIFY status VARCHAR(16) CHARACTER SET utf8mb4 COLLATE {collation} "
        "NOT NULL DEFAULT 'pending', "
        "ADD CONSTRAINT ck_tasks_status CHECK "
        "(status IN ('pending','running','succeeded','failed'))"
    )


def upgrade() -> None:
    _set_status_collation("utf8mb4_0900_bin")


def downgrade() -> None:
    _set_status_collation("utf8mb4_bin")
