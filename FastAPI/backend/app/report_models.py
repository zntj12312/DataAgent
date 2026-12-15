"""Report templates, their reviewed specifications, and published report versions."""

from datetime import datetime
from typing import Any, ClassVar
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlmodel import JSON, Field

from app.models import UTCDateTime
from app.workflow_models import OwnedWorkflowRow, owned_ref, owner_key


class ReportTemplate(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "report_templates"
    __table_args__ = (
        owner_key("report_templates"),
        owned_ref("source_document_id", "source_documents", "fk_p4_template_source"),
        owned_ref("workflow_id", "workflow_runs", "fk_p4_template_workflow"),
        CheckConstraint(
            "template_type IN ('historical_report', 'blank_template')",
            name="ck_p4_template_type",
        ),
        CheckConstraint(
            "output_format IN ('docx', 'xlsx')", name="ck_p4_template_format"
        ),
        CheckConstraint("active_version >= 1", name="ck_p4_template_active_version"),
        Index("ix_p4_template_owner_created", "user_id", "created_at", "id"),
    )

    source_document_id: UUID
    workflow_id: UUID
    display_name: str = Field(max_length=160)
    template_type: str = Field(
        sa_column=Column(String(24, collation="utf8mb4_0900_bin"), nullable=False)
    )
    output_format: str = Field(
        sa_column=Column(String(4, collation="utf8mb4_0900_bin"), nullable=False)
    )
    source_sha256: str = Field(max_length=64)
    active_version: int = Field(default=1, ge=1)


class ReportTemplateVersion(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "report_template_versions"
    __table_args__ = (
        owner_key("report_template_versions"),
        owned_ref("template_id", "report_templates", "fk_p4_template_version_template"),
        UniqueConstraint("template_id", "version", name="uq_p4_template_version"),
        CheckConstraint("version >= 1", name="ck_p4_template_version_number"),
        CheckConstraint(
            "status IN ('pending', 'draft', 'confirmed', 'failed')",
            name="ck_p4_template_version_status",
        ),
    )

    template_id: UUID
    version: int = Field(ge=1)
    spec: dict[str, Any] = Field(default_factory=dict, sa_type=JSON)
    spec_sha256: str | None = Field(default=None, max_length=64)
    historical_facts: list[dict[str, Any]] = Field(default_factory=list, sa_type=JSON)
    diagnostics: list[dict[str, Any]] = Field(default_factory=list, sa_type=JSON)
    status: str = Field(
        default="pending",
        sa_column=Column(String(16, collation="utf8mb4_0900_bin"), nullable=False),
    )
    confirmed_at: datetime | None = Field(default=None, sa_type=UTCDateTime)


class GeneratedReport(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "generated_reports"
    __table_args__ = (
        owner_key("generated_reports"),
        owned_ref("workflow_id", "workflow_runs", "fk_p4_report_workflow"),
        owned_ref("data_version_id", "data_versions", "fk_p4_report_data"),
        owned_ref(
            "template_version_id", "report_template_versions", "fk_p4_report_template"
        ),
        ForeignKeyConstraint(
            ["user_id", "job_id", "workflow_id"],
            ["workflow_jobs.user_id", "workflow_jobs.id", "workflow_jobs.workflow_id"],
            name="fk_p4_report_job_scope",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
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
        ForeignKeyConstraint(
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
        UniqueConstraint("job_id", name="uq_p4_report_job"),
        UniqueConstraint("series_id", "version", name="uq_p4_report_series_version"),
        UniqueConstraint(
            "user_id",
            "series_id",
            "workflow_id",
            "id",
            name="uq_p4_report_series_scope",
        ),
        CheckConstraint("version >= 1", name="ck_p4_report_version"),
        CheckConstraint(
            "status IN ('pending', 'published', 'failed')", name="ck_p4_report_status"
        ),
    )

    workflow_id: UUID
    job_id: UUID
    data_version_id: UUID
    analysis_plan_version_id: UUID
    template_version_id: UUID
    series_id: UUID
    version: int = Field(ge=1)
    parent_id: UUID | None = None
    status: str = Field(
        default="pending",
        sa_column=Column(String(16, collation="utf8mb4_0900_bin"), nullable=False),
    )
    claim_snapshot: list[dict[str, Any]] = Field(default_factory=list, sa_type=JSON)
    request_goal: str = Field(max_length=2000)
    evidence_sha256: str = Field(max_length=64)
    manifest: dict[str, Any] = Field(default_factory=dict, sa_type=JSON)
    published_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    failure_code: str | None = Field(default=None, max_length=64)
