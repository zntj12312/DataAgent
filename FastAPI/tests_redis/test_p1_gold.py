"""Score a fixed synthetic P1 corpus against independently stated gold facts."""

from uuid import UUID

import pytest
from app.schemas.workflow_documents import CandidateField, ExtractionSchema
from app.services.document_evidence import EvidenceError, validate_candidate
from app.services.workflow_extraction import (
    ExtractionOutcome,
    prepare_catalog,
    validated_records,
)

from tests_redis.test_p1_evidence import field, section

FIRST = UUID(int=11)
SECOND = UUID(int=12)
GOLD = {
    (FIRST, "amount", "1200", 1),
    (SECOND, "amount", "1500", 2),
}
SCHEMA = ExtractionSchema(fields=[field(unit="CNY")])


def test_fixed_gold_precision_recall_locations_and_conflicts(capsys):
    documents = [
        section("Sales 1200 CNY", document_id=FIRST),
        section("Sales 1500 CNY", document_id=SECOND, paragraph=2),
    ]
    packet, evidence = prepare_catalog("Report original sales", documents, SCHEMA)
    claims = []
    for item in packet["fragments"]:
        observed = item["text"].split()[1]
        claims.append(
            CandidateField.model_validate(
                {
                    "logical_record_id": item["logical_record_id"],
                    "document_id": item["document_id"],
                    "field_id": "amount",
                    "source_location": item["source_location"],
                    "extracted_value": observed,
                    "normalized_value": observed,
                    "data_type": "decimal",
                    "unit": "CNY",
                    "evidence_text": item["text"],
                }
            )
        )
    output = ExtractionOutcome.model_validate(
        {
            "schema": packet["schema"],
            "table_mappings": [],
            "candidates": claims,
        }
    )
    result = validated_records(output, SCHEMA, documents, evidence, [])
    observed = {
        (
            record.document_id,
            record.field_id,
            record.normalized_value,
            record.source_location.paragraph,
        )
        for record in result
    }
    true_positives = len(observed & GOLD)
    assert (true_positives, len(observed), len(GOLD)) == (2, 2, 2)
    assert all(record.field_id == "amount" for record in result)
    assert all(record.conflict_group_id is None for record in result)
    with pytest.raises(EvidenceError) as rejection:
        validate_candidate(
            claims[0].model_copy(update={"normalized_value": "9999"}), SCHEMA, evidence
        )
    with capsys.disabled():
        print(
            f"P1 gold: precision {true_positives}/{len(observed)}, recall {true_positives}/{len(GOLD)}, "
            f"field mapping 2/2, exact source location 2/2, false conflicts 0/2, "
            f"unsupported candidate rejected 1/1 ({rejection.value})"
        )
