"""Build a bounded extraction catalog and verify all selected values."""

import json
from collections import defaultdict
from typing import Any
from uuid import UUID

from pydantic import Field

from app.schemas.workflow_documents import (
    CandidateField,
    DocumentParseResult,
    ExtractionRecord,
    ExtractionSchema,
    Record,
)
from app.services.document_evidence import (
    EvidenceError,
    EvidenceIndex,
    mark_conflicts,
    table_records,
    validate_candidate,
)

MAX_VALUES = 20_000
PREPARATION_LIMIT = 32_768


class TableMapping(Record):
    document_id: UUID
    table_id: str
    columns: dict[int, str] = Field(min_length=1, max_length=100)
    units: dict[int, str] = Field(default_factory=dict, max_length=100)


class ExtractionOutcome(Record):
    binding: dict[str, Any] | None = None
    extraction_schema: ExtractionSchema = Field(alias="schema")
    table_mappings: list[TableMapping] = Field(max_length=80)
    candidates: list[CandidateField] = Field(max_length=256)


def prepare_catalog(
    goal: str,
    documents: list[DocumentParseResult],
    schema: ExtractionSchema | None,
) -> tuple[dict[str, Any], EvidenceIndex]:
    index = EvidenceIndex(
        documents, allowed_document_ids=[doc.document_id for doc in documents]
    )
    tables: list[dict[str, Any]] = []
    fragments: list[dict[str, Any]] = []
    result = {
        "goal": goal,
        "schema": schema.model_dump(mode="json") if schema else None,
        "tables": tables,
        "fragments": fragments,
    }

    def within_budget() -> bool:
        return (
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
            <= PREPARATION_LIMIT
        )

    if not within_budget():
        raise EvidenceError("context_budget")
    for document in documents:
        if document.parse_status != "ok":
            continue
        for table in document.tables:
            if not table.header or not table.rows:
                continue
            headers: list[dict[str, Any]] = [
                {"column": cell.location.column, "text": str(cell.value)}
                for cell in table.rows[0].cells
                if cell.location.column is not None and cell.value is not None
            ]
            if not headers:
                continue
            if any(len(h["text"]) > 255 for h in headers):
                raise EvidenceError("context_budget")
            tables.append(
                {
                    "document_id": str(document.document_id),
                    "table_id": table.table_id,
                    "headers": headers,
                }
            )
            if len(tables) > 80 or not within_budget():
                raise EvidenceError("context_budget")
        for section in document.sections:
            if section.heading:
                continue
            try:
                fragment = index.read(
                    document.document_id,
                    section.location,
                    max_bytes=2048,
                    max_tokens=2048,
                )
            except EvidenceError as error:
                if str(error) != "source_budget":
                    raise
                raise EvidenceError("context_budget") from None
            fragments.append(
                {
                    "document_id": str(document.document_id),
                    "logical_record_id": str(fragment.logical_record_id),
                    "source_location": section.location.model_dump(
                        mode="json", exclude_none=True
                    ),
                    "text": fragment.text,
                }
            )
            if len(fragments) > 96 or not within_budget():
                raise EvidenceError("context_budget")
    return result, index


def direct_csv_mapping(
    documents: list[DocumentParseResult],
    schema: ExtractionSchema,
) -> ExtractionOutcome:
    """Use an exact, complete mapping for an explicitly standardized CSV."""
    if (
        len(documents) != 1
        or documents[0].document_type != "csv"
        or documents[0].parse_status != "ok"
        or len(documents[0].tables) != 1
    ):
        raise EvidenceError("csv_fast_path_schema_mismatch")
    document = documents[0]
    table = document.tables[0]
    if (
        not table.header
        or len(table.rows) < 2
        or len(table.rows[0].cells) != len(schema.fields)
    ):
        raise EvidenceError("csv_fast_path_schema_mismatch")
    columns: dict[int, str] = {}
    for cell in table.rows[0].cells:
        matches = [
            field.field_id
            for field in schema.fields
            if isinstance(cell.value, str)
            and cell.value.strip() in (field.field_id, field.display_name)
        ]
        if len(matches) != 1 or cell.location.column is None:
            raise EvidenceError("csv_fast_path_schema_mismatch")
        columns[cell.location.column] = matches[0]
    if len(set(columns.values())) != len(schema.fields):
        raise EvidenceError("csv_fast_path_schema_mismatch")
    return ExtractionOutcome(
        schema=schema,
        candidates=[],
        table_mappings=[
            TableMapping(
                document_id=document.document_id,
                table_id=table.table_id,
                columns=columns,
            )
        ],
    )


def identify(
    records: list[ExtractionRecord],
    fields: list[str],
) -> dict[UUID, str]:
    if not fields:
        return {}
    grouped: dict[UUID, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for record in records:
        if (
            record.field_id in fields
            and record.review_status == "proposed"
            and record.normalized_value is not None
        ):
            grouped[record.logical_record_id][record.field_id].add(
                record.normalized_value
            )
    return {
        logical_id: json.dumps(
            [next(iter(values[field])) for field in fields], ensure_ascii=False
        )
        for logical_id, values in grouped.items()
        if all(len(values.get(field, set())) == 1 for field in fields)
    }


def validated_records(
    output: ExtractionOutcome,
    target: ExtractionSchema | None,
    documents: list[DocumentParseResult],
    index: EvidenceIndex,
    identity_fields: list[str],
) -> list[ExtractionRecord]:
    if target is not None and target != output.extraction_schema:
        raise EvidenceError("schema_mismatch")
    sources = {doc.document_id: doc for doc in documents}
    records = [
        validate_candidate(candidate, output.extraction_schema, index)
        for candidate in output.candidates
    ]
    mapped: set[tuple[UUID, str]] = set()
    for mapping in output.table_mappings:
        key = mapping.document_id, mapping.table_id
        doc = sources.get(mapping.document_id)
        if key in mapped or doc is None:
            raise EvidenceError("table_unavailable")
        table = next(
            (table for table in doc.tables if table.table_id == mapping.table_id), None
        )
        if table is None or not table.header or not table.rows:
            raise EvidenceError("table_unavailable")
        # A model's claimed source unit does not authorize a unit conversion.
        records.extend(
            table_records(
                doc,
                mapping.table_id,
                mapping.columns,
                output.extraction_schema,
                header_row=table.rows[0].row,
            )
        )
        mapped.add(key)
        if len(records) > MAX_VALUES:
            raise EvidenceError("dataset_budget")
    if not records:
        raise EvidenceError("empty_extraction")
    identities = identify(records, identity_fields)
    records = mark_conflicts(records, verified_identity=identities)
    representatives: dict[str, UUID] = {}
    for logical_id, identity in sorted(identities.items()):
        representatives.setdefault(identity, logical_id)
    orders: dict[UUID, int] = {}
    for record in records:
        identity = identities.get(record.logical_record_id)
        if identity is not None:
            record.logical_record_id = representatives[identity]
        orders[record.logical_record_id] = min(
            orders.get(record.logical_record_id, record.record_order),
            record.record_order,
        )
    for record in records:
        record.record_order = orders[record.logical_record_id]
    return records
