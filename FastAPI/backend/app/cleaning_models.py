"""Versioned cleaning plans and fenced P2/P3 execution attempts."""

from datetime import datetime
from typing import Any, ClassVar
from uuid import UUID

from sqlalchemy import CheckConstraint, Column, Index, Integer, UniqueConstraint
from sqlmodel import JSON, Field

from app import analysis_models as _analysis_models  # noqa: F401
from app.models import UTCDateTime
from app.workflow_models import OwnedWorkflowRow, owned_ref, owner_key


class CleaningPlan(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "cleaning_plans"
    __table_args__ = (
        owner_key("cleaning_plans"),
        owned_ref("workflow_id", "workflow_runs", "fk_p2_plan_workflow"),
        owned_ref("input_data_version_id", "data_versions", "fk_p2_plan_input"),
    )

    workflow_id: UUID
    input_data_version_id: UUID
    active_number: int = Field(default=1, ge=1)


class CleaningPlanVersion(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "cleaning_plan_versions"
    __table_args__ = (
        owner_key("cleaning_plan_versions"),
        owned_ref("plan_id", "cleaning_plans", "fk_p2_version_plan"),
        owned_ref("preview_job_id", "workflow_jobs", "fk_p2_version_preview"),
        owned_ref("execute_job_id", "workflow_jobs", "fk_p2_version_execute"),
        owned_ref("published_version_id", "data_versions", "fk_p2_version_result"),
        UniqueConstraint("user_id", "plan_id", "number", name="uq_p2_plan_number"),
        UniqueConstraint("user_id", "request_key", name="uq_p2_plan_request"),
    )

    plan_id: UUID
    number: int = Field(ge=1)
    schema_version: int = Field(default=1)
    origin: str = Field(default="user", max_length=16)
    risk_level: str = Field(max_length=16)
    definition: dict[str, Any] = Field(sa_type=JSON)
    rules: dict[str, Any] = Field(sa_type=JSON)
    output_schema: dict[str, Any] = Field(sa_type=JSON)
    input_sha256: str = Field(max_length=64)
    plan_sha256: str = Field(max_length=64)
    request_key: str = Field(max_length=128)
    preview_key: str | None = Field(default=None, max_length=128)
    preview_job_id: UUID | None = None
    preview_fingerprint: str | None = Field(default=None, max_length=64)
    preview: dict[str, Any] | None = Field(default=None, sa_type=JSON)
    confirm_key: str | None = Field(default=None, max_length=128)
    confirmed_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    approved_high_risk: bool = False
    execute_job_id: UUID | None = None
    published_version_id: UUID | None = None


class ExecutionAttempt(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "execution_attempts"
    __table_args__ = (
        owner_key("execution_attempts"),
        owned_ref("job_id", "workflow_jobs", "fk_p2_attempt_job"),
        owned_ref("plan_version_id", "cleaning_plan_versions", "fk_p2_attempt_plan"),
        owned_ref("candidate_id", "workflow_artifacts", "fk_p2_attempt_candidate"),
        owned_ref(
            "verification_id", "workflow_artifacts", "fk_p2_attempt_verification"
        ),
        owned_ref(
            "analysis_plan_version_id", "analysis_plan_versions", "fk_p3_attempt_plan"
        ),
        owned_ref("code_id", "workflow_artifacts", "fk_p3_attempt_code"),
        UniqueConstraint(
            "job_id", "generation", "attempt_number", name="uq_p3_attempt_generation"
        ),
        UniqueConstraint(
            "user_id", "analysis_plan_version_id", "id", name="uq_p3_attempt_plan_id"
        ),
        CheckConstraint(
            "(plan_version_id IS NOT NULL AND analysis_plan_version_id IS NULL "
            "AND attempt_number = 1 AND code_id IS NULL) OR "
            "(plan_version_id IS NULL AND analysis_plan_version_id IS NOT NULL "
            "AND attempt_number >= 1)",
            name="ck_p3_attempt_plan_kind",
        ),
        Index("ix_p2_attempt_status", "status", "created_at"),
    )

    job_id: UUID
    plan_version_id: UUID | None = None
    analysis_plan_version_id: UUID | None = None
    attempt_number: int = Field(
        default=1, sa_column=Column(Integer, nullable=False, server_default="1")
    )
    code_id: UUID | None = None
    generation: int = Field(ge=1)
    stage: str = Field(max_length=16)
    status: str = Field(default="running", max_length=20)
    input_sha256: str = Field(max_length=64)
    executor_sha256: str = Field(max_length=64)
    environment: str | None = Field(default=None, max_length=128)
    candidate_id: UUID | None = None
    verification_id: UUID | None = None
    failure_code: str | None = Field(default=None, max_length=48)
    finished_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
