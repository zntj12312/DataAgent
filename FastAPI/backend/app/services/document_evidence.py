"""Verify claims against bounded AIO output and publish explicitly chosen records."""

import csv
import io
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Literal, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from app.schemas.workflow_documents import (
    CandidateField,
    DocumentCell,
    DocumentParseResult,
    DocumentTable,
    ExtractionRecord,
    ExtractionSchema,
    FieldSpec,
    JsonValue,
    SourceLocation,
)

_NUMERIC = re.compile(
    r"[+-]?(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|"
    r"\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?"
)
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ISO_MONTH = re.compile(r"[0-9]{4}-[0-9]{2}")
_ISO_DATETIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?"
)


class EvidenceError(ValueError):
    """A field or source could not be proven within the task's evidence."""


@dataclass(frozen=True)
class EvidenceFragment:
    document_id: UUID
    location: SourceLocation
    text: str
    logical_record_id: UUID


def _text(cell: DocumentCell) -> str:
    if cell.value is None:
        return ""
    if isinstance(cell.value, bool):
        return "true" if cell.value else "false"
    return str(cell.value)


def _json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _row_id(document: DocumentParseResult, table: DocumentTable, row: int) -> UUID:
    return uuid5(document.document_id, _json(["row", table.table_id, row]))


def _index_parse_result(
    document: DocumentParseResult,
) -> dict[SourceLocation, EvidenceFragment]:
    fragments: dict[SourceLocation, EvidenceFragment] = {}

    def add(location: SourceLocation, text: str, logical_id: UUID) -> None:
        if location.kind != document.document_type or location in fragments:
            raise EvidenceError("invalid_source_location")
        fragments[location] = EvidenceFragment(
            document.document_id, location, text, logical_id
        )

    for section in document.sections:
        logical_id = uuid5(document.document_id, _json(["section", section.section_id]))
        add(section.location, section.text, logical_id)
    for table in document.tables:
        for row in table.rows:
            logical_id = _row_id(document, table, row.row)
            for cell in row.cells:
                if cell.location.row != row.row or cell.location.column is None:
                    raise EvidenceError("invalid_source_location")
                add(cell.location, _text(cell), logical_id)
    return fragments


class EvidenceIndex:
    """Scope a verified parse response to the source IDs pinned by the caller."""

    def __init__(
        self,
        documents: Iterable[DocumentParseResult],
        *,
        allowed_document_ids: Iterable[UUID] | None = None,
    ) -> None:
        allowed = (
            None if allowed_document_ids is None else frozenset(allowed_document_ids)
        )
        self._fragments: dict[UUID, dict[SourceLocation, EvidenceFragment]] = {}
        for document in documents:
            if (
                allowed is not None and document.document_id not in allowed
            ) or document.parse_status != "ok":
                continue
            if document.document_id in self._fragments:
                raise EvidenceError("duplicate_document")
            self._fragments[document.document_id] = _index_parse_result(document)

    def read(
        self,
        document_id: UUID,
        location: SourceLocation,
        *,
        max_bytes: int = 8192,
        max_tokens: int = 8192,
    ) -> EvidenceFragment:
        try:
            fragment = self._fragments[document_id][location]
        except KeyError:
            raise EvidenceError("source_unavailable") from None
        if len(fragment.text.encode("utf-8")) > min(max_bytes, max_tokens):
            raise EvidenceError("source_budget")
        return fragment

    def locations(
        self,
        document_id: UUID,
        *,
        page: int | None = None,
        sheet: str | None = None,
        paragraph: int | None = None,
        table: int | None = None,
        row_start: int | None = None,
        row_end: int | None = None,
        column_start: int | None = None,
        column_end: int | None = None,
        limit: int = 16,
    ) -> list[SourceLocation]:
        if not 1 <= limit <= 128:
            raise EvidenceError("source_budget")
        if any(
            bound is not None and bound < 1
            for bound in (row_start, row_end, column_start, column_end)
        ):
            raise EvidenceError("invalid_source_location")
        if row_start is not None and row_end is not None and row_start > row_end:
            raise EvidenceError("invalid_source_location")
        if (
            column_start is not None
            and column_end is not None
            and column_start > column_end
        ):
            raise EvidenceError("invalid_source_location")
        if document_id not in self._fragments:
            raise EvidenceError("source_unavailable")

        def within(value: int | None, lower: int | None, upper: int | None) -> bool:
            return (lower is None or (value is not None and value >= lower)) and (
                upper is None or (value is not None and value <= upper)
            )

        found = []
        for ref in self._fragments[document_id]:
            if (
                (page is None or ref.page == page)
                and (sheet is None or ref.sheet == sheet)
                and (paragraph is None or ref.paragraph == paragraph)
                and (table is None or ref.table == table)
                and within(ref.row, row_start, row_end)
                and within(ref.column, column_start, column_end)
            ):
                found.append(ref)
                if len(found) == limit:
                    break
        return found

    def logical_record_id(self, document_id: UUID, location: SourceLocation) -> UUID:
        return self.read(document_id, location).logical_record_id


