"""Add versioned analysis plans, claims and verification histories.

Revision ID: 0010_analysis_workflows
Revises: 0009_cleaning_workflows
Create Date: 2026-12-11 15:34:05.606435

"""

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision = "0010_analysis_workflows"
down_revision = "0009_cleaning_workflows"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_plans",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=False),
        sa.Column("workflow_job_id", sa.Uuid(), nullable=False),
        sa.Column("source_data_version_id", sa.Uuid(), nullable=False),
        sa.Column("active_number", sa.Integer(), nullable=False),
        sa.Column(
            "input_fingerprint",
            sqlmodel.sql.sqltypes.AutoString(length=64),
            nullable=False,
        ),
        sa.CheckConstraint("active_number >= 1", name="ck_p3_plan_active_number"),
        sa.ForeignKeyConstraint(
            ["user_id", "source_data_version_id"],
            ["data_versions.user_id", "data_versions.id"],
            name="fk_p3_plan_data",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "workflow_id"],
            ["workflow_runs.user_id", "workflow_runs.id"],
            name="fk_p3_plan_workflow",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "workflow_job_id"],
            ["workflow_jobs.user_id", "workflow_jobs.id"],
            name="fk_p3_plan_job",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id",
            "id",
            "workflow_id",
            "source_data_version_id",
            name="uq_p3_plan_scope",
        ),
        sa.UniqueConstraint("user_id", "id", name="uq_analysis_plans_owner_id"),
        sa.UniqueConstraint("user_id", "workflow_job_id", name="uq_p3_plan_job"),
    )
    op.create_table(
        "analysis_plan_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=False),
        sa.Column("source_data_version_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("definition", sa.JSON(), nullable=False),
        sa.Column(
            "plan_sha256", sqlmodel.sql.sqltypes.AutoString(length=64), nullable=False
        ),
        sa.CheckConstraint("number >= 1", name="ck_p3_version_number"),
        sa.ForeignKeyConstraint(
            ["user_id", "plan_id", "workflow_id", "source_data_version_id"],
            [
                "analysis_plans.user_id",
                "analysis_plans.id",
                "analysis_plans.workflow_id",
                "analysis_plans.source_data_version_id",
            ],
            name="fk_p3_version_plan_scope",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id",
            "id",
            "workflow_id",
            "source_data_version_id",
            name="uq_p3_version_scope",
        ),
        sa.UniqueConstraint("user_id", "id", name="uq_analysis_plan_versions_owner_id"),
        sa.UniqueConstraint(
            "user_id", "plan_id", "number", name="uq_p3_version_number"
        ),
    )
    op.add_column(
        "execution_attempts",
        sa.Column("analysis_plan_version_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "execution_attempts",
        sa.Column("attempt_number", sa.Integer(), server_default="1", nullable=False),
    )
    op.add_column("execution_attempts", sa.Column("code_id", sa.Uuid(), nullable=True))
    op.alter_column(
        "execution_attempts",
        "plan_version_id",
        existing_type=mysql.CHAR(length=32),
        nullable=True,
    )
    op.create_unique_constraint(
        "uq_p3_attempt_generation",
        "execution_attempts",
        ["job_id", "generation", "attempt_number"],
    )
    op.drop_index("uq_p2_attempt_generation", table_name="execution_attempts")
    op.create_unique_constraint(
        "uq_p3_attempt_plan_id",
        "execution_attempts",
        ["user_id", "analysis_plan_version_id", "id"],
    )
    op.create_foreign_key(
        "fk_p3_attempt_plan",
        "execution_attempts",
        "analysis_plan_versions",
        ["user_id", "analysis_plan_version_id"],
        ["user_id", "id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_p3_attempt_code",
        "execution_attempts",
        "workflow_artifacts",
        ["user_id", "code_id"],
        ["user_id", "id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_p3_attempt_plan_kind",
        "execution_attempts",
        "(plan_version_id IS NOT NULL AND analysis_plan_version_id IS NULL "
        "AND attempt_number = 1 AND code_id IS NULL) OR "
        "(plan_version_id IS NULL AND analysis_plan_version_id IS NOT NULL "
        "AND attempt_number >= 1)",
    )

    op.create_table(
        "analysis_claims",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=False),
        sa.Column("plan_version_id", sa.Uuid(), nullable=False),
        sa.Column("source_data_version_id", sa.Uuid(), nullable=False),
        sa.Column("execution_attempt_id", sa.Uuid(), nullable=True),
        sa.Column(
            "claim_type", sqlmodel.sql.sqltypes.AutoString(length=16), nullable=False
        ),
        sa.Column("claim", sa.JSON(), nullable=False),
        sa.Column(
            "verification_status",
            sa.String(length=16, collation="utf8mb4_0900_bin"),
            server_default="needs_review",
            nullable=False,
        ),
        sa.Column("latest_verification_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint(
            "latest_verification_id IS NOT NULL OR verification_status = 'needs_review'",
            name="ck_p3_claim_unverified_status",
        ),
        sa.CheckConstraint(
            "verification_status IN ('passed', 'failed', 'needs_review', 'unverifiable')",
            name="ck_p3_claim_verification_status",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "plan_version_id", "execution_attempt_id"],
            [
                "execution_attempts.user_id",
                "execution_attempts.analysis_plan_version_id",
                "execution_attempts.id",
            ],
            name="fk_p3_claim_attempt",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "plan_version_id", "workflow_id", "source_data_version_id"],
            [
                "analysis_plan_versions.user_id",
                "analysis_plan_versions.id",
                "analysis_plan_versions.workflow_id",
                "analysis_plan_versions.source_data_version_id",
            ],
            name="fk_p3_claim_version_scope",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "id", name="uq_analysis_claims_owner_id"),
    )
    op.create_index(
        "ix_p3_claim_version_page",
        "analysis_claims",
        ["user_id", "plan_version_id", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_p3_claim_workflow_page",
        "analysis_claims",
        ["user_id", "workflow_id", "created_at", "id"],
        unique=False,
    )
    op.create_table(
        "claim_verifications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("claim_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column(
            "status", sa.String(length=16, collation="utf8mb4_0900_bin"), nullable=False
        ),
        sa.Column(
            "method", sqlmodel.sql.sqltypes.AutoString(length=32), nullable=False
        ),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column(
            "evidence_sha256",
            sqlmodel.sql.sqltypes.AutoString(length=64),
            nullable=True,
        ),
        sa.CheckConstraint(
            "status IN ('passed', 'failed', 'needs_review', 'unverifiable')",
            name="ck_p3_verification_status",
        ),
        sa.CheckConstraint("ordinal >= 1", name="ck_p3_verification_ordinal"),
        sa.ForeignKeyConstraint(
            ["user_id", "claim_id"],
            ["analysis_claims.user_id", "analysis_claims.id"],
            name="fk_p3_verification_claim",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "claim_id", "id", "status", name="uq_p3_verification_scope"
        ),
        sa.UniqueConstraint(
            "user_id", "claim_id", "ordinal", name="uq_p3_verification_ordinal"
        ),
    )
    op.create_foreign_key(
        "fk_p3_claim_latest_verification",
        "analysis_claims",
        "claim_verifications",
        ["user_id", "id", "latest_verification_id", "verification_status"],
        ["user_id", "claim_id", "id", "status"],
    )


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError(
            "P3 downgrade requires a live database to check for analysis records."
        )
    connection = op.get_bind()
    for query in (
        "SELECT 1 FROM analysis_plans LIMIT 1",
        "SELECT 1 FROM execution_attempts WHERE analysis_plan_version_id IS NOT NULL LIMIT 1",
    ):
        if connection.execute(sa.text(query)).first() is not None:
            raise RuntimeError(
                "P3 analysis records exist. Use an isolated P2 database instead."
            )

    op.drop_constraint(
        "fk_p3_claim_latest_verification", "analysis_claims", type_="foreignkey"
    )
    op.drop_table("claim_verifications")
    op.drop_table("analysis_claims")
    op.drop_constraint("ck_p3_attempt_plan_kind", "execution_attempts", type_="check")
    op.drop_constraint("fk_p3_attempt_code", "execution_attempts", type_="foreignkey")
    op.drop_constraint("fk_p3_attempt_plan", "execution_attempts", type_="foreignkey")
    op.drop_constraint("uq_p3_attempt_plan_id", "execution_attempts", type_="unique")
    op.create_index(
        "uq_p2_attempt_generation",
        "execution_attempts",
        ["job_id", "generation"],
        unique=True,
    )
    op.drop_constraint("uq_p3_attempt_generation", "execution_attempts", type_="unique")
    op.alter_column(
        "execution_attempts",
        "plan_version_id",
        existing_type=mysql.CHAR(length=32),
        nullable=False,
    )
    op.drop_column("execution_attempts", "code_id")
    op.drop_column("execution_attempts", "attempt_number")
    op.drop_column("execution_attempts", "analysis_plan_version_id")
    op.drop_table("analysis_plan_versions")
    op.drop_table("analysis_plans")
