"""P5 exact CSV fast path retains the standard P1 evidence validation."""

from uuid import UUID

import pytest
from app.schemas.workflow_documents import DocumentParseResult, ExtractionSchema
from app.services.document_evidence import EvidenceError, EvidenceIndex
from app.services.workflow_extraction import direct_csv_mapping, validated_records

SCHEMA = ExtractionSchema.model_validate(
    {
        "fields": [
            {
                "field_id": "region",
                "display_name": "地区",
                "description": "地区",
                "data_type": "text",
                "semantic_definition": "地区",
            },
            {
                "field_id": "sales",
                "display_name": "营收",
                "description": "营收",
                "data_type": "decimal",
                "semantic_definition": "营收",
            },
        ],
    }
)


def parsed(first="地区", second="营收", kind="csv"):
    def row(values, number):
        cells = [
            {
                "value": value,
                "data_type": "text",
                "location": {
                    "kind": kind,
                    "row": number,
                    "column": column,
                    "table": 1,
                },
            }
            for column, value in enumerate(values, 1)
        ]
        return {"row": number, "cells": cells}

    return DocumentParseResult.model_validate(
        {
            "document_id": str(UUID(int=1)),
            "document_type": kind,
            "parser_version": "test",

            "parse_status": "ok",
            "tables": [
                {
                    "table_id": "t1",
                    "location": {"kind": kind, "table": 1},
                    "rows": [row([first, second], 1), row(["北区", "12.30"], 2)],
                }
            ],
        }
    )


def test_confirmed_csv_mapping_creates_same_evidence_records():
    documents = [parsed()]
    outcome = direct_csv_mapping(documents, SCHEMA)
    records = validated_records(
        outcome, SCHEMA, documents, EvidenceIndex(documents), []
    )
    assert {item.field_id: item.normalized_value for item in records} == {
        "region": "北区",
        "sales": "12.3",
    }
    assert {item.source_location.row for item in records} == {2}


@pytest.mark.parametrize(
    "documents",
    [[parsed("地区", "销售额")], [parsed("地区", "地区")], [parsed(kind="xlsx")]],
)
def test_unregistered_mapping_does_not_silently_guess(documents):
    with pytest.raises(EvidenceError, match="csv_fast_path_schema_mismatch"):
        direct_csv_mapping(documents, SCHEMA)
