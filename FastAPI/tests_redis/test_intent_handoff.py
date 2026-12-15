"""Cross-repository replay. Only use synthetic receipts from the isolated agent test."""

import json
import os
from pathlib import Path
from types import SimpleNamespace as Row
from uuid import UUID, uuid4

import pytest
from app.services import analysis_runner as runner
from app.services import report_review
from app.services.report_coverage import from_receipt, review_contract
from app.services.report_evidence import ReportFailure, freeze_claims
from app.services.report_fidelity import analysis_handoff, writing_context


def test_recalculation_handoff():
    evidence = {"points": {"p0": {"sections": ["s"], "metric": "net"}}}
    req = {"id": "r", "section": "s", "text": "分别核对明细与月报"}
    item = {
        "requirement": "r",
        "location": "s",
        "paragraph": 0,
        "points": ["p0"],
        "reason": "漏了退款",
        "advice": "核对口径",
        "action": "recalculate",
        "command": "private",
    }
    issues = report_review.review(
        "calculation", [req], evidence, {"template": {"s": {}}, "items": [item]}
    )
    feedback = report_review.calculation_feedback(issues + [{"action": "rewrite"}])
    assert feedback[0]["affected_outputs"] == ["net"]
    assert feedback[0]["original"] == req["text"]
    assert feedback[0]["reason"] == "漏了退款"
    assert len(feedback) == 1 and "command" not in feedback[0]
    ctx = review_contract(
        {"review_recalculation": {"feedback": feedback}}, {}, {"fields": []}
    )
    assert ctx["repair"] == feedback


@pytest.mark.skipif(
    not os.getenv("TEST_INTENT_EVIDENCE"), reason="needs offline AIO receipt"
)
def test_real_intent_receipt_and_writer(monkeypatch):
    raw = json.loads(
        (Path(os.environ["TEST_INTENT_EVIDENCE"]) / "intent.json").read_text("utf-8")
    )
    packet, bundle = raw["packet"], raw["bundle"]
    job = Row(
        id=UUID(packet["job_id"]),
        user_id=uuid4(),
        workflow_id=UUID(packet["workflow_id"]),
    )
    source = Row(id=UUID(packet["source_data_version_id"]))
    plan = Row(
        id=uuid4(),
        user_id=job.user_id,
        workflow_id=job.workflow_id,
        source_data_version_id=source.id,
    )
    versions = runner.plan_rows(job, packet, source, bundle, plan)
    vid = versions[-1].id
    attempts = {
        UUID(i["attempt_id"]): Row(analysis_plan_version_id=vid, status="succeeded", environment=i["environment"])
        for i in bundle["attempts"]
    }
    candidates = {
        UUID(i["attempt_id"]): i["candidate"]["results"] for i in bundle["attempts"]
    }
    monkeypatch.setattr(runner, "artifact", lambda owner, key, *args: Row(id=key))

    def receive():
        return runner.claim_rows(
            job, source, packet, bundle, versions, attempts, candidates, []
        )

    claims = receive()
    assert len(claims) == 1 and runner.submitted(claims[0][1])
    row, verdict = claims[-1]
    assert runner.valid_complete(packet, versions, claims)
    assert from_receipt(packet, versions, claims)["complete"]
    row.verification_status = verdict.status
    row.latest_verification_id = verdict.id
    objects = {vid: versions[-1], row.id: row, verdict.id: verdict}
    session = Row(get=lambda table, key, **kw: objects.get(key))
    fact = freeze_claims(session, plan, vid, [row.id])[0]
    assert fact["value"] == "0"
    ref = str(row.id)
    facts = {ref: fact}
    writing = writing_context(
        "对账",
        {},
        facts,
        [{"id": "s", "title": "对账", "required": True, "claim_ids": [ref]}],
    )
    guide = analysis_handoff(
        versions[-1].definition,
        facts,
        writing,
        {ref: row.claim["candidate_text"], "other": "foreign"},
    )
    assert guide["outputs"] == [
        {
            "points": ["p0"],
            "definition": "门店实收总和减去明细金额总和，空值忽略",
            "inputs": ["net", "amount"],
            "observation": "仅限总额对账",
        }
    ]
    assert "foreign" not in str(guide) and ref not in str(guide)
    row.latest_verification_id = uuid4()
    with pytest.raises(ReportFailure):
        freeze_claims(session, plan, vid, [row.id])
    entry = bundle["claims"][-1]
    entry["receipt"]["method"] = "forged"
    with pytest.raises(runner.AnalysisFailure):
        receive()
    versions[-1].definition["metric_definitions"][0]["parameters"]["inputs"] = ["other"]
    with pytest.raises(runner.AnalysisFailure):
        runner.check_plan_binding(packet, versions[-1].definition)


