"""Replay an isolated, real AIO artifact receipt through the business boundary."""

import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace as Row
from uuid import UUID, uuid4

import pytest
from app.services import analysis_runner as runner
from app.services.report_coverage import from_receipt
from app.services.report_evidence import ReportFailure, freeze_claims


@pytest.mark.skipif(not os.getenv("TEST_ARTIFACT"), reason="requires AIO fixture")
def test_document_receipt(monkeypatch):
    raw = json.loads(Path(os.environ["TEST_ARTIFACT"]).read_text("utf-8"))
    packet, bundle = raw["packet"], raw["bundle"]
    job = Row(
        id=UUID(packet["job_id"]),
        generation=1,
        user_id=uuid4(),
        workflow_id=UUID(packet["workflow_id"]),
    )
    source = Row(
        id=UUID(packet["source_data_version_id"]), content_sha256=packet["input_sha256"]
    )
    plan = Row(
        id=uuid4(),
        user_id=job.user_id,
        workflow_id=job.workflow_id,
        source_data_version_id=source.id,
    )
    versions = runner.plan_rows(job, packet, source, bundle, plan)
    v = versions[-1]
    monkeypatch.setattr(runner, "artifact", lambda owner, key, *args: Row(id=key))
    attempts, candidates = runner.attempt_rows(
        job, source, bundle, {v.id: v.definition}, packet["budget"], []
    )

    def receive(b):
        return runner.claim_rows(
            job, source, packet, b, versions, attempts, candidates, []
        )

    claims = receive(bundle)
    assert runner.valid_complete(packet, versions, claims)
    assert from_receipt(packet, versions, claims)["complete"]
    assert len(claims) == 1 and runner.submitted(claims[0][1])
    row, check = claims[-1]
    row.verification_status = check.status
    row.latest_verification_id = check.id
    objects = {row.id: row, check.id: check, v.id: v}
    session = Row(get=lambda table, key, **kw: objects.get(key))
    result = freeze_claims(session, plan, v.id, [row.id])[0]
    assert "销售合计" in result["value"] and result["value"] == row.claim["value"]
    assert result["value"] == candidates[row.execution_attempt_id]["analysis"]
    from app.api.routes.analysis_workflow_reads import claim_view
    assert claim_view(row, check)["available"]
    assert not claim_view(row, None)["available"]
    if output := os.getenv("TEST_HANDOFF"):
        material = {
            "protocol": result["protocol"],
            "format": "docx",
            "goal": packet["analysis_goal"],
            "revision_note": None,
            "plan": v.definition["intent"],
            "template_type": "blank_template",
            "feedback": None,
            "workflow_steps": [],
            "evidence": result,
            "requirements": {},
            "sources": {},
        }
        with Path(output).open("x", encoding="utf8") as handle:
            json.dump(material, handle, ensure_ascii=False)
    for k in ("method", "status", "evidence_sha256", "code"):
        bad = copy.deepcopy(bundle)
        bad["claims"][-1]["receipt"][k] = "changed"
        with pytest.raises(runner.AnalysisFailure):
            receive(bad)
    for k in ("attempt_id", "receipt_id", "claim_id", "plan_version_id"):
        bad = copy.deepcopy(bundle)
        bad["claims"][-1][k] = str(uuid4())
        with pytest.raises(runner.AnalysisFailure):
            receive(bad)
    bad = copy.deepcopy(bundle)
    bad["claims"][-1]["claim"]["value"] = "changed"
    with pytest.raises(runner.AnalysisFailure):
        receive(bad)
    row.claim["value"] += "changed"
    with pytest.raises(ReportFailure):
        freeze_claims(session, plan, v.id, [row.id])
    row.claim["value"] = result["value"]
    check.method = "other"
    with pytest.raises(ReportFailure):
        freeze_claims(session, plan, v.id, [row.id])
    check.method = "execution"
    check.status = "failed"
    with pytest.raises(ReportFailure):
        freeze_claims(session, plan, v.id, [row.id])


