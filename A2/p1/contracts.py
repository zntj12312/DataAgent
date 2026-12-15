
"""Bounded local RPC contract for structured AIO output."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, JsonValue

DocumentType = Literal["csv", "xlsx", "docx", "pdf", "png", "jpeg"]
ParseStatus = Literal["ok", "needs_ocr", "invalid", "limit", "failed"]
DataType = Literal["text", "integer", "decimal", "boolean", "date", "datetime", "time", "formula", "empty"]
PositiveIndex = Annotated[int, Field(ge=1, le=20_000)]
LocatorName = Annotated[str, Field(min_length=1, max_length=200)]
WireCode = Annotated[str, Field(pattern=r"^[a-z0-9_]{1,64}$")]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Location(Record):
    kind: Literal["csv", "xlsx", "docx", "pdf"]
    section: LocatorName | None = None
    sheet: LocatorName | None = None
    paragraph: PositiveIndex | None = None
    table: PositiveIndex | None = None
    row: PositiveIndex | None = None
    column: PositiveIndex | None = None
    page: PositiveIndex | None = None
    bbox: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat] | None = None


class Section(Record):
    section_id: LocatorName
    text: str = Field(max_length=220_000)
    location: Location
    heading: bool = False


class Cell(Record):
    value: str | bool | None
    data_type: DataType
    location: Location


class Row(Record):
    row: PositiveIndex
    cells: list[Cell] = Field(max_length=100)


class Table(Record):
    table_id: LocatorName
    location: Location
    rows: list[Row] = Field(max_length=5_000)
    header: bool = True


class DocumentParseResult(Record):
    document_id: UUID
    parser_version: str = Field(pattern=r"^p1-documents-[0-9]+$")
    document_type: DocumentType
    document_metadata: dict[str, JsonValue]
    extracted_text: str = Field(max_length=220_000)
    sections: list[Section] = Field(max_length=180)
    tables: list[Table] = Field(max_length=36)
    source_locations: list[Location] = Field(max_length=216)
    parse_status: ParseStatus
    warnings: list[WireCode] = Field(max_length=32)
    artifact_refs: list[LocatorName] = Field(max_length=32)
