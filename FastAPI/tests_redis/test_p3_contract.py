"""P3 public input is a scoped plan request, never executable code."""

from uuid import uuid4

import pytest
from app.schemas.analysis_workflow import AnalysisRequest, assert_scope
from app.schemas.workflow_documents import ExtractionSchema
from pydantic import ValidationError


def schema() -> ExtractionSchema:
    return ExtractionSchema.model_validate({"fields": [
        {"field_id": key, "display_name": key, "description": key, "semantic_definition": key,
         "data_type": kind, "unit": unit}
        for key, kind, unit in (("amount", "decimal", "CNY"), ("month", "month", None),
                                ("store", "text", None))
    ]})


def body() -> dict:
    return {"kind": "analysis", "analysis_goal": "Summarize sales per month",
            "source_data_version_id": str(uuid4()),
            "metric_definitions": [{"id": "sales", "method": "sum", "field": "amount", "unit": "CNY"}],
            "dimensions": ["store"], "expected_outputs": ["table", "chart"],
            "time_range": {"field": "month", "start": "2026-01", "end": "2026-04", "grain": "month"}}


def test_signed_fields_and_half_open_window() -> None:
    request = AnalysisRequest.model_validate(body())
    scope = assert_scope(request, schema())
    assert scope["time_range"]["end"] == "2026-04"
    assert scope["metric_definitions"][0]["field"] == "amount"
    assert scope["metric_definitions"][0]["unit"] == "CNY"


@pytest.mark.parametrize("extra", [{"python": "print(1)"}, {"sql": "select 1"}, {"owner_id": str(uuid4())}])
def test_payload_rejects_execution_or_identity_fields(extra: dict) -> None:
    with pytest.raises(ValidationError):
        AnalysisRequest.model_validate(body() | extra)


def test_wrong_metric_or_denominator_is_rejected() -> None:
    invalid = body()
    invalid["metric_definitions"][0]["field"] = "secret_amount"
    with pytest.raises(ValueError, match="analysis_unknown_field"):
        assert_scope(AnalysisRequest.model_validate(invalid), schema())
    invalid = body()
    invalid["metric_definitions"][0]["unit"] = "USD"
    with pytest.raises(ValueError, match="analysis_unit_mismatch"):
        assert_scope(AnalysisRequest.model_validate(invalid), schema())


def test_long_explanations_and_mixed_unit_ratio():
    definitions = schema()
    definitions.fields.append(definitions.fields[0].model_copy(
        update={"field_id":"qty", "display_name":"qty", "unit":"件"}))
    request = body()
    request["assumptions"] = ["口径"*200]
    metric = request["metric_definitions"][0]
    metric.update(method="ratio", other_field="qty", unit="CNY/件")
    assert assert_scope(AnalysisRequest.model_validate(request), definitions)["assumptions"] == request["assumptions"]
    metric["unit"] = "%"
    with pytest.raises(ValueError, match="unit_mismatch"):
        assert_scope(AnalysisRequest.model_validate(request), definitions)
