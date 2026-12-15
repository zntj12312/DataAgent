"""No provider or network. Pin the rejected proposal, not its answers."""

import json
from pathlib import Path
from types import SimpleNamespace as Row
from uuid import uuid4

import pytest
from app.schemas.analysis_workflow import AnalysisRequest
from app.schemas.report_workflow import ReportCreate
from app.services.analysis_runner import (
    AnalysisFailure,
    check_plan_binding,
    valid_complete,
)
from app.services.report_evidence import ReportFailure, freeze_claims


def proposal():
    return json.loads(
        (Path(__file__).parent / "enterprise_retail" / "first_proposal.json").read_text(
            encoding="utf-8"
        )
    )


def test_original_ten_metrics():
    fixture = proposal()
    assert fixture["rejection"] == "analysis_metric_limit"
    plan = fixture["plan"]
    assert len(plan["metric_definitions"]) == 10
    request = AnalysisRequest(
        kind="analysis",
        source_data_version_id=uuid4(),
        **{
            k: v
            for k, v in plan.items()
            if k not in ("metric_scopes", "implementation_notes")
        },
    )
    assert len(request.metric_definitions) == 10


def report_test_data():
    owner, workflow, data, version = (uuid4() for _ in range(4))
    ids = ["alpha", "beta"]
    plan = Row(
        id=version,
        user_id=owner,
        workflow_id=workflow,
        source_data_version_id=data,
        definition={
            "metric_definitions": [{"id": x} for x in ids],
            "metric_batches": [ids[:1], ids[1:]],
        },
    )
    packet = {
        "scope": {
            "metric_definitions": [],
            "expected_outputs": ["table"],
            "fact_refs": [],
        }
    }
    pairs = []
    for mid in ids:
        key, proof, attempt = uuid4(), uuid4(), uuid4()
        c = Row(
            id=key,
            user_id=owner,
            workflow_id=workflow,
            source_data_version_id=data,
            claim_type="numeric",
            claim={"metric_id": mid, "value": "1", "evidence_refs": [str(attempt)]},
            plan_version_id=version,
            latest_verification_id=proof,
            verification_status="passed",
            execution_attempt_id=attempt,
        )
        v = Row(
            id=proof,
            claim_id=key,
            user_id=owner,
            method="sum",
            status="passed",
            result={"recomputed": "1"},
            evidence_sha256="b" * 64,
        )
        pairs.append((c, v))
    return plan, packet, pairs


def test_claims_across_batches():
    version, packet, pairs = report_test_data()
    for _, record in pairs:
        record.status = "needs_review"
        record.method = "execution"
        record.result = {"status": "submitted", "code": "submission_recorded", "method": "execution"}
    assert valid_complete(packet, [version], pairs)
    assert not valid_complete(packet, [version], pairs[:1])
    assert not valid_complete(packet, [version], pairs[:1] * 2)
    pairs[1][0].plan_version_id = uuid4()
    assert not valid_complete(packet, [version], pairs)
    pairs[1][0].plan_version_id = version.id
    pairs[1][0].execution_attempt_id = pairs[0][0].execution_attempt_id
    assert not valid_complete(packet, [version], pairs)


def test_stale_claim_cannot_publish():
    version, _, pairs = report_test_data()
    claim, proof = pairs[0]
    db = {item.id: item for pair in pairs for item in pair}
    db[version.id] = version
    session = Row(get=lambda model, key, **kwargs: db[key])
    assert (
        len(freeze_claims(session, version, version.id, [c.id for c, v in pairs])) == 2
    )
    proof.status = "failed"
    with pytest.raises(ReportFailure):
        freeze_claims(session, version, version.id, [claim.id])
    proof.status = "passed"
    claim.latest_verification_id = uuid4()
    db[claim.latest_verification_id] = proof
    with pytest.raises(ReportFailure):
        freeze_claims(session, version, version.id, [claim.id])


