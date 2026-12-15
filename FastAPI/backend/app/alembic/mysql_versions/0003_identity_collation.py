"""Use consistent case-insensitive, accent-sensitive account identifiers."""

from alembic import op

revision = "0003_identity_collation"
down_revision = "0002_exact_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE users "
        "MODIFY email VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_ci NOT NULL, "
        "MODIFY username VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_ci NOT NULL"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE users MODIFY email VARCHAR(255) NOT NULL, "
        "MODIFY username VARCHAR(64) NOT NULL"
    )