def test_mixed_review_routes_only_calculation_once(monkeypatch):
    from app.api.routes import workflows
    from app.services import report_runner, workflow_context, workflow_queue

    row = Row(
        id=uuid4(),
        data_version_id="v",
        analysis_plan_version_id="p",
        evidence_sha256="e",
    )
    workflow = Row(status="needs_review", context_revision=2)
    ctx = {
        "analysis_purpose": "report",
        "analysis_scope": {"fact_refs": [], "metric_definitions": []},
        "source_data_version_id": "v",
        "active_plan_version": "p",
    }
    review = {
        "spec_sha256": "s",
        "sources_sha256": "src",
        "issues": [
            {"action": "rewrite", "original": "语气", "requirement": "r0"},
            {
                "action": "recalculate",
                "original": "核对净收入",
                "requirement": "r1",
                "reason": "分母缺少未核销订单",
                "affected_outputs": ["net"],
                "advice": "检查左连接",
            },
        ],
    }
    log = []
    monkeypatch.setattr(
        report_runner, "live_evidence", lambda *args: log.append("evidence")
    )
    monkeypatch.setattr(
        workflow_queue, "check_workflow_admission", lambda session: log.append("queue")
    )

    def advance(session, wf, stage, values, expected_revision):
        assert wf is workflow and stage == "analysis" and expected_revision == 2
        log.append(values)

    monkeypatch.setattr(workflow_context, "advance_revision", advance)
    monkeypatch.setattr(
        workflows,
        "enqueue",
        lambda session, wf, kind: Row(id="repair") if kind == "analysis" else None,
    )
    report_review.queue_recalculation(None, workflow, row, ctx, review)
    assert log[:2] == ["evidence", "queue"]
    assert review["follow_up_job_id"] == "repair"
    assert "语气" not in log[2]["analysis_goal"]
    follow = log[2]["review_recalculation"]
    assert follow["feedback"][0]["advice"] == "检查左连接"
    assert follow["requirements"] == ["r1"]
    report_review.queue_recalculation(
        None, workflow, row, ctx | {"review_recalculation": follow}, review
    )
    review["issues"].append({"action": "clarify"})
    report_review.queue_recalculation(None, workflow, row, ctx, review)
    assert len(log) == 3

    row.template_version_id = uuid4()
    row.request_goal = "对账，并解释各店差异"
    delivery = {"purpose":"report", "template":str(row.template_version_id), "auto_report_id":str(row.id),
                "analysis_key":"first", "next":None}
    auto = ctx | {"delivery":delivery,"analysis_request_key":"first",
                  "report_id":str(row.id),"report_request_key":"delivery-test","goal":row.request_goal}
    review["issues"].pop()
    report_review.queue_recalculation(None,workflow,row,auto|{"goal":"其他问题"},review)
    assert len(log)==3
    report_review.queue_recalculation(None,workflow,row,auto,review)
    repair=log[-1]
    assert repair["delivery"]["next"]=="report"
    assert repair["delivery"]["analysis_key"]==repair["analysis_request_key"]
    assert repair["analysis_goal"]==row.request_goal and repair["analysis_purpose"]=="report"
    report_review.queue_recalculation(None,workflow,row,auto|repair,review)
    assert len(log)==6


