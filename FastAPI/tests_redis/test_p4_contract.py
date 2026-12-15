import pytest
from app.schemas.report_workflow import ReportCreate, TemplateCreate, TemplateEdit
from app.services.report_content import ReportFailure, build_report, output_rows
from pydantic import ValidationError

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"


def test_api_templates_and_reports_have_bounded_identity_contracts():
    assert TemplateCreate(
        source_id=A, display_name="季度报告", template_type="blank_template"
    ).source_id.hex
    with pytest.raises(ValidationError):
        TemplateCreate(
            source_id=A, display_name="Bad", template_type="blank_template", owner=A
        )
    with pytest.raises(ValidationError):
        ReportCreate(
            workflow_id=A,
            data_version_id=A,
            analysis_plan_version_id=A,
            template_version_id=A,
            claim_ids=[B, B],
        )
    with pytest.raises(ValidationError):
        TemplateEdit(
            report_sections=[
                {"id": "intro", "title": "overview"},
                {"id": "intro", "title": "duplicate"},
            ]
        )


def test_verified_exact_values_and_group_keys_survive_serialization():
    rows = output_rows(
        {
            "claim_id": A,
            "verification_id": B,
            "metric": "sales",
            "unit": "CNY",
            "value": [
                {
                    "groups": {"region": "北京"},
                    "period": "2026-01",
                    "value": "9007199254740993.12",
                }
            ],
            "period": "",
            "method": "sum",
            "filters": [],
        }
    )
    assert rows[0]["value"] == "9007199254740993.12"
    assert rows[0]["period"] == "2026-01"
    assert rows[0]["scope"] == "sum | region=北京"


def test_model_cannot_inject_numbers_omit_claims_or_move_chart():
    spec = {
        "display_name": "Report",
        "unresolved_rules": [],
        "report_sections": [
            {
                "id": "sales",
                "title": "Sales",
                "level": 1,
                "required": True,
                "metric_ids": ["sales"],
                "chart_required": True,
                "headers": [],
                "column_widths": [],
            },
        ],
    }
    facts = {
        A: {
            "claim_id": A,
            "verification_id": B,
            "metric": "sales",
            "unit": "CNY",
            "value": "42.25",
            "period": "2026-01",
            "method": "sum",
            "filters": [],
            "chart_ref": B,
        }
    }
    section = {
        "section_id": "sales",
        "claim_refs": [A],
        "chart_refs": [B],
        "content_blocks": [
            {"kind": "table", "refs": [A]},
            {"kind": "chart", "refs": [B]},
        ],
    }
    assert (
        build_report(spec, facts, {"sections": [section], "unresolved_items": []})[
            "sections"
        ][0]["rows"][0]["value"]
        == "42.25"
    )
    for changed in (
        section | {"text": "Sales reached 9000"},
        section | {"claim_refs": []},
        section | {"chart_refs": [A]},
    ):
        with pytest.raises(ReportFailure):
            build_report(spec, facts, {"sections": [changed], "unresolved_items": []})


def test_report_freeze_uses_only_current_passed_verification():
    from types import SimpleNamespace
    from uuid import UUID

    from app.analysis_models import AnalysisClaim, ClaimVerification
    from app.services.report_evidence import freeze_claims

    owner, version, data, workflow = (UUID(int=item) for item in range(3, 7))
    claim_id, proof_id = UUID(A), UUID(B)
    plan = SimpleNamespace(
        user_id=owner, workflow_id=workflow, source_data_version_id=data
    )
    claim = AnalysisClaim(
        id=claim_id,
        user_id=owner,
        plan_version_id=version,
        workflow_id=workflow,
        source_data_version_id=data,
        latest_verification_id=proof_id,
        verification_status="passed",
        claim_type="numeric",
        claim={"metric_id": "sales", "value": "44.30", "unit": "CNY"},
    )
    proof = ClaimVerification(
        id=proof_id,
        user_id=owner,
        claim_id=claim_id,
        ordinal=1,
        status="passed",
        method="sum",
        result={"recomputed": "44.3"},
        evidence_sha256="a" * 64,
    )

    class Store:
        def get(self, model, identifier, **_):
            return {
                (AnalysisClaim, claim_id): claim,
                (ClaimVerification, proof_id): proof,
            }.get((model, identifier))

    rows = freeze_claims(Store(), plan, version, [claim_id])
    assert rows[0]["value"] == "44.30" and rows[0]["verification_id"] == B
    for state in ("failed", "needs_review", "unverifiable"):
        proof.status = state
        with pytest.raises(ReportFailure, match="report_claim_unverified"):
            freeze_claims(Store(), plan, version, [claim_id])
    proof.status, proof.claim_id = "passed", UUID(int=10)
    with pytest.raises(ReportFailure, match="report_claim_unverified"):
        freeze_claims(Store(), plan, version, [claim_id])


def test_template_and_report_use_byte_budget_instead_of_business_counts():
    from uuid import uuid4

    ids = [f"item_{n}" for n in range(101)]
    section = {"id": "sales", "title": "Sales", "metric_ids": ids}
    spec = TemplateEdit(
        report_sections=[section],
        metrics=ids,
        unresolved_rules=ids,
        chart_requirements=ids,
    )
    assert (
        spec.metrics
        == spec.report_sections[0].metric_ids
        == spec.unresolved_rules
        == ids
    )
    claims = [uuid4() for _ in ids]
    request = ReportCreate(
        workflow_id=A,
        data_version_id=A,
        analysis_plan_version_id=A,
        template_version_id=A,
        claim_ids=claims,
    )
    assert request.claim_ids == claims
    with pytest.raises(ValidationError, match="report_payload_limit"):
        TemplateEdit(report_sections=[section], metrics=["值" * 150] * 250)
