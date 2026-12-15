"""Delivery is independent of generation success and of user adoption."""

from copy import deepcopy

import pytest
from app.services import report_review as rr
from app.services.report_content import build_report

from tests_redis.test_report_fidelity import inputs

CHECKS = {
    "plan": True,
    "calculation": True,
    "evidence": True,
    "version": True,
    "artifact": True,
    "review": True,
}


def test_verifier_overrules_model():
    for key in ("evidence", "artifact", "version"):
        assert (
            rr.delivery_decision(["r0"], ["r0"], CHECKS | {key: False}, []) == "failed"
        )
    assert rr.delivery_decision(["r0"], [], CHECKS, []) == "needs_review"
    assert (
        rr.delivery_decision(["r0"], ["r0"], CHECKS | {"review": False}, [])
        == "needs_review"
    )
    assert rr.delivery_decision(["r0"], ["r0"], CHECKS, []) == "ready_for_review"


def test_empty_section():
    spec, facts, ctx, draft = inputs()
    doc = build_report(spec, facts, draft, writing=ctx)
    doc["sections"][0]["notes"] = []
    assert not rr.integrity(doc, facts)


def test_latest_failed_after_review():
    spec, facts, ctx, draft = inputs()
    doc = build_report(spec, facts, draft, writing=ctx)
    assert rr.integrity(doc, facts)
    latest = deepcopy(facts)
    next(iter(latest.values()))["verification_id"] = "superseded"
    assert not rr.integrity(doc, latest)


def test_repeat_same_issue():
    issue = {
        "requirement": "r0",
        "location": "s",
        "action": "rewrite",
        "reason": "漏写停业影响",
    }
    assert rr.repeated([issue], [issue | {"reason": "仍然未提及停业"}])
    assert not rr.repeated([issue], [issue | {"requirement": "r1"}])


@pytest.mark.parametrize(
    "field,value",
    [
        ("unit", "亿元"),
        ("factor", "0.01"),
        ("value", "135.70"),
        ("original_unit", "元"),
    ],
)
def test_tampering(field, value):
    spec, facts, ctx, draft = inputs()
    doc = build_report(spec, facts, draft, writing=ctx)
    doc["sections"][0]["rows"][0][field] = value
    assert not rr.integrity(doc, facts)


def test_historical_explanation_not_current_evidence():
    spec, facts, ctx, draft = inputs()
    old = "本月营业额受持续降雨影响"
    draft["passages"][0]["text"] += old + "。"
    doc = build_report(spec, facts, draft, writing=ctx)
    with pytest.raises(rr.ReportFailure, match="historical"):
        rr.check_historical_text([{"text": old}], doc)


def test_revoked_unit_evidence():
    src = {
        "id": "receipt",
        "document_id": "finance",
        "sha256": "sha",
        "eligible": True,
        "unit": "分",
    }
    facts = {"c": {"field": "price", "method": "sum", "unit": "分"}}
    quality = {
        "sources": {"finance": "sha"},
        "units": {"price": {"unit": "分", "decision": "receipt", "evidence": [src]}},
    }
    assert rr.unit_lineage(quality, facts)["price"][0]["id"] == "receipt"
    for change in [
        {"sha256": "changed"},
        {"eligible": False},
        {"unit": "元"},
        {"id": "other"},
    ]:
        quality["units"]["price"]["evidence"] = [src | change]
        with pytest.raises(rr.ReportFailure, match="unit_evidence"):
            rr.unit_lineage(quality, facts)