def test_auto_report_uses_only_active_receipts(monkeypatch):
    from app.api.routes import reports
    from app.services import delivery_flow as flow

    old, current = uuid4(), uuid4()
    vid=uuid4()
    job=Row(id=uuid4(),user_id=uuid4(),phase="analysis",remote_capacity_held=False)
    workflow=Row(id=uuid4(),context_revision=7)
    ctx={"delivery":{"analysis_key":"repair","next":"report","purpose":"report","template":str(uuid4())},
         "goal":"核对收入","analysis_request_key":"repair","last_committed_effect_id":str(job.id),
         "plan_review":{"decision":"pass"},"active_plan_version":str(vid),
         "source_data_version_id":str(uuid4()),"claim_refs":[str(old),str(current)],
         "analysis_coverage":{"basis":"plan_only","plan_id":str(vid),"complete":True,
                             "items":[{"evidence":[{"claim_id":str(current)}]}]}}
    monkeypatch.setattr(flow,"read_revision",lambda *args: Row(context_json=ctx))
    monkeypatch.setattr(flow.settings,"REPORT_WORKFLOWS_ENABLED",True)
    from contextlib import nullcontext
    session=Row(get=lambda *args:Row(is_active=True),begin_nested=nullcontext,
                exec=lambda *args:Row(all=lambda:[(Row(id=i,verification_status="passed"),Row(status="passed",result={})) for i in (old,current)]))
    requests=[]
    monkeypatch.setattr(reports,"queue_report",lambda r,*args,**kw:requests.append(r))
    flow.handoff(session,workflow,job)
    assert requests[0].claim_ids==[current] and requests[0].report_goal=="核对收入"
    ctx["analysis_request_key"]="superseded"
    flow.handoff(session,workflow,job)
    assert len(requests)==1


@pytest.mark.skipif(not os.getenv("TEST_MD_EVIDENCE"), reason="needs Markdown AIO receipt")
def test_markdown_compound_receipt(monkeypatch):
    import copy

    raw = json.loads(
        (Path(os.environ["TEST_MD_EVIDENCE"]) / "tables.json").read_text("utf-8")
    )
    packet, bundle = raw["packet"], raw["bundle"]
    job = Row(
        id=UUID(packet["job_id"]), generation=1, user_id=uuid4(),
        workflow_id=UUID(packet["workflow_id"]),
    )
    source = Row(id=UUID(packet["source_data_version_id"]), content_sha256=packet["input_sha256"])
    plan = Row(id=uuid4(), user_id=job.user_id, workflow_id=job.workflow_id,
               source_data_version_id=source.id)
    versions = runner.plan_rows(job, packet, source, bundle, plan)
    version = versions[-1]
    vid = version.id
    monkeypatch.setattr(runner, "artifact", lambda owner, key, *args: Row(id=key))
    allowed = {v.id: v.definition for v in versions}
    attempts, candidates = runner.attempt_rows(job,source,bundle,allowed,packet["budget"],[])
    claims = runner.claim_rows(job,source,packet,bundle,versions,attempts,candidates,[])
    assert runner.valid_complete(packet,versions,claims)
    assert len(claims) == 2 and all(runner.submitted(c) for _, c in claims)
    assert not runner.valid_complete(packet, versions, [claims[0]])
    objects = {vid: version}
    ids = []
    for row, check in claims[-2:]:
        row.verification_status = check.status
        row.latest_verification_id = check.id
        objects.update({row.id: row, check.id: check})
        ids.append(row.id)
    session = Row(get=lambda table, key, **kw: objects.get(key))
    with pytest.raises(ReportFailure):
        freeze_claims(session,plan,vid,ids[:1])
    evidence = freeze_claims(session,plan,vid,ids)
    facts = {f["claim_id"]:f for f in evidence}
    writing = writing_context("门店",{},facts,[{"id":"s","title":"门店","required":True,"claim_ids":list(facts)}])
    # Project the same two submitted columns into the historical whole-table layout.
    # The current model-cli.v1 projection is exercised separately below.
    tables = [{"id": "store", "columns": ["net", "share"], "by": ["shop"]}]
    legacy = {k:v for k,v in version.definition.items() if k != "verification_mode"}
    legacy["result_tables"] = tables
    handoff = analysis_handoff(legacy,facts,writing,{})
    assert handoff["intent"].startswith("# 门店分析")
    assert [(a["table"], a["column"],a["by"], a["unit"],len(a["points"])) for a in handoff["outputs"]] == [
        ("store","net",["shop"],"元",2),("store","share",["shop"],"%",2)]
    assert runner._table_batches(legacy,1) == [["store.net","store.share"]]
    for patch in ({"intent":"other"},{"markdown_revision":2},{"result_tables":[]},
                  {"result_tables":[{"id":"store","columns":["net","share"],"by":[]}]}):
        changed = copy.deepcopy(bundle)
        changed["plans"][-1]["definition"].update(patch)
        with pytest.raises(runner.AnalysisFailure):
            runner.plan_rows(job, packet,source,changed,plan)
    changed = copy.deepcopy(bundle)
    changed["plans"][-1]["review"]["draft_fingerprint"] = "0"*64
    with pytest.raises(runner.AnalysisFailure):
        runner.plan_rows(job, packet,source,changed,plan)
    changed = copy.deepcopy(bundle)
    attempt = changed["attempts"][-1]
    attempt["candidate"]["results"]["store.share"].reverse()
    attempt["candidate_sha256"] = runner.digest(attempt["candidate"])
    with pytest.raises(runner.AnalysisFailure):
        runner.attempt_rows(job,source,changed,{vid: legacy},packet["budget"],[])