def _fields(schema: ExtractionSchema) -> dict[str, FieldSpec]:
    return {field.field_id: field for field in schema.fields}


def _normalized(value: str | None, field: FieldSpec) -> str | None:
    if value is None or value == "":
        return None
    if "\x00" in value:
        raise EvidenceError("invalid_field_value")
    if field.data_type in {"text", "string"}:
        return value
    trimmed = value.strip()
    if not trimmed:
        return None
    try:
        if field.data_type in {"integer", "decimal", "number"}:
            if len(trimmed) > 128 or not _NUMERIC.fullmatch(trimmed):
                raise ValueError
            number = Decimal(trimmed.replace(",", ""))
            if not -128 <= number.adjusted() <= 128:
                raise ValueError
            if field.data_type == "integer":
                if number != number.to_integral_value():
                    raise ValueError
                return str(int(number))
            value = format(number, "f") if number else "0"
            return value.rstrip("0").rstrip(".") if "." in value else value
        if field.data_type == "boolean":
            values = {"true": "true", "false": "false", "1": "true", "0": "false"}
            return values[trimmed.casefold()]
        if field.data_type == "date" and _ISO_DATE.fullmatch(trimmed):
            return date.fromisoformat(trimmed).isoformat()
        if field.data_type == "month" and _ISO_MONTH.fullmatch(trimmed):
            return date.fromisoformat(trimmed + "-01").isoformat()[:7]
        if field.data_type == "datetime" and _ISO_DATETIME.fullmatch(trimmed):
            return datetime.fromisoformat(trimmed).isoformat()
        if field.data_type == "time":
            return time.fromisoformat(trimmed).isoformat()
    except InvalidOperation, KeyError, ValueError:
        raise EvidenceError("invalid_field_value") from None
    raise EvidenceError("invalid_field_value")


def _contains_literal(text: str, value: str) -> bool:
    # Do not accept "120" as evidence for a value embedded in "1200" or "-120".
    left = r"(?<![A-Za-z0-9.,+-])" if value[0].isascii() and value[0].isalnum() else ""
    right = (
        r"(?![A-Za-z0-9]|[.,][0-9])"
        if value[-1].isascii() and value[-1].isalnum()
        else ""
    )
    return re.search(left + re.escape(value) + right, text) is not None


def _amount_with_unit(text: str, value: str, unit: str) -> bool:
    raw = re.escape(value.strip())
    label = re.escape(unit)
    unit_suffix = (
        r"(?![A-Za-z0-9])" if unit[-1].isascii() and unit[-1].isalnum() else ""
    )
    unit_prefix = r"(?<![A-Za-z0-9])" if unit[0].isascii() and unit[0].isalnum() else ""
    return (
        re.search(
            rf"(?<![A-Za-z0-9.,+-]){raw}\s*{label}{unit_suffix}|"
            rf"{unit_prefix}{label}\s*{raw}(?![A-Za-z0-9]|[.,][0-9])",
            text,
        )
        is not None
    )


def _record(candidate: CandidateField, record_order: int) -> ExtractionRecord:
    identity = uuid5(
        candidate.logical_record_id,
        _json(
            [
                str(candidate.document_id),
                candidate.source_location.model_dump(mode="json"),
                candidate.field_id,
                candidate.extracted_value,
                candidate.unit,
            ]
        ),
    )
    return ExtractionRecord(
        **candidate.model_dump(), id=identity, record_order=record_order
    )


def validate_candidate(
    candidate: CandidateField,
    schema: ExtractionSchema,
    evidence: EvidenceIndex,
) -> ExtractionRecord:
    """Recompute a proposed value from the exact authorized locator and quotation."""
    field = _fields(schema).get(candidate.field_id)
    if (
        field is None
        or candidate.data_type != field.data_type
        or candidate.unit != field.unit
    ):
        raise EvidenceError("schema_mismatch")
    source = evidence.read(candidate.document_id, candidate.source_location)
    if candidate.logical_record_id != source.logical_record_id:
        raise EvidenceError("logical_record_mismatch")
    quote = candidate.evidence_text
    raw = candidate.extracted_value
    if raw is None or not raw.strip() or not quote.strip() or quote not in source.text:
        raise EvidenceError("evidence_mismatch")
    if not _contains_literal(quote, raw.strip()):
        raise EvidenceError("evidence_mismatch")
    if field.unit is not None and not _amount_with_unit(quote, raw, field.unit):
        raise EvidenceError("unit_unproven")
    normalized = _normalized(raw, field)
    if _normalized(candidate.normalized_value, field) != normalized:
        raise EvidenceError("normalization_mismatch")
    return _record(
        candidate.model_copy(update={"normalized_value": normalized}),
        source.location.row or 0,
    )


