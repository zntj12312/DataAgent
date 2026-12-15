"""P2 public plans only accept declared operations and versioned approvals."""

from uuid import uuid4

import pytest
from app.schemas.cleaning import Confirmation, NewCleaningPlan, output_schema
from app.schemas.workflow_documents import DocumentCell, ExtractionSchema
from pydantic import ValidationError


def schema() -> ExtractionSchema:
    return ExtractionSchema.model_validate(
        {
            "fields": [
                {
                    "field_id": "amount",
                    "display_name": "金额",
                    "description": "金额",
                    "semantic_definition": "成交金额",
                    "unit": "元",
                    "data_type": "decimal",
                }
            ]
        }
    )


def test_operations_are_ordered_and_derived_schema_uses_field_ids() -> None:
    plan = NewCleaningPlan(
        operations=[
            {
                "op": "handle_missing",
                "field": "amount",
                "strategy": "fill",
                "value": "0",
            },
            {"op": "mark_outliers", "field": "amount", "target": "amount_outlier"},
        ]
    )
    assert [operation.op for operation in plan.operations] == [
        "handle_missing",
        "mark_outliers",
    ]
    assert plan.risk == "high"
    fields = output_schema(schema(), plan).fields
    assert [(field.field_id, field.data_type) for field in fields] == [
        ("amount", "decimal"),
        ("amount_outlier", "boolean"),
    ]


@pytest.mark.parametrize(
    "operation",
    [
        {"op": "python", "code": "print(1)"},
        {"op": "normalize", "field": "amount", "mode": "strip", "expression": "1+1"},
        {"op": "handle_missing", "field": "amount", "strategy": "fill"},
        {"op": "handle_missing", "field": "amount", "strategy": "drop", "value": "0"},
        {"op": "deduplicate", "keys": ["amount", "amount"], "keep": "first"},
    ],
)
def test_unknown_or_ambiguous_operations_are_rejected(operation: dict) -> None:
    with pytest.raises(ValidationError):
        NewCleaningPlan(operations=[operation])


def test_keys_and_rules_have_to_use_the_approved_schema() -> None:
    plan = NewCleaningPlan(operations=[{"op": "merge_sources", "keys": ["amount"]}])
    with pytest.raises(ValueError, match="confirmed_identity_required"):
        output_schema(schema(), plan)
    assert output_schema(schema(), plan, identity_fields=["amount"]) == schema()
    unknown = NewCleaningPlan(
        operations=[{"op": "convert_type", "field": "unknown", "to": "decimal"}]
    )
    with pytest.raises(ValueError, match="unknown_cleaning_field"):
        output_schema(schema(), unknown)


def test_confirmation_requires_exact_refs_and_digest() -> None:
    with pytest.raises(ValidationError):
        Confirmation(
            plan_version_id=uuid4(),
            input_data_version_id=uuid4(),
            preview_fingerprint="not-a-sha",
            approve_high_risk=True,
        )


def test_pinned_gateway_omits_only_marked_missing_cells() -> None:
    location = {"kind": "csv", "table": 1, "row": 2, "column": 1}
    assert (
        DocumentCell.model_validate({"data_type": "empty", "location": location}).value
        is None
    )
    assert (
        DocumentCell.model_validate(
            {"data_type": "formula", "location": location}
        ).value
        is None
    )
    with pytest.raises(ValidationError):
        DocumentCell.model_validate({"data_type": "decimal", "location": location})