def test_incomplete_conflicting_and_unowned_report_evidence():
    version, _, pairs = report_test_data()
    db = {item.id: item for pair in pairs for item in pair}
    db[version.id] = version
    session = Row(get=lambda model, key, **kwargs: db[key])
    a, b = (c for c, _ in pairs)
    with pytest.raises(ReportFailure):
        freeze_claims(session, version, version.id, [a.id])
    b.user_id = uuid4()
    with pytest.raises(ReportFailure):
        freeze_claims(session, version, version.id, [a.id, b.id])
    b.user_id = a.user_id
    b.claim["metric_id"] = a.claim["metric_id"]
    with pytest.raises(ReportFailure):
        freeze_claims(session, version, version.id, [a.id, b.id])
    b.claim["metric_id"] = "beta"
    b.execution_attempt_id = None
    with pytest.raises(ReportFailure):
        freeze_claims(session, version, version.id, [a.id, b.id])


def test_latest_fact_replaces_prior_verdict():
    plan, packet, pairs = report_test_data()
    packet["scope"]["fact_refs"] = ["source"]
    packet["scope"]["metric_definitions"] = plan.definition["metric_definitions"]
    fact = Row(
        plan_version_id=plan.id, claim_type="fact", claim={"evidence_refs": ["source"]}
    )
    for _, record in pairs:
        record.status = "needs_review"
        record.method = "execution"
        record.result = {"status": "submitted", "code": "submission_recorded", "method": "execution"}
    pairs.append((fact, Row(status="needs_review", method="source", result={
        "status": "submitted", "code": "submission_recorded", "method": "source"
    })))
    assert valid_complete(packet, [plan], pairs)
    pairs.append((fact, Row(status="failed", result={})))
    assert not valid_complete(packet, [plan], pairs)


def test_receipt_cannot_omit_or_repeat_a_batch_member():
    metric = {"id": "net", "method": "sum", "field": "amount", "unit": "元"}
    packet = {
        "scope": {
            "metric_definitions": [],
            "fact_refs": [],
            "filters": [],
            "dimensions": [],
            "time_range": None,
            "assumptions": [],
            "expected_outputs": ["table"],
        },
        "source_data_version_id": str(uuid4()),
        "analysis_goal": "net",
        "batch_policy": {"version": 1, "size": 2},
    }
    packet["budget"] = {"executions": 2, "submissions": 5}
    packet["schema"] = {
        "fields": [
            {
                "field_id": "amount",
                "display_name": "amount",
                "description": "amount",
                "semantic_definition": "amount",
                "data_type": "decimal",
                "unit": "元",
            }
        ]
    }
    for batches in ([["net", "net"]], [], [["unrelated"]]):
        definition = packet["scope"] | {
            "metric_definitions": [metric],
            "metric_batches": batches,
            "analysis_goal": "net",
            "source_data_version_id": packet["source_data_version_id"],
        }
        with pytest.raises(AnalysisFailure):
            check_plan_binding(packet, definition)


def test_report_does_not_truncate_claims():
    refs = [uuid4() for _ in range(14)]
    req = ReportCreate(
        workflow_id=uuid4(),
        data_version_id=uuid4(),
        analysis_plan_version_id=uuid4(),
        template_version_id=uuid4(),
        claim_ids=refs,
    )
    assert req.claim_ids == refs