def table_records(
    document: DocumentParseResult,
    table_id: str,
    column_map: Mapping[int, str],
    schema: ExtractionSchema,
    *,
    header_row: int = 1,
    approved_units: Mapping[int, str] | None = None,
) -> list[ExtractionRecord]:
    """Read structured rows deterministically under an explicit column mapping."""
    fields = _fields(schema)
    if (
        document.parse_status != "ok"
        or not column_map
        or len(set(column_map.values())) != len(column_map)
        or any(
            column < 1 or field_id not in fields
            for column, field_id in column_map.items()
        )
    ):
        raise EvidenceError("schema_mismatch")
    tables = [table for table in document.tables if table.table_id == table_id]
    if len(tables) != 1:
        raise EvidenceError("table_unavailable")
    table = tables[0]
    headers: dict[int, str] = {}
    for row in table.rows:
        if row.row == header_row:
            headers = {
                cell.location.column: _text(cell)
                for cell in row.cells
                if cell.location.column is not None
            }
            break
    if not headers or any(column not in headers for column in column_map):
        raise EvidenceError("column_unavailable")

    results = []
    seen_rows: set[int] = set()
    for row in table.rows:
        if row.row in seen_rows:
            raise EvidenceError("invalid_source_location")
        seen_rows.add(row.row)
        if row.row <= header_row:
            continue
        logical_id = _row_id(document, table, row.row)
        seen_columns: set[int] = set()
        for cell in row.cells:
            location = cell.location
            column = location.column
            if (
                location.kind != document.document_type
                or location.row != row.row
                or column is None
                or column in seen_columns
            ):
                raise EvidenceError("invalid_source_location")
            seen_columns.add(column)
            if column not in column_map:
                continue
            field = fields[column_map[column]]
            raw = None if cell.value is None else _text(cell)
            unit_proven = (
                raw is None
                or field.unit is None
                or (approved_units or {}).get(column) == field.unit
                or _contains_literal(headers[column], field.unit)
            )
            review: Literal["proposed", "needs_review"] = "proposed"
            try:
                value = _normalized(raw, field)
            except EvidenceError:
                review = "needs_review"
                value = None
            if not unit_proven or cell.data_type == "formula":
                review = "needs_review"
                value = None
            results.append(
                _record(
                    CandidateField(
                        logical_record_id=logical_id,
                        field_id=field.field_id,
                        document_id=document.document_id,
                        source_location=location,
                        extracted_value=raw,
                        normalized_value=value,
                        data_type=field.data_type,
                        unit=field.unit,
                        evidence_text=raw or "",
                        review_status=review,
                    ),
                    row.row,
                )
            )
    return results


def mark_conflicts(
    records: Iterable[ExtractionRecord],
    *,
    verified_identity: Mapping[UUID, str] | None = None,
) -> list[ExtractionRecord]:
    """Keep distinct declarations, grouping cross-document rows only by a verified key."""
    values: dict[UUID, ExtractionRecord] = {}
    grouped: dict[tuple[str, str], list[ExtractionRecord]] = defaultdict(list)
    for record in records:
        original = values.get(record.id)
        if original is not None:
            if original != record:
                raise EvidenceError("duplicate_claim_id")
            continue
        values[record.id] = record
        explicit = (verified_identity or {}).get(record.logical_record_id)
        identity = "verified:" + explicit if explicit else str(record.logical_record_id)
        grouped[(identity, record.field_id)].append(record)

    conflicts: dict[UUID, UUID] = {}
    for (identity, field_id), candidates in grouped.items():
        distinct = {
            (record.normalized_value, record.data_type, record.unit)
            for record in candidates
        }
        if len(distinct) > 1:
            group_id = uuid5(
                NAMESPACE_URL, _json(["dataagent-conflict", identity, field_id])
            )
            for item in candidates:
                if (
                    item.review_status == "proposed"
                    or item.conflict_group_id is not None
                ):
                    conflicts[item.id] = group_id
    return [
        record.model_copy(
            update={
                "conflict_group_id": conflicts[record.id],
                "review_status": "needs_review",
            }
        )
        if record.id in conflicts
        else record
        for record in values.values()
    ]


