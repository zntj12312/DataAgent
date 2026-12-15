"""P1 workflow ownership and immutable document revisions."""

from datetime import datetime
from typing import Any, ClassVar
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
)
from sqlmodel import JSON, Field, SQLModel

from app.models import UTCDateTime, get_datetime_utc


def owner_key(table: str) -> UniqueConstraint:
    return UniqueConstraint("user_id", "id", name=f"uq_{table}_owner_id")


def owned_ref(column: str, table: str, name: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["user_id", column],
        [f"{table}.user_id", f"{table}.id"],
        name=name,
        ondelete="RESTRICT",
    )


class OwnedWorkflowRow(SQLModel):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", ondelete="RESTRICT")
    created_at: datetime = Field(default_factory=get_datetime_utc, sa_type=UTCDateTime)


class SourceDocument(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "source_documents"
    __table_args__ = (
        owner_key("source_documents"),
        Index("ix_p1_documents_owner_created", "user_id", "created_at", "id"),
    )

    file_name: str = Field(max_length=255)
    document_type: str = Field(max_length=12)
    size_bytes: int = Field(ge=0)
    sha256: str = Field(max_length=64)
    storage_key: str = Field(max_length=512, unique=True)


class WorkflowRun(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "workflow_runs"
    __table_args__ = (
        owner_key("workflow_runs"),
        UniqueConstraint("user_id", "request_key", name="uq_p1_workflow_request"),
    )

    goal: str = Field(sa_type=Text)
    phase: str = Field(default="extract", max_length=16)
    status: str = Field(default="queued", max_length=20)
    request_key: str = Field(max_length=128)
    request_hash: str = Field(max_length=64)
    context_revision: int = Field(default=0)


class WorkflowContextRevision(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "workflow_context_revisions"
    __table_args__ = (
        owned_ref("workflow_id", "workflow_runs", "fk_p1_context_workflow"),
        UniqueConstraint(
            "user_id", "workflow_id", "revision", name="uq_p1_context_revision"
        ),
    )

    workflow_id: UUID
    revision: int = Field(ge=1)
    phase: str = Field(max_length=16)
    context_json: dict[str, Any] = Field(sa_type=JSON)


class WorkflowJob(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "workflow_jobs"
    __table_args__ = (
        owner_key("workflow_jobs"),
        UniqueConstraint("user_id", "id", "workflow_id", name="uq_p4_job_scope"),
        owned_ref("workflow_id", "workflow_runs", "fk_p1_job_workflow"),
        ForeignKeyConstraint(
            ["user_id", "workflow_id", "context_revision"],
            [
                "workflow_context_revisions.user_id",
                "workflow_context_revisions.workflow_id",
                "workflow_context_revisions.revision",
            ],
            name="fk_p1_job_context",
            ondelete="RESTRICT",
        ),
        Index("ix_p1_job_lease", "status", "lease_expires_at"),
        Index("ix_p1_job_workflow_order", "user_id", "workflow_id", "created_at"),
        Index("ix_p1_job_physical_hold", "remote_capacity_held"),
    )

    workflow_id: UUID
    context_revision: int
    phase: str = Field(max_length=16)
    status: str = Field(default="queued", max_length=20)
    generation: int = Field(default=1, ge=1)
    execution_owner: UUID | None = None
    lease_expires_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    queued_at: datetime = Field(default_factory=get_datetime_utc, sa_type=UTCDateTime)
    execution_started_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    finished_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    failure_code: str | None = Field(default=None, max_length=48)
    remote_capacity_held: bool = False
    gateway_thread_id: UUID | None = None
    gateway_run_id: UUID | None = None
    remote_intent: dict[str, Any] | None = Field(default=None, sa_type=JSON)


class WorkflowOutbox(SQLModel, table=True):
    __tablename__: ClassVar[str] = "workflow_outbox"
    __table_args__ = (
        owned_ref("job_id", "workflow_jobs", "fk_p1_outbox_job"),
        Index("ix_p1_outbox_due", "next_attempt_at", "job_id"),
    )

    job_id: UUID = Field(primary_key=True)
    user_id: UUID
    generation: int
    next_attempt_at: datetime = Field(sa_type=UTCDateTime)
    claim_token: UUID | None = None
    claim_until: datetime | None = Field(default=None, sa_type=UTCDateTime)
    published_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    attempts: int = 0


class Extraction(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "extractions"
    __table_args__ = (
        owner_key("extractions"),
        owned_ref("workflow_id", "workflow_runs", "fk_p1_extraction_workflow"),
        UniqueConstraint("user_id", "workflow_id", name="uq_p1_extraction_workflow"),
        ForeignKeyConstraint(
            ["user_id", "id", "active_version_id"],
            [
                "extraction_versions.user_id",
                "extraction_versions.extraction_id",
                "extraction_versions.id",
            ],
            name="fk_p1_extraction_active",
            use_alter=True,
        ),
    )

    workflow_id: UUID
    active_version_id: UUID | None = None


class ExtractionVersion(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "extraction_versions"
    __table_args__ = (
        owner_key("extraction_versions"),
        owned_ref("extraction_id", "extractions", "fk_p1_version_extraction"),
        UniqueConstraint(
            "user_id", "extraction_id", "id", name="uq_p1_version_owner_extraction_id"
        ),
        UniqueConstraint(
            "user_id", "extraction_id", "number", name="uq_p1_version_number"
        ),
    )

    extraction_id: UUID
    number: int = Field(ge=1)
    status: str = Field(default="pending", max_length=16)
    schema_definition: dict[str, Any] = Field(default_factory=dict, sa_type=JSON)
    confirmed_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    confirmation: dict[str, Any] | None = Field(default=None, sa_type=JSON)


class ExtractionSource(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "extraction_sources"
    __table_args__ = (
        owned_ref(
            "extraction_version_id", "extraction_versions", "fk_p1_source_version"
        ),
        owned_ref("document_id", "source_documents", "fk_p1_source_document"),
        UniqueConstraint(
            "user_id",
            "extraction_version_id",
            "id",
            name="uq_p1_source_owner_version_id",
        ),
        UniqueConstraint(
            "user_id", "extraction_version_id", "document_id", name="uq_p1_source_doc"
        ),
    )

    extraction_version_id: UUID
    document_id: UUID
    position: int = Field(ge=0)
    input_sha256: str = Field(max_length=64)
    parse_status: str = Field(default="pending", max_length=16)
    parser_version: str | None = Field(default=None, max_length=40)
    warnings: list[str] = Field(default_factory=list, sa_type=JSON)


class ExtractionRecord(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "extraction_records"
    __table_args__ = (
        owned_ref(
            "extraction_version_id", "extraction_versions", "fk_p1_record_version"
        ),
        ForeignKeyConstraint(
            ["user_id", "extraction_version_id", "extraction_source_id"],
            [
                "extraction_sources.user_id",
                "extraction_sources.extraction_version_id",
                "extraction_sources.id",
            ],
            name="fk_p1_record_owned_source",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_p1_record_page",
            "extraction_version_id",
            "record_order",
            "logical_record_id",
            "id",
        ),
    )

    extraction_version_id: UUID
    extraction_source_id: UUID
    logical_record_id: str = Field(max_length=128)
    record_order: int = Field(ge=0)
    field_id: str | None = Field(default=None, max_length=96)
    extracted_value: str | None = Field(default=None, sa_type=Text)
    normalized_value: str | None = Field(default=None, sa_type=Text)
    data_type: str = Field(max_length=20)
    unit: str | None = Field(default=None, max_length=48)
    source_location: dict[str, Any] = Field(sa_type=JSON)
    evidence_text: str | None = Field(default=None, sa_type=Text)
    extraction_confidence: float | None = None
    review_status: str = Field(default="needs_review", max_length=20)
    conflict_group_id: str | None = Field(default=None, max_length=64)


class DataVersion(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "data_versions"
    __table_args__ = (
        owner_key("data_versions"),
        owned_ref(
            "extraction_version_id", "extraction_versions", "fk_p1_data_extraction"
        ),
        owned_ref("parent_version_id", "data_versions", "fk_p1_data_parent"),
        owned_ref("dataset_id", "datasets", "fk_p1_data_dataset"),
        UniqueConstraint(
            "user_id", "extraction_version_id", name="uq_p1_data_extraction"
        ),
        UniqueConstraint("dataset_id", name="uq_p1_data_dataset"),
        CheckConstraint(
            "(extraction_version_id IS NULL) <> (parent_version_id IS NULL)",
            name="ck_p2_data_version_source",
        ),
    )

    extraction_version_id: UUID | None = None
    parent_version_id: UUID | None = None
    dataset_id: UUID | None = None
    schema_definition: dict[str, Any] = Field(sa_type=JSON)
    row_count: int = Field(ge=0)
    content_sha256: str = Field(max_length=64)
    storage_key: str = Field(max_length=512)
    lineage_key: str = Field(max_length=512)
    lineage_sha256: str = Field(max_length=64)
    quality_json: dict[str, Any] = Field(default_factory=dict, sa_type=JSON)


class WorkflowArtifact(OwnedWorkflowRow, table=True):
    __tablename__: ClassVar[str] = "workflow_artifacts"
    __table_args__ = (
        owner_key("workflow_artifacts"),
        owned_ref("job_id", "workflow_jobs", "fk_p1_artifact_job"),
        owned_ref("document_id", "source_documents", "fk_p1_artifact_document"),
        UniqueConstraint(
            "job_id", "generation", "kind", "document_id", name="uq_p1_artifact_attempt"
        ),
    )

    job_id: UUID
    generation: int
    document_id: UUID | None = None
    kind: str = Field(max_length=24)
    media_type: str = Field(max_length=80)
    storage_key: str = Field(max_length=512, unique=True)
    size_bytes: int = Field(ge=0)
    sha256: str = Field(max_length=64)
