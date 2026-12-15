"""Add report templates and generated report version history.

Revision ID: 0011_report_templates
Revises: 0010_analysis_workflows
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "0011_report_templates"
down_revision = "0010_analysis_workflows"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_p4_job_scope", "workflow_jobs", ["user_id", "id", "workflow_id"]
    )
    op.create_table(
        "report_templates",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("source_document_id", sa.Uuid(), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=False),
        sa.Column("display_name", sa.String(160), nullable=False),
        sa.Column(
            "template_type", sa.String(24, collation="utf8mb4_0900_bin"), nullable=False
        ),
        sa.Column(
            "output_format", sa.String(4, collation="utf8mb4_0900_bin"), nullable=False
        ),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("active_version", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "template_type IN ('historical_report', 'blank_template')",
            name="ck_p4_template_type",
        ),
        sa.CheckConstraint(
            "output_format IN ('docx', 'xlsx')", name="ck_p4_template_format"
        ),
        sa.CheckConstraint("active_version >= 1", name="ck_p4_template_active_version"),
        sa.ForeignKeyConstraint(
            ["user_id", "source_document_id"],
            ["source_documents.user_id", "source_documents.id"],
            name="fk_p4_template_source",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "workflow_id"],
            ["workflow_runs.user_id", "workflow_runs.id"],
            name="fk_p4_template_workflow",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "id", name="uq_report_templates_owner_id"),
    )
    op.create_index(
        "ix_p4_template_owner_created",
        "report_templates",
        ["user_id", "created_at", "id"],
    )
    op.create_table(
        "report_template_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("template_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("spec", sa.JSON(), nullable=False),
        sa.Column("spec_sha256", sa.String(64), nullable=True),
        sa.Column("historical_facts", sa.JSON(), nullable=False),
        sa.Column("diagnostics", sa.JSON(), nullable=False),
        sa.Column(
            "status", sa.String(16, collation="utf8mb4_0900_bin"), nullable=False
        ),
        sa.Column("confirmed_at", mysql.DATETIME(fsp=6), nullable=True),
        sa.CheckConstraint("version >= 1", name="ck_p4_template_version_number"),
        sa.CheckConstraint(
            "status IN ('pending', 'draft', 'confirmed', 'failed')",
            name="ck_p4_template_version_status",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "template_id"],
            ["report_templates.user_id", "report_templates.id"],
            name="fk_p4_template_version_template",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "id", name="uq_report_template_versions_owner_id"
        ),
        sa.UniqueConstraint("template_id", "version", name="uq_p4_template_version"),
    )
    op.create_table(
        "generated_reports",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("data_version_id", sa.Uuid(), nullable=False),
        sa.Column("analysis_plan_version_id", sa.Uuid(), nullable=False),
        sa.Column("template_version_id", sa.Uuid(), nullable=False),
        sa.Column("series_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("parent_id", sa.Uuid(), nullable=True),
        sa.Column(
            "status", sa.String(16, collation="utf8mb4_0900_bin"), nullable=False
        ),
        sa.Column("claim_snapshot", sa.JSON(), nullable=False),
        sa.Column("request_goal", sa.String(2000), nullable=False),
        sa.Column("evidence_sha256", sa.String(64), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("published_at", mysql.DATETIME(fsp=6), nullable=True),
        sa.Column("failure_code", sa.String(64), nullable=True),
        sa.CheckConstraint("version >= 1", name="ck_p4_report_version"),
        sa.CheckConstraint(
            "status IN ('pending', 'published', 'failed')", name="ck_p4_report_status"
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "workflow_id"],
            ["workflow_runs.user_id", "workflow_runs.id"],
            name="fk_p4_report_workflow",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "data_version_id"],
            ["data_versions.user_id", "data_versions.id"],
            name="fk_p4_report_data",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "template_version_id"],
            ["report_template_versions.user_id", "report_template_versions.id"],
            name="fk_p4_report_template",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "job_id", "workflow_id"],
            ["workflow_jobs.user_id", "workflow_jobs.id", "workflow_jobs.workflow_id"],
            name="fk_p4_report_job_scope",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "analysis_plan_version_id", "workflow_id", "data_version_id"],
            [
                "analysis_plan_versions.user_id",
                "analysis_plan_versions.id",
                "analysis_plan_versions.workflow_id",
                "analysis_plan_versions.source_data_version_id",
            ],
            name="fk_p4_report_analysis_scope",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "series_id", "workflow_id", "parent_id"],
            [
                "generated_reports.user_id",
                "generated_reports.series_id",
                "generated_reports.workflow_id",
                "generated_reports.id",
            ],
            name="fk_p4_report_parent",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "id", name="uq_generated_reports_owner_id"),
        sa.UniqueConstraint("job_id", name="uq_p4_report_job"),
        sa.UniqueConstraint("series_id", "version", name="uq_p4_report_series_version"),
        sa.UniqueConstraint(
            "user_id",
            "series_id",
            "workflow_id",
            "id",
            name="uq_p4_report_series_scope",
        ),
    )


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError(
            "P4 downgrade requires a live database to check for reports."
        )
    connection = op.get_bind()
    for table in ("generated_reports", "report_template_versions", "report_templates"):
        if (
            connection.execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first()
            is not None
        ):
            raise RuntimeError(
                "P4 report records exist. Use an isolated P3 database instead."
            )
    op.drop_table("generated_reports")
    op.drop_table("report_template_versions")
    op.drop_table("report_templates")
    op.drop_constraint("uq_p4_job_scope", "workflow_jobs", type_="unique")