def test_cache_bound_to_input_and_model_without_prior_opinions():
    calls = []
    mode = "offline"

    def ask(stage, data, revision):
        assert "history" not in data and "plan" not in data
        if stage == "requirements":
            assert set(data) == {"goals", "template"}
            result = {"quotes": ["销售额"]}
        else:
            result = {
                "items": [
                    {
                        "requirement": "r0",
                        "points": ["p0"],
                        "location": "s",
                        "paragraph": 0,
                        "action": "pass",
                        "reason": "已逐项复算",
                        "advice": "",
                    }
                ]
            }
        calls.append(stage)
        return {
            "result": result,
            "fingerprint": rr.digest(
                {"stage": stage, "context": data, "revision": revision}
            ),
            "mode": mode,
        }

    original = {"goals": ["销售额"], "template": {"s": {"required": False}}}
    evidence = {"points": {"p0": {"sections": ["s"]}}}
    first = rr.Reviewer(ask, original, evidence, {"decision": "pass"})
    assert not first.calculate()
    prior = first.record("ready_for_review", current_mode="offline")
    assert not rr.Reviewer(ask, original, evidence, None, prior).calculate()
    assert calls == ["requirements", "calculation"]
    assert not rr.Reviewer(
        ask, original, evidence | {"scope_hash": "other"}, None, prior
    ).calculate()
    assert calls == ["requirements", "calculation", "calculation"]
    mode = "deepseek"
    assert not rr.Reviewer(
        ask, original, evidence, None, prior | {"current_mode": "deepseek"}
    ).calculate()
    with pytest.raises(ValueError, match="model profiles"):
        first.ask("report", {"goals": ["销售额"]})
    assert calls[3:] == ["requirements", "calculation", "report"]


def test_fake_requirement_or_unread_paragraph_cannot_pass():
    with pytest.raises(ValueError, match="unknown requirement"):
        rr.inventory({"goals": ["实收额"], "template": {}}, ["利润"])
    requirements = [{"id": "r", "text": "实收额", "section": "s"}]
    item = {
        "requirement": "r",
        "location": "s",
        "points": ["p0"],
        "paragraph": 1,
        "action": "pass",
        "reason": "核对",
    }
    receipt = {
        "pages": {"s": {"paragraphs": [{"kind": "statistic", "points": ["p1"]}]}},
        "items": [item],
        "template": {"s": {}},
    }
    for items in [
        [item],
        [],
        [item, item],
        [item | {"location": "unknown"}],
        [item | {"paragraph": 5}],
    ]:
        with pytest.raises(ValueError):
            rr.review(
                "report",
                requirements,
                {"points": {"p0": {"sections": ["s"]}}},
                receipt | {"items": items},
            )


def test_no_implicit_partial_or_gap_override():
    missing = [{"action": "supply", "requirement": "r1"}]

    def status(**options):
        return rr.delivery_decision(["r0", "r1"], ["r0"], CHECKS | options, missing)

    assert status() == "needs_review"
    assert status(allow_partial=True) == "needs_review"
    assert status(allow_partial=True, marked=True) == "partial"
    assert status(allow_partial=True, marked=True, artifact=False) == "failed"
    assert (
        rr.delivery_decision(["r"], ["r"], CHECKS, [{"action": "reject"}]) == "failed"
    )


def test_unavailable_review_and_corrupt_file_are_distinct():
    spec, facts, ctx, draft = inputs()

    def unavailable(*args):
        raise rr.GatewayFailure("no response")

    reviewer = rr.Reviewer(unavailable, {}, {}, None)

    def make(draft):
        return build_report(spec, facts, draft, writing=ctx)

    def send(doc):
        return b"file", {
            "passed": True,
            "layout": [
                {"columns": [], "charts": [], "paragraphs": doc["sections"][0]["notes"]}
            ],
        }

    result = rr.audit_delivery(reviewer, facts, {}, make, draft, send, False)[-1]
    assert result["state"] == "needs_review" and result["history"][0]["unavailable"]
    assert "no response" not in str(result)

    def corrupt(doc):
        return b"other", {"passed": True, "layout": [{"paragraphs": ["stale"]}]}

    assert (
        rr.audit_delivery(reviewer, facts, {}, make, draft, corrupt, False)[-1]["state"]
        == "failed"
    )


def test_no_follow_up_on_ambiguous_inputs():
    from types import SimpleNamespace

    row = SimpleNamespace(
        data_version_id="v", analysis_plan_version_id="p", evidence_sha256="hash"
    )
    ctx = {
        "analysis_purpose": "report",
        "analysis_scope": {"fact_refs": [], "metric_definitions": []},
        "source_data_version_id": "v",
        "active_plan_version": "p",
    }
    issue = {"original": "实收额", "requirement": "r0", "action": "recalculate"}
    for change in [
        {"review_recalculation": {"key": "prior"}},
        {"source_data_version_id": "wrong"},
        {"analysis_purpose": "task"},
        {"active_plan_version": "old"},
    ]:
        result = {"issues": [issue]}
        rr.queue_recalculation(None, None, row, ctx | change, result)
        assert "follow_up_job_id" not in result