def test_v2_plan_has_no_fixed_metric_count_but_requires_full_order_and_capacity(
    monkeypatch,
):
    from app.services.analysis_admission import analysis_resources, settings
    from app.services.analysis_runner import final_failure, pending_analysis

    monkeypatch.setattr(settings, "P3_MODEL_BUDGET", 48)
    monkeypatch.setattr(settings, "P3_METRICS_PER_BATCH", 8)
    monkeypatch.setattr(settings, "P3_EXECUTION_BUDGET", None)
    monkeypatch.setattr(settings, "P3_SUBMISSION_BUDGET", None)
    capacities = analysis_resources(3)
    assert capacities["executions"] == 15 and capacities["submissions"] == 123
    monkeypatch.setattr(settings, "P3_EXECUTION_BUDGET", 1)
    monkeypatch.setattr(settings, "P3_SUBMISSION_BUDGET", 8)
    metrics = [{"id": f"k{i}"} for i in range(137)]
    ids = [m["id"] for m in metrics]
    original = {"metric_definitions": metrics, "fact_refs": ["a", "b"]}
    packet = {
        "scope": original,
        "batch_policy": {"version": 2, "size": 8},
        "source_data_version_id": str(uuid4()),
        "budget": analysis_resources(2),
    }
    batches = [ids[i : i + 8] for i in range(0, len(metrics), 8)]
    definition = original | {"metric_batches": batches}
    check_plan_binding(packet, definition)
    for bad in (batches[:-1], batches[::-1], batches + batches[:1]):
        with pytest.raises(AnalysisFailure):
            check_plan_binding(packet, definition | {"metric_batches": bad})
    with pytest.raises(AnalysisFailure):
        check_plan_binding(
            packet | {"batch_policy": {"version": 1, "size": 8}}, definition
        )
    plan = Row(id=uuid4(), definition=definition)

    def pair(key, status="passed", kind="numeric", version=plan.id):
        uid = uuid4()
        return (
            Row(
                id=uid,
                plan_version_id=version,
                claim_type=kind,
                claim={"metric_id": key, "evidence_refs": [key]},
            ),
            Row(claim_id=uid, status="needs_review" if status == "passed" else status,
                method="execution", result={"status": "submitted", "code": "submission_recorded", "method": "execution"}),
        )

    pairs = [
        pair("k0"),
        pair("k1"),
        pair("k1", "failed"),
        pair("k2", version=uuid4()),
        pair("a", kind="fact"),
    ]
    pending = pending_analysis(packet, [plan], pairs, "resource_limit")
    assert pending["missing_metrics"] == ids[1:] and pending["submitted_count"] == 1
    assert pending["missing_facts"] == ["b"]
    assert not valid_complete(packet, [plan], [])
    assert (
        final_failure(False, "analysis_batch_budget_exhausted", {"executions": 1})
        == "analysis_budget_exhausted"
    )


def test_pending_list_matches_only_the_current_job_plan_and_version(monkeypatch):
    from unittest.mock import Mock
    from app.api.routes import workflows as routes

    user = Row(id=uuid4())
    workflow = Row(
        id=uuid4(),
        user_id=user.id,
        status="needs_review",
        phase="analysis_done",
        context_revision=4,
    )
    job = Row(
        id=uuid4(),
        phase="analysis",
        status="failed",
        failure_code="analysis_needs_review",
    )
    pending = {
        "version": str(uuid4()),
        "plan_id": str(uuid4()),
        "reason": "resource_limit",
        "missing_metrics": ["a", "b"],
        "submitted_count": 1,
        "missing_facts": [],
    }
    context = {
        "analysis_pending": pending,
        "source_data_version_id": pending["version"],
        "active_plan_version": pending["plan_id"],
        "last_committed_effect_id": str(job.id),
    }
    session = Mock()
    session.get.return_value = workflow
    session.exec.return_value.one_or_none.return_value = None
    monkeypatch.setattr(routes, "latest_job", lambda *args: job)
    monkeypatch.setattr(
        routes, "read_revision", lambda *args: Row(context_json=context)
    )
    result = routes.read_workflow(workflow.id, session, user)
    assert result["status"] == "needs_review" and result["analysis_pending"] == pending
    for field in (
        "last_committed_effect_id",
        "active_plan_version",
        "source_data_version_id",
    ):
        with monkeypatch.context() as patch:
            patch.setitem(context, field, str(uuid4()))
            assert "analysis_pending" not in routes.read_workflow(
                workflow.id, session, user
            )


def test_scope_limits_follow_verifier_and_total_bytes():
    request = dict(
        kind="analysis",
        source_data_version_id=uuid4(),
        analysis_goal="measure",
        dimensions=[f"col{i}" for i in range(16)],
        filters=[{"field": "units", "op": "gte", "value": str(i)} for i in range(64)],
        fact_refs=[uuid4() for _ in range(64)],
    )
    assert len(AnalysisRequest(**request, assumptions=["x"] * 100).assumptions) == 100
    with pytest.raises(ValueError, match="analysis_payload_limit"):
        AnalysisRequest(**request, assumptions=["量" * 1000] * 40)
    for field, extra in {
        "dimensions": "more",
        "filters": {"field": "units", "op": "gte", "value": "100"},
        "fact_refs": uuid4(),
    }.items():
        with pytest.raises(ValueError, match="too_long"):
            AnalysisRequest(**(request | {field: request[field] + [extra]}))