@pytest.mark.skipif(not os.getenv("TEST_CLI_EVIDENCE"), reason="needs post-execution CLI receipt")
@pytest.mark.parametrize("fixture", ["tables", "derived"])
def test_model_cli_handoff_and_reject_tampering(monkeypatch, fixture):
    import copy

    folder = Path(os.environ["TEST_CLI_EVIDENCE"])
    raw = json.loads((folder / f"{fixture}.json").read_text("utf-8"))
    packet, bundle = raw["packet"], raw["bundle"]
    job = Row(id=UUID(packet["job_id"]), generation=1, user_id=uuid4(),
              workflow_id=UUID(packet["workflow_id"]))
    source = Row(id=UUID(packet["source_data_version_id"]), content_sha256=packet["input_sha256"])
    plan = Row(id=uuid4(), user_id=job.user_id, workflow_id=job.workflow_id, source_data_version_id=source.id)
    versions = runner.plan_rows(job, packet, source, bundle, plan)
    v = versions[-1]
    assert v.definition["verification_mode"] == "model-cli.v1" and "result_tables" not in v.definition
    monkeypatch.setattr(runner, "artifact", lambda owner, key, *args: Row(id=key))
    attempts, candidates = runner.attempt_rows(job, source, bundle, {v.id: v.definition}, packet["budget"], [])
    claims = runner.claim_rows(job, source, packet, bundle, versions, attempts, candidates, [])
    assert runner.valid_complete(packet, versions, claims)
    assert from_receipt(packet, versions, claims)["complete"]
    if fixture == "tables":
        assert len(claims) == 2 and all(runner.submitted(c) for _, c in claims)
        assert not runner.valid_complete(packet, versions, [claims[0]])
    objects = {v.id: v}
    ids = []
    for row, check in claims[-len(v.definition["metric_definitions"]):]:
        row.verification_status = check.status
        row.latest_verification_id = check.id
        objects.update({row.id: row, check.id: check})
        ids.append(row.id)
    session = Row(get=lambda table, key, **kw: objects.get(key))
    evidence = freeze_claims(session, plan, v.id, ids)
    facts = {f["claim_id"]: f for f in evidence}
    writing = writing_context("核查", {}, facts, [{"id":"s","title":"核查","required":True,"claim_ids":list(facts)}])
    handoff = analysis_handoff(v.definition, facts, writing, {})
    if fixture == "derived":
        assert handoff["outputs"][0]["by"] == ["check"]
        assert len(handoff["outputs"][0]["points"]) == 2
    else:
        assert [o["metric"] for o in handoff["outputs"]] == ["store.net", "store.share"]
        with pytest.raises(ReportFailure):
            freeze_claims(session, plan, v.id, ids[:1])
    for field in ("evidence_sha256", "status", "method"):
        bad = copy.deepcopy(bundle)
        bad["claims"][-1]["receipt"][field] = "changed"
        with pytest.raises(runner.AnalysisFailure):
            runner.claim_rows(job, source, packet, bad, versions, attempts, candidates, [])
    changed = copy.deepcopy(bundle)
    changed["plans"][-1]["definition"]["intent"] += "篡改"
    with pytest.raises(runner.AnalysisFailure):
        runner.plan_rows(job, packet, source, changed, plan)
    claims[-1][1].status = "failed"
    with pytest.raises(ReportFailure):
        freeze_claims(session, plan, v.id, ids)