def test_second_read_checks_only_summary_and_changed_section():
    ids = ["overview", "stock", "stores"]
    prior = [
        {
            "requirement": s,
            "location": s,
            "action": "rewrite" if s == "stock" else "pass",
        }
        for s in ids
    ]
    original = {"template": {s: {} for s in ids}}

    def call(stage, data, revision):
        assert revision == 1
        assert set(data["pages"]) == {"overview", "stock"}
        assert "issues" not in data and "history" not in data
        return {
            "fingerprint": rr.digest(
                {"stage": stage, "context": data, "revision": revision}
            ),
            "mode": "offline",
            "result": {
                "items": [
                    {
                        "requirement": r["id"],
                        "location": r["section"],
                        "paragraph": 1,
                        "points": ["p0"],
                        "action": "pass",
                        "reason": "已有依据",
                    }
                    for r in data["requirements"]
                ]
            },
        }

    reviewer = rr.Reviewer(call, original, {"points": {"p0": {"sections": ids}}}, None)
    reviewer.requirements = [{"text": s, "id": s, "section": s} for s in ids]
    doc = {
        "sections": [{"id": s, "title": s, "notes": [s], "rows": []} for s in ids],
        "delivery": {
            "questions": [],
            "passages": [
                {"section": s, "kind": "statistic", "text": s, "points": ["p0"]}
                for s in ids
            ],
        },
    }
    findings = reviewer.inspect(
        doc,
        {"layout": [{"paragraphs": [s], "columns": [], "charts": []} for s in ids]},
        {},
        prior,
    )
    assert len(findings) == 3 and prior[2] in findings and not reviewer.issues


def test_conflicting_legacy_patch_keeps_blocking_evidence():
    item = {
        "requirement": "r0",
        "location": "s",
        "action": "supply",
        "points": ["p0"],
        "paragraph": 0,
        "reason": "正文没有说明停业日期",
        "fix": {"text": "擅自补写"},
    }
    (issue,) = rr.review(
        "report",
        [{"id": "r0", "section": None, "text": "停业"}],
        {"points": {"p0": {"sections": ["s"]}}},
        {"items": [item], "template": {"s": {}}, "pages": {"s": {"paragraphs": []}}},
    )
    assert issue["action"] == "supply" and issue["severity"] == "blocking"
    assert "fix" not in issue and item["fix"] and rr.amend({}, [issue]) is None


def test_calculation_defers_writing_and_full_revision_rechecks_every_section():
    original = {
        "goals": ["营业额"],
        "template": {
            "s": {"objective": "概述", "required": True},
            "t": {"objective": "经营解释", "required": True},
        },
    }

    def call(stage, data, revision):
        reply = {"quotes": []}
        if stage != "requirements":
            if stage == "calculation":
                assert [r["text"] for r in data["requirements"]] == ["营业额"]
            else:
                assert len(data["requirements"]) == 3 and set(data["pages"]) == {
                    "s",
                    "t",
                }
            reply = {
                "items": [
                    {
                        "requirement": r["id"],
                        "location": r["section"] or "s",
                        "points": ["p0"],
                        "paragraph": int(stage == "report"),
                        "action": "pass",
                        "reason": "事实已引用",
                    }
                    for r in data["requirements"]
                ]
            }
        return {
            "result": reply,
            "mode": "offline",
            "fingerprint": rr.digest(
                {"stage": stage, "context": data, "revision": revision}
            ),
        }

    auditor = rr.Reviewer(
        call, original, {"points": {"p0": {"sections": ["s", "t"]}}}, None
    )
    assert not auditor.calculate()
    auditor.revision = [{"text": "full replacement"}]
    doc = {
        "sections": [
            {"id": s, "title": s, "notes": [s], "rows": []} for s in ("s", "t")
        ],
        "delivery": {
            "questions": [],
            "passages": [
                {"section": s, "text": s, "kind": "statistic", "points": ["p0"]}
                for s in ("s", "t")
            ],
        },
    }
    layout = [{"paragraphs": [s], "columns": [], "charts": []} for s in ("s", "t")]
    assert (
        len(
            auditor.inspect(
                doc, {"layout": layout}, {}, [{"action": "rewrite", "location": "s"}]
            )
        )
        == 3
    )