def render_standard_csv(
    schema: ExtractionSchema,
    records: Iterable[ExtractionRecord],
    *,
    accepted_record_ids: Iterable[str | UUID] | None = None,
    resolutions: Mapping[str, str] | None = None,
    max_bytes: int = 20 * 1024**2,
) -> tuple[bytes, list[dict[str, JsonValue]]]:
    """Create exact UTF-8 CSV plus separate row lineage from reviewed selections."""
    decisions = {} if resolutions is None else resolutions
    selected = (
        None
        if accepted_record_ids is None
        else {str(key) for key in accepted_record_ids}
    )
    groups: dict[UUID, list[ExtractionRecord]] = defaultdict(list)
    fields = _fields(schema)
    for record in records:
        field = fields.get(record.field_id)
        if (
            field is None
            or record.data_type != field.data_type
            or record.unit != field.unit
        ):
            raise EvidenceError("schema_mismatch")
        groups[record.logical_record_id].append(record)
    if selected is not None and selected - {str(group_id) for group_id in groups}:
        raise EvidenceError("unknown_record")

    output = io.BytesIO()

    def write_line(cells: Sequence[str | None]) -> None:
        with io.StringIO(newline="") as line:
            csv.writer(line, lineterminator="\n").writerow(cells)
            value = line.getvalue().encode("utf-8")
        if output.tell() + len(value) > max_bytes:
            raise EvidenceError("dataset_budget")
        output.write(value)

    write_line([field.display_name for field in schema.fields])
    lineage: list[dict[str, JsonValue]] = []
    ordered = sorted(
        groups.items(),
        key=lambda item: (min(row.record_order for row in item[1]), item[0].hex),
    )
    for logical_id, row in ordered:
        if selected is not None and str(logical_id) not in selected:
            continue
        by_field: dict[str, list[ExtractionRecord]] = defaultdict(list)
        for record in row:
            by_field[record.field_id].append(record)
        cells = []
        sources: list[JsonValue] = []
        for field in schema.fields:
            values = by_field[field.field_id]
            if any(candidate.conflict_group_id is not None for candidate in values):
                values = [
                    candidate
                    for candidate in values
                    if candidate.conflict_group_id is not None
                    and decisions.get(str(candidate.conflict_group_id))
                    == str(candidate.id)
                ]
                if len(values) != 1:
                    raise EvidenceError("unresolved_conflict")
            elif any(candidate.review_status == "needs_review" for candidate in values):
                raise EvidenceError("unresolved_review")
            options = {candidate.normalized_value for candidate in values}
            if len(options) > 1:
                raise EvidenceError("unresolved_conflict")
            value = next(iter(options), None)
            if value is None and field.required:
                raise EvidenceError("required_value_missing")
            if value is not None and _normalized(value, field) != value:
                raise EvidenceError("normalization_mismatch")
            cells.append(value)
            for item in values:
                sources.append(
                    {
                        "field_id": item.field_id,
                        "value_id": str(item.id),
                        "document_id": str(item.document_id),
                        "source_location": cast(
                            JsonValue, item.source_location.model_dump(mode="json")
                        ),
                    }
                )
        if not any(cell is not None for cell in cells):
            raise EvidenceError("empty_record")
        write_line(cells)
        lineage.append(
            {
                "row": len(lineage) + 1,
                "logical_record_id": str(logical_id),
                "evidence": sources,
            }
        )
    if not lineage:
        raise EvidenceError("empty_dataset")
    return output.getvalue(), lineage


def build_extraction_context(
    goal: str,
    schema: ExtractionSchema,
    evidence: EvidenceIndex,
    refs: Iterable[tuple[UUID, SourceLocation]],
    *,
    state: Mapping[str, JsonValue] | None = None,
    max_bytes: int = 8192,
    max_tokens: int = 4096,
) -> dict[str, JsonValue]:
    """Bound agent input using UTF-8 bytes as a conservative token ceiling."""
    fragments: list[JsonValue] = []
    context: dict[str, JsonValue] = {
        "goal": goal,
        "target_schema": cast(JsonValue, schema.model_dump(mode="json")),
        "state": dict(state or {}),
        "untrusted_fragments": fragments,
    }
    budget = min(max_bytes, max_tokens)
    if len(_json(context).encode("utf-8")) > budget:
        raise EvidenceError("context_budget")
    for document_id, ref in refs:
        fragment = evidence.read(
            document_id, ref, max_bytes=max_bytes, max_tokens=max_tokens
        )
        fragments.append(
            {
                "document_id": str(document_id),
                "logical_record_id": str(fragment.logical_record_id),
                "source_location": cast(
                    JsonValue, ref.model_dump(mode="json", exclude_none=True)
                ),
                "text": fragment.text,
            }
        )
        if len(_json(context).encode("utf-8")) > budget:
            raise EvidenceError("context_budget")
    return context
