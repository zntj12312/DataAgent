"""Bounded contracts for the private P1 extractor."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, FiniteFloat, model_validator

from .contracts import Location, Record

ASSISTANT = "dataagent-p1"
MODEL = "p1-extraction-offline"
GROUP = "p1-extraction"
CONTEXT = "p1_extraction_context"
READ = "p1_read_fragment"
SUBMIT = "p1_submit_extraction"
RUN_INSTRUCTION = "Extract candidate fields for the staged P1 context."

FieldType = Literal[
    "text", "string", "integer", "decimal", "number", "boolean", "date", "month",
    "datetime", "time",
]
FieldID = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$")]
Column = Annotated[int, Field(ge=1, le=20_000)]
Unit = Annotated[str, Field(min_length=1, max_length=32)]
Name = Annotated[str, Field(min_length=1, max_length=255)]
Value = Annotated[str, Field(max_length=8192)] | None
MAX_PREPARATION_BYTES = 64 * 1024
MAX_CATALOG_BYTES = 4 * 1024 * 1024
MAX_OUTCOME_BYTES = 32 * 1024
MAX_FRAGMENT_BYTES = 2048
MAX_FRAGMENT_READS = 6
MAX_REPORT_FRAGMENTS = 96


class FieldSpec(Record):
    field_id: FieldID
    display_name: Name
    description: str = Field(max_length=1024)
    data_type: FieldType
    unit: Unit | None = None
    semantic_definition: str = Field(min_length=1, max_length=1024)
    aliases: list[Name] = Field(default_factory=list, max_length=32)
    required: bool = True


class ExtractionSchema(Record):
    fields: list[FieldSpec] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def unique_fields(self):
        if (
            len({field.field_id for field in self.fields}) != len(self.fields)
            or len({field.display_name for field in self.fields}) != len(self.fields)
        ):
            raise ValueError("duplicate_schema_field")
        return self


class Header(Record):
    rows: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    distinct: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    missing: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    column: Column
    text: str = Field(max_length=255)


class TableSummary(Record):
    source_name: Name | None = Field(default=None, exclude_if=lambda v: v is None)
    sheet: Name | None = Field(default=None, exclude_if=lambda v: v is None)
    document_id: UUID
    table_id: Name
    headers: list[Header] = Field(max_length=100)

    @model_validator(mode="after")
    def unique_columns(self):
        if len({header.column for header in self.headers}) != len(self.headers):
            raise ValueError("duplicate_header_column")
        return self


class Fragment(Record):
    offset: int = Field(default=0,ge=0,le=262144,exclude_if=lambda n: n==0)
    document_id: UUID
    logical_record_id: UUID
    source_location: Location
    text: str = Field(max_length=MAX_FRAGMENT_BYTES)

    @model_validator(mode="after")
    def bounded_text(self):
        if len(self.text.encode("utf-8")) > MAX_FRAGMENT_BYTES:
            raise ValueError("fragment_size_limit")
        return self


class SourceScope(Record):
    subject: Name
    period: Name
    version: Name | None = None
    identity_fields: list[FieldID] = Field(max_length=16)
    required_units: list[FieldID] = Field(default_factory=list,max_length=128)
    additive_fields: list[FieldID] = Field(default_factory=list,max_length=128)


class Preparation(Record):
    source_scope: SourceScope | None = Field(default=None,exclude_if=lambda value:value is None)
    report_requirements: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    goal: str = Field(min_length=1, max_length=2000)
    target_schema: ExtractionSchema | None = Field(default=None, alias="schema")
    tables: list[TableSummary] = Field(max_length=80)
    fragments: list[Fragment] = Field(max_length=MAX_REPORT_FRAGMENTS)

    @model_validator(mode="after")
    def unique_sources(self):
        keys = {(table.document_id, table.table_id) for table in self.tables}
        if len(keys) != len(self.tables):
            raise ValueError("duplicate_table")
        return self


class Mapping(Record):
    document_id: UUID
    table_id: Name
    columns: dict[Column, FieldID] = Field(min_length=1, max_length=100)
    units: dict[Column, Unit] = Field(default_factory=dict, max_length=100)


class Candidate(Record):
    logical_record_id: UUID
    field_id: FieldID
    document_id: UUID
    source_location: Location
    extracted_value: Value
    normalized_value: Value
    data_type: FieldType
    unit: Unit | None = None
    evidence_text: str = Field(min_length=1, max_length=8192)
    extraction_confidence: FiniteFloat | None = Field(default=None, ge=0, le=1)
    review_status: Literal["proposed", "needs_review"] = "proposed"


class Reduction(Record):
    method: Literal["sum","min","max","latest"]
    order_by: FieldID | None = Field(default=None, exclude_if=lambda v:v is None)


class SourceRole(Record):
    include_fields: list[FieldID] | None = Field(
        default=None, max_length=100, exclude_if=lambda v: v is None
    )
    reducers: dict[FieldID, Reduction] = Field(default_factory=dict,max_length=100,exclude_if=lambda v:not v)
    unmatched: Literal["reject","retain_left"] = Field(default="reject",exclude_if=lambda v:v=="reject")
    document_id: UUID
    table_id: Name
    role: Literal["detail", "related"]
    keys: list[FieldID] = Field(max_length=16)
    on: list[FieldID] = Field(max_length=16)


class UnitQuote(Record):
    fragment: int = Field(ge=0, lt=MAX_REPORT_FRAGMENTS)
    field_id: FieldID
    quote: str = Field(min_length=1, max_length=400)
    unit: Unit


class BindingProposal(Record):
    read_indices: list[int] = Field(max_length=MAX_REPORT_FRAGMENTS)
    tables: list[SourceRole] = Field(max_length=80)
    units: list[UnitQuote] = Field(max_length=64)


class Outcome(Record):
    binding: BindingProposal | None = Field(default=None,exclude_if=lambda value:value is None)
    target_schema: ExtractionSchema | None = Field(alias="schema")
    table_mappings: list[Mapping] = Field(max_length=80)
    candidates: list[Candidate] = Field(max_length=120)
