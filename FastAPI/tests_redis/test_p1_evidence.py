from uuid import UUID

import pytest
from app.schemas.workflow_documents import (
    CandidateField,
    DocumentParseResult,
    ExtractionSchema,
    FieldSpec,
    SourceLocation,
)
from app.services.document_evidence import (
    EvidenceError,
    EvidenceIndex,
    build_extraction_context,
    mark_conflicts,
    render_standard_csv,
    table_records,
    validate_candidate,
)
from pydantic import ValidationError

DOCUMENT = UUID(int=1)
OTHER = UUID(int=2)


def field(field_id="amount", data_type="decimal", **options):
    return FieldSpec(
        field_id=field_id,
        display_name=field_id,
        data_type=data_type,
        description="Recorded amount",
        semantic_definition="Original reported amount",
        **options,
    )


def section(text="Sales 1200 CNY", *, document_id=DOCUMENT, paragraph=1):
    location = {"kind": "docx", "paragraph": paragraph, "section": f"p-{paragraph}"}
    return DocumentParseResult.model_validate(
        {
            "document_id": str(document_id),
            "parser_version": "1",
            "document_type": "docx",
            "extracted_text": text,
            "sections": [
                {"section_id": f"p-{paragraph}", "text": text, "location": location}
            ],
            "source_locations": [location],
            "parse_status": "ok",
        }
    )


def proposal(index, **changes):
    location = SourceLocation(kind="docx", paragraph=1, section="p-1")
    values = {
        "logical_record_id": index.logical_record_id(DOCUMENT, location),
        "field_id": "amount",
        "document_id": DOCUMENT,
        "source_location": location,
        "extracted_value": "1200",
        "normalized_value": "1200",
        "data_type": "decimal",
        "unit": "CNY",
        "evidence_text": "1200 CNY",
        "extraction_confidence": 0.95,
        "review_status": "proposed",
    }
    return CandidateField.model_validate(values | changes)


def test_model_evidence_requires_exact_source_value_type_and_unit():
    evidence = EvidenceIndex([section()])
    schema = ExtractionSchema(fields=[field(unit="CNY")])
    record = validate_candidate(proposal(evidence), schema, evidence)
    assert record.normalized_value == "1200"
    assert record.extraction_confidence == 0.95
    for change in (
        {"normalized_value": "1201"},
        {"extracted_value": "120", "normalized_value": "120"},
        {"evidence_text": "Sales 1200 EUR"},
        {"unit": "EUR"},
        {"logical_record_id": UUID(int=99)},
        {"source_location": {"kind": "docx", "paragraph": 2}},
    ):
        with pytest.raises(EvidenceError):
            validate_candidate(proposal(evidence, **change), schema, evidence)
    with pytest.raises(ValidationError):
        proposal(evidence, review_status="accepted")


def test_context_only_exposes_authorized_bounded_fragments():
    evidence = EvidenceIndex(
        [section(), section("other user data", document_id=OTHER)],
        allowed_document_ids={DOCUMENT},
    )
    allowed = proposal(evidence)
    context = build_extraction_context(
        "Sales",
        ExtractionSchema(fields=[field(unit="CNY")]),
        evidence,
        [(DOCUMENT, allowed.source_location)],
        max_bytes=2000,
        max_tokens=2000,
    )
    assert context["untrusted_fragments"][0]["text"] == "Sales 1200 CNY"
    assert "other user data" not in str(context)
    with pytest.raises(EvidenceError, match="unavailable"):
        evidence.read(OTHER, allowed.source_location)
    with pytest.raises(EvidenceError, match="budget"):
        build_extraction_context(
            "Sales",
            ExtractionSchema(fields=[field()]),
            evidence,
            [(DOCUMENT, allowed.source_location)],
            max_bytes=10,
        )