def test_autonomous_report_lifecycle():
    from base64 import b64encode
    from hashlib import sha256
    from time import monotonic

    from app.services.cleaning_storage import digest
    from app.services.report_author import deliver

    class Office:
        verdict = "pass"
        swap = False

        def office(self, op, fmt, **kwargs):
            material = kwargs["report"]
            raw = b"PK\x03\x04" + str(material["delivery"]["revision"]).encode()
            receipt = {
                "sha256": sha256(raw).hexdigest(),
                "template_sha256": sha256(kwargs["template"]).hexdigest(),
            }
            if op == "render":
                return receipt | {
                    "workspace": {"model_calls": 1},
                    "content_b64": b64encode(raw).decode(),
                    "material_sha256": digest(material),
                }
            return receipt | {
                "passed": True,
                "byte_size": len(raw),
                "render_mode": "model-cli.v2",
                "readback_items": 7,
            }

        def review(self, stage, context, revision):
            if revision:
                assert context["material"]["feedback"] == "补充门店归属"
            return {
                "workspace": {
                    "model_calls": 2,
                    "commands": [{"observed": True, "exit_code": 0}],
                },
                "mode": "offline",
                "result": {
                    "decision": self.verdict if revision else "revise",
                    "artifact_sha256": "x" if self.swap else context["artifact_sha256"],
                    "material_sha256": digest(context["material"]),
                    "reason": "补充门店归属",
                },
            }

    office = Office()
    report = Row(evidence_sha256="f" * 64, request_goal="门店分析")

    def run():
        return deliver(
            office,
            report,
            "docx",
            b"synthetic",
            {"workflow_steps": []},
            lambda: None,
            monotonic() + 30,
            2,
        )

    review, product = run()
    assert review["state"] == "ready_for_review" and len(review["history"]) == 2
    assert product[-1]["model_calls"] == 6
    office.swap = True
    assert run()[0]["reason"] == "review_evidence_invalid"
    office.swap = False
    office.verdict = "needs_review"
    review, product = run()
    assert review["issues"][0]["action"] == "clarify" and product is None


def test_report_preserves_evidence_without_reactivating_old_values():
    from app.services.report_review import source_context

    owner, doc = uuid4(), str(uuid4())
    rows = [
        {
            "fact_id": key, "document_id": doc, "sha256": "a" * 64, "name": key,
            "conflict_id": "branch/period", "evidence": quote, "approval": state,
            "source_location": {"page": page}, "review_status": "confirmed",
        }
        for page, (key, state, quote) in enumerate([
            ("old", "observed", "Original 80"), ("current", "approved", "Effective 50"),
            ("later", "rejected", "Rejected 40"),
        ], 1)
    ]
    quality = {
        "profile": "retail-v1", "validation": "passed", "mapping": {},
        "sources": {doc: {"sha256": "a" * 64, "status": "ok"}}, "business": rows,
        "decisions": [{"scope": "branch/period", "selected_id": "current"}],
    }
    source = Row(user_id=owner, parent_version_id=None, id=uuid4(), extraction_version_id=uuid4(),
                 schema_definition={}, quality_json=quality, lineage_sha256="l", content_sha256="c")
    report = Row(user_id=owner, data_version_id=source.id)
    records = Row(get=lambda *args: source)
    claim = {"claim_id": str(uuid4()), "protocol": "model-cli.v2"}
    context = source_context(records, report, [claim])
    assert context["statements"] == ["Effective 50"]
    history = context["approval_history"]
    assert [item["chosen"] for item in history] == [False, True, False]
    assert all(item["effective_id"] == "current" for item in history)
    assert history[0]["location"] == {"page": 1}
    assert history[2]["approval"] == "rejected"
    assert "approval_history" not in source_context(records, report, [claim | {"protocol": "old"}])
    rows[0]["sha256"] = "b" * 64
    with pytest.raises(ReportFailure, match="report_unit_evidence_invalid"):
        source_context(records, report, [claim])


def test_replay_stops_before_the_requested_audit():
    from base64 import b64encode
    from hashlib import sha256

    from tests_redis.enterprise_retail.report_replay import replay_prefix

    owner, job = uuid4(), uuid4()
    phases = {}

    def add(name, result):
        handle = f"p4-office:fastapi-{owner.hex}:{job}:{name}"
        phases[name] = ("e" * 64, sha256(handle.encode()).hexdigest()[:32], json.dumps(result))

    def render(raw):
        return {
            "format": "docx",
            "sha256": sha256(raw).hexdigest(),
            "content_b64": b64encode(raw).decode(),
            "material_sha256": "a" * 64,
        }

    old, draft = render(b"original"), render(b"revision")
    add("render", old)
    review = {
        "fingerprint": "e" * 64,
        "mode": "deepseek",
        "result": {
            "decision": "revise",
            "artifact_sha256": old["sha256"],
            "material_sha256": old["material_sha256"],
        },
    }
    add("review:report:0", review)
    add("render:1", draft)
    add("review:report:1", {"result": {"decision": "pass"}})
    assert len(replay_prefix(phases, old["sha256"], job, owner)) == 1
    assert [op for op, *_ in replay_prefix(phases, draft["sha256"], job, owner)] == [
        "render", "review:report:0", "render:1",
    ]
    with pytest.raises(ValueError, match="different_owner_or_job"):
        replay_prefix(phases, draft["sha256"], job, uuid4())
    with pytest.raises(ValueError, match="different_owner_or_job"):
        replay_prefix(phases, draft["sha256"], uuid4(), owner)
    add("render:1", draft | {"content_b64": old["content_b64"]})
    with pytest.raises(ValueError, match="wrong_draft"):
        replay_prefix(phases, draft["sha256"], job, owner)
    review["result"]["decision"] = "pass"
    add("review:report:0", review)
    with pytest.raises(ValueError, match="invalid_prior_revision"):
        replay_prefix(phases, draft["sha256"], job, owner)
