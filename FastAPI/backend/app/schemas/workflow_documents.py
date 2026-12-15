"""Versioned contracts for P1 documents, source references and field claims."""

from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    JsonValue,
    StrictBool,
    StrictInt,
    model_validator,
)

type DocumentType = Literal["csv", "xlsx", "docx", "pdf", "png", "jpeg"]
type FieldType = Literal[
    "text",
    "string",
    "integer",
    "decimal",
    "number",
    "boolean",
    "date",
    "month",
    "datetime",
    "time",
]
type RawCellValue = (
    Annotated[str, Field(max_length=65_536)] | StrictInt | StrictBool | None
)
type RefName = Annotated[str, Field(min_length=1, max_length=255)]
type FieldId = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$")]
type Index = Annotated[int, Field(strict=True, ge=1, le=1_048_576)]
type Unit = Annotated[str, Field(min_length=1, max_length=32)]
type FieldValue = Annotated[str, Field(max_length=8192)] | None


class Record(BaseModel):
    model_config = ConfigDict(
        extra="forbid", allow_inf_nan=False, hide_input_in_errors=True
    )


class SourceLocation(Record):
    model_config = ConfigDict(frozen=True)

    kind: Literal["csv", "xlsx", "docx", "pdf"]
    section: RefName | None = None
    sheet: RefName | None = None
    paragraph: Index | None = None
    table: Index | None = None
    row: Index | None = None
    column: Index | None = None
    page: Index | None = None
    bbox: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat] | None = None

    @model_validator(mode="after")
    def check_bounds(self) -> Self:
        if self.column is not None and self.row is None:
            raise ValueError("A column requires a row")
        if self.bbox is not None:
            left, top, right, bottom = self.bbox
            if left > right or top > bottom:
                raise ValueError("Invalid source bounds")
        return self


class DocumentSection(Record):
    heading: bool = False
    section_id: RefName
    text: Annotated[str, Field(max_length=262_144)]
    location: SourceLocation


class DocumentCell(Record):
    value: RawCellValue
    data_type: Literal[
        "text",
        "string",
        "integer",
        "decimal",
        "number",
        "float",
        "boolean",
        "date",
        "datetime",
        "time",
        "formula",
        "empty",
        "null",
    ]
    location: SourceLocation

    @model_validator(mode="before")
    @classmethod
    def restore_omitted_missing_value(cls, value: Any) -> Any:
        # The pinned Gateway omits null values from its private parse response.
        if (
            isinstance(value, dict)
            and "value" not in value
            and value.get("data_type") in ("empty", "null", "formula")
        ):
            return value | {"value": None}
        return value


class DocumentRow(Record):
    row: Index
    cells: Annotated[list[DocumentCell], Field(max_length=1024)]


class DocumentTable(Record):
    header: bool = True
    table_id: RefName
    location: SourceLocation
    rows: Annotated[list[DocumentRow], Field(max_length=100_000)]


class DocumentParseResult(Record):
    document_id: UUID
    parser_version: RefName
    document_type: DocumentType
    document_metadata: dict[str, JsonValue] = Field(default_factory=dict)
    extracted_text: str = Field(default="", max_length=2 * 1024 * 1024)
    sections: list[DocumentSection] = Field(default_factory=list, max_length=16_384)
    tables: list[DocumentTable] = Field(default_factory=list, max_length=512)
    source_locations: list[SourceLocation] = Field(
        default_factory=list, max_length=250_000
    )
    parse_status: Literal["ok", "needs_ocr", "invalid", "limit", "failed"]
    warnings: list[RefName] = Field(default_factory=list, max_length=64)
    artifact_refs: list[RefName | dict[str, JsonValue]] = Field(
        default_factory=list, max_length=16
    )


class FieldSpec(Record):
    field_id: FieldId
    display_name: RefName
    description: str = Field(max_length=1024)
    data_type: FieldType
    unit: Unit | None = None
    semantic_definition: str = Field(min_length=1, max_length=1024)
    aliases: list[RefName] = Field(default_factory=list, max_length=32)
    required: bool = True

    @model_validator(mode="after")
    def check_display_name(self) -> Self:
        if (
            self.display_name != self.display_name.strip()
            or "\x00" in self.display_name
        ):
            raise ValueError(
                "A display name cannot contain NUL or surrounding whitespace"
            )
        return self


class ExtractionSchema(Record):
    fields: Annotated[list[FieldSpec], Field(min_length=1, max_length=128)]

    @model_validator(mode="after")
    def check_unique_fields(self) -> Self:
        for values in (
            {field.field_id for field in self.fields},
            {field.display_name for field in self.fields},
        ):
            if len(values) != len(self.fields):
                raise ValueError("Schema IDs and display names must be unique")
        return self


class CandidateField(Record):
    logical_record_id: UUID
    field_id: FieldId
    document_id: UUID
    source_location: SourceLocation
    extracted_value: FieldValue
    normalized_value: FieldValue
    data_type: FieldType
    unit: Unit | None = None
    evidence_text: str = Field(max_length=8192)
    extraction_confidence: FiniteFloat | None = Field(default=None, ge=0, le=1)
    review_status: Literal["proposed", "needs_review"] = "proposed"


class ExtractionRecord(CandidateField):
    id: UUID
    record_order: int = Field(ge=0)
    conflict_group_id: UUID | None = None
