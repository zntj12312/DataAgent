"""Versioned analysis plans, candidate claims and independent verification history."""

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

from app.workflow_models import OwnedWorkflowRow, owned_ref, owner_key

VERIFICATION_STATUSES = "('passed', 'failed', 'needs_review', 'unverifiable')"


class AnalysisPlan(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "analysis_plans"
    __table_args__ = (
        owner_key("analysis_plans"),
        owned_ref("workflow_id", "workflow_runs", "fk_p3_plan_workflow"),
        owned_ref("workflow_job_id", "workflow_jobs", "fk_p3_plan_job"),
        owned_ref("source_data_version_id", "data_versions", "fk_p3_plan_data"),
        UniqueConstraint("user_id", "workflow_job_id", name="uq_p3_plan_job"),
        UniqueConstraint(
            "user_id",
            "id",
            "workflow_id",
            "source_data_version_id",
            name="uq_p3_plan_scope",
        ),
        CheckConstraint("active_number >= 1", name="ck_p3_plan_active_number"),
    )

    workflow_id: UUID
    workflow_job_id: UUID
    source_data_version_id: UUID
    active_number: int = Field(default=1, ge=1)
    input_fingerprint: str = Field(max_length=64)


class AnalysisPlanVersion(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "analysis_plan_versions"
    __table_args__ = (
        owner_key("analysis_plan_versions"),
        ForeignKeyConstraint(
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
        UniqueConstraint("user_id", "plan_id", "number", name="uq_p3_version_number"),
        UniqueConstraint(
            "user_id",
            "id",
            "workflow_id",
            "source_data_version_id",
            name="uq_p3_version_scope",
        ),
        CheckConstraint("number >= 1", name="ck_p3_version_number"),
    )

    plan_id: UUID
    workflow_id: UUID
    source_data_version_id: UUID
    number: int = Field(ge=1)
    definition: dict[str, Any] = Field(sa_type=JSON)
    plan_sha256: str = Field(max_length=64)


class AnalysisClaim(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "analysis_claims"
    __table_args__ = (
        owner_key("analysis_claims"),
        ForeignKeyConstraint(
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
        ForeignKeyConstraint(
            ["user_id", "plan_version_id", "execution_attempt_id"],
            [
                "execution_attempts.user_id",
                "execution_attempts.analysis_plan_version_id",
                "execution_attempts.id",
            ],
            name="fk_p3_claim_attempt",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["user_id", "id", "latest_verification_id", "verification_status"],
            [
                "claim_verifications.user_id",
                "claim_verifications.claim_id",
                "claim_verifications.id",
                "claim_verifications.status",
            ],
            name="fk_p3_claim_latest_verification",
            use_alter=True,
        ),
        CheckConstraint(
            f"verification_status IN {VERIFICATION_STATUSES}",
            name="ck_p3_claim_verification_status",
        ),
        CheckConstraint(
            "latest_verification_id IS NOT NULL OR verification_status = 'needs_review'",
            name="ck_p3_claim_unverified_status",
        ),
        Index(
            "ix_p3_claim_workflow_page", "user_id", "workflow_id", "created_at", "id"
        ),
        Index(
            "ix_p3_claim_version_page", "user_id", "plan_version_id", "created_at", "id"
        ),
    )

    workflow_id: UUID
    plan_version_id: UUID
    source_data_version_id: UUID
    execution_attempt_id: UUID | None = None
    claim_type: str = Field(max_length=16)
    claim: dict[str, Any] = Field(sa_type=JSON)
    verification_status: str = Field(
        default="needs_review",
        sa_column=Column(
            String(16, collation="utf8mb4_0900_bin"),
            nullable=False,
            server_default="needs_review",
        ),
    )
    latest_verification_id: UUID | None = None


class ClaimVerification(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "claim_verifications"
    __table_args__ = (
        owned_ref("claim_id", "analysis_claims", "fk_p3_verification_claim"),
        UniqueConstraint(
            "user_id", "claim_id", "ordinal", name="uq_p3_verification_ordinal"
        ),
        UniqueConstraint(
            "user_id", "claim_id", "id", "status", name="uq_p3_verification_scope"
        ),
        CheckConstraint(
            f"status IN {VERIFICATION_STATUSES}", name="ck_p3_verification_status"
        ),
        CheckConstraint("ordinal >= 1", name="ck_p3_verification_ordinal"),
    )

    claim_id: UUID
    ordinal: int = Field(ge=1)
    status: str = Field(
        sa_column=Column(String(16, collation="utf8mb4_0900_bin"), nullable=False)
    )
    method: str = Field(max_length=32)
    result: dict[str, Any] = Field(sa_type=JSON)
    evidence_sha256: str | None = Field(default=None, max_length=64)


def submitted(record: ClaimVerification) -> bool:
    """A stored submission is not a verdict. Reuse the existing evidence FK and enum."""
    return (
        record.status == "needs_review"
        and record.method in ("source", "execution")
        and record.result.get("status") == "submitted"
        and record.result.get("code") == "submission_recorded"
        and record.result.get("method") == record.method
        and not record.result.get("superseded")
    )