def test_structured_rows_preserve_size_units_and_empty_values():
    def cell(row, col, value):
        return {
            "value": value,
            "data_type": "text" if row == 1 else "integer",
            "location": {
                "kind": "xlsx",
                "sheet": "January",
                "table": 1,
                "row": row,
                "column": col,
            },
        }

    document = DocumentParseResult.model_validate(
        {
            "document_id": str(DOCUMENT),
            "parser_version": "1",
            "document_type": "xlsx",
            "parse_status": "ok",
            "tables": [
                {
                    "table_id": "january",
                    "location": {"kind": "xlsx", "sheet": "January", "table": 1},
                    "rows": [
                        {
                            "row": 1,
                            "cells": [cell(1, 1, "Paid (CNY)"), cell(1, 2, "Count")],
                        },
                        {
                            "row": 2,
                            "cells": [cell(2, 1, "9007199254740993"), cell(2, 2, None)],
                        },
                    ],
                }
            ],
        }
    )
    schema = ExtractionSchema(
        fields=[field(unit="CNY"), field("count", "integer", required=False)]
    )
    records = table_records(document, "january", {1: "amount", 2: "count"}, schema)
    csv, lineage = render_standard_csv(schema, records)
    assert csv == b"amount,count\n9007199254740993,\n"
    assert lineage[0]["logical_record_id"] == str(records[0].logical_record_id)
    assert len(lineage[0]["evidence"]) == 2
    assert all(record.source_location.row == 2 for record in records)
    assert all(
        record.logical_record_id == records[0].logical_record_id for record in records
    )


def test_conflict_keeps_both_claims_until_explicit_selection():
    first_document = section()
    evidence = EvidenceIndex([first_document])
    schema = ExtractionSchema(fields=[field(unit="CNY")])
    first = validate_candidate(proposal(evidence), schema, evidence)
    second = first.model_copy(
        update={"id": UUID(int=3), "document_id": OTHER, "normalized_value": "1300"}
    )
    records = mark_conflicts([first, second])
    group, other = (record.conflict_group_id for record in records)
    assert group is not None and group == other
    assert all(record.review_status == "needs_review" for record in records)
    with pytest.raises(EvidenceError, match="unresolved"):
        render_standard_csv(schema, records)
    _, lineage = render_standard_csv(
        schema, records, resolutions={str(group): str(first.id)}
    )
    assert lineage[0]["evidence"][0]["value_id"] == str(first.id)


def test_unknown_units_and_formula_claims_remain_blocked_even_when_competing():
    def cell(row, value, label):
        return {
            "value": value,
            "data_type": label,
            "location": {
                "kind": "xlsx",
                "sheet": "Totals",
                "table": 1,
                "row": row,
                "column": 1,
            },
        }

    document = DocumentParseResult.model_validate(
        {
            "document_id": str(DOCUMENT),
            "parser_version": "1",
            "document_type": "xlsx",
            "parse_status": "ok",
            "tables": [
                {
                    "table_id": "totals",
                    "location": {"kind": "xlsx", "sheet": "Totals", "table": 1},
                    "rows": [
                        {"row": 1, "cells": [cell(1, "Paid EUR", "text")]},
                        {"row": 2, "cells": [cell(2, "456", "decimal")]},
                        {"row": 3, "cells": [cell(3, None, "formula")]},
                    ],
                }
            ],
        }
    )
    schema = ExtractionSchema(fields=[field(unit="CNY", required=False)])
    bad, formula = table_records(document, "totals", {1: "amount"}, schema)
    assert bad.normalized_value is None and bad.review_status == "needs_review"
    assert formula.normalized_value is None and formula.review_status == "needs_review"
    valid = bad.model_copy(
        update={
            "id": UUID(int=3),
            "extracted_value": "457",
            "normalized_value": "457",
            "review_status": "proposed",
        }
    )
    records = mark_conflicts([bad, valid])
    assert records[0].review_status == "needs_review"
    conflict = records[1].conflict_group_id
    assert conflict is not None
    with pytest.raises(EvidenceError, match="unresolved"):
        render_standard_csv(schema, records, resolutions={str(conflict): str(bad.id)})


def test_explicit_cross_document_key_marks_conflict_without_coalescing_rows():
    first = section("Sales 12 CNY")
    second = section("Sales 13 CNY", document_id=OTHER)
    index = EvidenceIndex([first, second])
    schema = ExtractionSchema(fields=[field(unit="CNY")])
    claims = []
    for doc, value in ((first, "12"), (second, "13")):
        (loc,) = index.locations(doc.document_id, paragraph=1)
        claims.append(
            validate_candidate(
                proposal(
                    index,
                    document_id=doc.document_id,
                    logical_record_id=index.logical_record_id(doc.document_id, loc),
                    evidence_text=doc.sections[0].text,
                    extracted_value=value,
                    normalized_value=value,
                ),
                schema,
                index,
            )
        )
    assert all(record.conflict_group_id is None for record in mark_conflicts(claims))
    identity = {record.logical_record_id: "Beijing | 2026-01" for record in claims}
    left, right = mark_conflicts([*claims, claims[0]], verified_identity=identity)
    assert left.document_id != right.document_id
    assert left.conflict_group_id == right.conflict_group_id is not None
