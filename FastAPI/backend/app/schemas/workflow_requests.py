"""Workflow request contracts and version-bound cursors."""

from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.workflow_documents import ExtractionSchema

DOCUMENT_PAGE_SIZE = 24
DocumentPage = Annotated[list[UUID], Field(min_length=1, max_length=DOCUMENT_PAGE_SIZE)]


class WorkflowInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class SourceScope(WorkflowInput):
    period: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    subject: str = Field(min_length=1, max_length=48)
    version: str | None = Field(default=None, pattern=r"^[\w.-]{1,32}$")
    required_units: list[str] = Field(default_factory=list, max_length=128)
    additive_fields: list[str] = Field(default_factory=list, max_length=128)


class NewWorkflow(WorkflowInput):
    delivery_mode: Literal["auto", "task", "report"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    delivery_revision: int | None = Field(
        default=None, ge=1, exclude_if=lambda v: v is None
    )
    source_scope: SourceScope | None = None
    template_version_id: UUID | None = None
    template_section_ids: list[str] | None = Field(
        default=None, min_length=1, max_length=36
    )
    workflow_id: UUID | None = None
    goal: str = Field(min_length=1, max_length=2000)
    document_ids: DocumentPage | Annotated[list[DocumentPage], Field(min_length=1)]

    @property
    def source_ids(self) -> list[UUID]:
        return [
            key
            for item in self.document_ids
            for key in (item if isinstance(item, list) else [item])
        ]

    target_schema: ExtractionSchema | None = None
    csv_fast_path: bool = False
    identity_fields: list[str] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def validate_input(self) -> Self:
        if self.delivery_mode and bool(self.workflow_id) != bool(
            self.delivery_revision
        ):
            raise ValueError("Correction requires the current workflow revision")
        if self.delivery_revision and not self.delivery_mode:
            raise ValueError("Select a delivery mode")
        if self.delivery_mode and (self.source_scope or self.template_section_ids):
            raise ValueError("Guided delivery uses the full confirmed scope")
        if self.source_scope is not None:
            if (
                self.csv_fast_path
                or not self.target_schema
                or not self.source_scope.subject.strip()
                or not set(self.source_scope.additive_fields)
                <= {
                    f.field_id
                    for f in self.target_schema.fields
                    if f.data_type in {"integer", "decimal", "number"}
                }
                or not set(self.source_scope.required_units)
                <= {f.field_id for f in self.target_schema.fields}
            ):
                raise ValueError(
                    "Reviewed source mapping needs a schema, known units and detail keys"
                )
        ids = self.source_ids
        # The processing and replay manifest must fit in the context envelope.
        if len(self.model_dump_json(include={"document_ids"}).encode()) > 32 * 1024:
            raise ValueError("Document manifest exceeds the context budget")
        if len(set(ids)) != len(ids):
            raise ValueError("Document references must be unique")
        if not self.goal.strip():
            raise ValueError("Goal is required")
        if self.csv_fast_path and (len(ids) != 1 or self.target_schema is None):
            raise ValueError(
                "CSV fast path requires one document and an explicit schema"
            )
        if self.identity_fields:
            allowed = (
                {field.field_id for field in self.target_schema.fields}
                if self.target_schema
                else set()
            )
            if (
                len(set(self.identity_fields)) != len(self.identity_fields)
                or not set(self.identity_fields) <= allowed
            ):
                raise ValueError(
                    "Provide a target schema with explicit identity field IDs"
                )
        return self


class Confirmation(WorkflowInput):
    confirm_relations: bool = Field(default=False, strict=True)
    unit_resolutions: dict[str, str] = Field(default_factory=dict, max_length=128)
    review_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    version_id: UUID
    accepted_record_ids: set[UUID] | None = Field(default=None, max_length=20_000)
    resolutions: dict[UUID, UUID] = Field(default_factory=dict, max_length=20_000)
    accept_failed_sources: bool = False


def entity_tag(version: UUID) -> str:
    return f'"{version}"'


def cursor_for(extraction: UUID, version: UUID, order: int, logical: UUID) -> str:
    return f"{extraction.hex}:{version.hex}:{order}:{logical.hex}"


def cursor_position(
    extraction: UUID, cursor: str, explicit: UUID | None
) -> tuple[UUID, int, UUID]:
    try:
        cursor_extraction, raw_version, raw_order, raw_logical = cursor.split(":")
        version, order, logical = UUID(raw_version), int(raw_order), UUID(raw_logical)
        if not 0 <= order < 2**31 or UUID(cursor_extraction) != extraction:
            raise ValueError
    except ValueError:
        raise HTTPException(400, "Invalid extraction cursor") from None
    if explicit is not None and explicit != version:
        raise HTTPException(400, "Cursor version does not match version_id")
    return version, order, logical
