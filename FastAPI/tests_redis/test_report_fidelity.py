"""Checks at the trusted report boundary. No external model or database."""

from copy import deepcopy
from decimal import Decimal
from uuid import uuid4

import pytest
from app.services import report_fidelity as f
from app.services.report_content import ReportFailure, build_report, sections_for_model


def inputs():
    cid = str(uuid4())
    facts = {
        cid: {
            "claim_id": cid,
            "verification_id": str(uuid4()),
            "metric": "实收额",
            "method": "sum",
            "unit": "分",
            "period": "本月",
            "dimensions": ["门店"],
            "filters": [],
            "sources": [],
            "value": [
                {"groups": {"门店": str(i + 1) + "店"}, "value": str(v)}
                for i, v in enumerate(
                    [
                        13570100,
                        8110200,
                        10900302,
                        9430400,
                        6610500,
                        7370600,
                        8830700,
                        12800800,
                    ]
                )
            ],
        }
    }
    spec = {
        "display_name": "经营报告",
        "writing_style": "简明",
        "unresolved_rules": [],
        "source_sections": [
            {"id": "s", "signals": [{"kind": "header", "unit": "万元", "precision": 2}]}
        ],
        "report_sections": [
            {
                "id": "s",
                "title": "经营概览",
                "required": True,
                "level": 1,
                "headers": [],
                "column_widths": [],
                "metric_ids": ["实收额"],
                "chart_required": False,
            }
        ],
    }
    sections = sections_for_model(spec, facts)
    ctx = f.writing_context("比较门店实收；说明缺货原因", spec, facts, sections)
    draft = {
        "sections": [
            {
                "section_id": "s",
                "claim_refs": [cid],
                "chart_refs": [],
                "content_blocks": [{"kind": "table", "refs": [cid]}],
            }
        ],
        "unresolved_items": [],
        "passages": [
            {
                "section_id": "s",
                "kind": "statistic",
                "text": "{{p0}}，对照{{p1}}。",
                "points": ["p0", "p1"],
                "questions": ["q0"],
            },
            {
                "section_id": "s",
                "kind": "gap",
                "text": "缺少库存资料，无法判断缺货原因。",
                "points": [],
                "questions": ["q1"],
            },
        ],
    }
    return spec, facts, ctx, draft


def test_six_to_eight_stores():
    spec, facts, ctx, draft = inputs()
    doc = build_report(spec, facts, draft, writing=ctx)
    s = doc["sections"][0]
    assert len(s["rows"]) == 8
    assert s["rows"][0]["value"] == "13.57" and "13.57万元" in s["notes"][0]
    assert "缺少库存" in s["notes"][1]
    assert doc["delivery"]["questions"][1]["status"] == "gap"
    assert doc["delivery"]["points"]["p0"]["raw"] == "13570100"
    assert f.display("13570100", "分", "元", 0)["value"] == "135701"
    assert f.display("0.153", "ratio", "%", 1)["value"] == "15.3"
    assert f.display("15.3", "%", "%", 1)["value"] == "15.3"
    assert f.display("0.005", "元", "元", 2)["value"] == "0.01"
    assert f.display("0.005", "元", "元", 2)["rounding"] == "ROUND_HALF_UP"
    assert Decimal(doc["delivery"]["points"]["p0"]["factor"]) == Decimal("0.000001")


@pytest.mark.parametrize("before,after", [("", "万元"), ("人", "万元"), ("元", "%")])
def test_no_implicit_unit(before, after):
    with pytest.raises(ReportFailure):
        f.display("150", before, after, 2)


@pytest.mark.parametrize(
    "change",
    [
        "raw_number",
        "forged_ref",
        "deleted_question",
        "source_swap",
        "causal",
        "empty",
        "pretend_grade",
        "override_unit",
    ],
)
def test_history_residue(change):
    spec, facts, ctx, draft = inputs()
    p = draft["passages"][0]
    if change == "raw_number":
        p["text"] += "上年收入999万。"
    if change == "forged_ref":
        p["points"] = ["p999"]
    if change == "deleted_question":
        draft["passages"].pop()
    if change == "source_swap":
        p["kind"] = "document"
    if change == "causal":
        p["text"] += "必然导致亏损。"
    if change == "empty":
        p["text"] = "请参见表格。"
    if change == "override_unit":
        p["text"] = "{{p0}}元，对照{{p1}}。"
    if change == "pretend_grade":
        p["text"] += "排名第一。"
    with pytest.raises(ReportFailure):
        build_report(spec, facts, draft, writing=ctx)


def test_name_with_digits_stays_bound_to_its_verified_value():
    spec, facts, ctx, draft = inputs()
    passage = draft["passages"][0]
    passage["text"] = "1店{{p0}}、2店{{p1}}，其中1店相对较高。"
    report = build_report(spec, facts, draft, writing=ctx)
    assert (
        report["sections"][0]["notes"][0]
        == "1店 13.57万元、2店 8.11万元，其中1店相对较高。"
    )
    for bad in (
        "1店{{p1}}、2店{{p0}}",
        "11店{{p0}}、2店{{p1}}",
        "1店{{p0}}、2店{{p1}}，另有3店。",
        "1店{{p0}}、2店{{p1}}，相差5元。",
    ):
        passage["text"] = bad
        with pytest.raises(ReportFailure):
            build_report(spec, facts, draft, writing=ctx)


def test_adjacent_known_name_must_match_reference_even_without_digits():
    spec, facts, _, draft = inputs()
    values = next(iter(facts.values()))["value"]
    values[0]["groups"]["门店"] = "北京"
    values[1]["groups"]["门店"] = "上海"
    ctx = f.writing_context(
        "比较门店实收；说明缺货原因", spec, facts, sections_for_model(spec, facts)
    )
    draft["passages"][0]["text"] = "上海{{p0}}，对照北京{{p1}}。"
    with pytest.raises(ReportFailure):
        build_report(spec, facts, draft, writing=ctx)


def test_document_passage_uses_only_verified_source_text():
    spec, facts, _, draft = inputs()
    entry = next(iter(facts.values()))
    entry.update(
        metric="经营记录",
        method="source",
        value="门店因检修暂停营业",
        unit="",
        dimensions=[],
    )
    spec["report_sections"][0]["metric_ids"] = ["经营记录"]
    spec["source_sections"][0]["signals"] = []
    ctx = f.writing_context(
        "核对经营记录", spec, facts, sections_for_model(spec, facts)
    )
    draft["passages"] = [
        {
            "section_id": "s",
            "kind": "document",
            "text": "据原始记录，{{p0}}。",
            "points": ["p0"],
            "questions": ["q0"],
        }
    ]
    result = build_report(spec, facts, draft, writing=ctx)
    assert "门店因检修暂停营业" in result["sections"][0]["notes"][0]
    assert result["delivery"]["points"]["p0"]["rounding"] == "verbatim"
    with pytest.raises(ReportFailure):
        f.display("未提供", "", None, None)


def test_one_conclusion_can_cite_a_verified_amount_and_source_without_swapping_types():
    from app.schemas.report_workflow import ReportPassage

    available = {
        "p0": {
            "kind": "statistic",
            "label": "本月",
            "value": "2624.50",
            "unit": "元",
            "group": False,
        },
        "p1": {
            "kind": "document",
            "label": "营业安排",
            "value": "检修后复业",
            "unit": "",
            "group": False,
        },
    }
    p = ReportPassage(
        section_id="s",
        kind="statistic",
        points=["p0", "p1"],
        questions=[],
        text="实收{{p0}}，同期{{p1}}。",
    )
    assert (
        f._passage(p, available, {}) == "实收本月 2624.50元，同期营业安排 检修后复业。"
    )
    for update in [
        {"points": ["p1"], "text": "{{p1}}。"},
        {"points": ["p0"], "text": "{{p0}}，同期{{p1}}。"},
        {"text": "{{p1}}导致{{p0}}。"},
        {"text": "{{p0}}，同期{{p1}}，增长50%。"},
    ]:
        with pytest.raises(ReportFailure):
            f._passage(p.model_copy(update=update), available, {})


def test_only_confirmed_scope_and_source_count_enter_writing_context():
    spec, facts, _, _ = inputs()
    spec["interpretation"] = {
        "sections": [
            {
                "id": "s",
                "denominator": "当期实收",
                "period": "本月",
                "comparison_methods": ["同比"],
            }
        ]
    }
    next(iter(facts.values()))["sources"] = [{"path": "private-origin"}]
    user = "解释实收差异；核查缺货情况"
    ctx = f.writing_context(
        "Organize the verified analysis.",
        spec,
        facts,
        sections_for_model(spec, facts),
        user,
    )
    assert [q["text"] for q in ctx["questions"]] == ["解释实收差异", "核查缺货情况"]
    assert all(user[slice(*q["span"])] == q["text"] for q in ctx["questions"])
    assert "分母为当期实收" in ctx["targets"][0]["objective"]
    assert "1 处" in ctx["points"]["p0"]["scope"] and "private-origin" not in str(ctx)


def test_rejected_template_never_falls_back_silently():
    from types import SimpleNamespace

    from app.services.report_gateway import GatewayFailure, ReportGateway

    def reject(*args, **kwargs):
        raise GatewayFailure("gateway_http_422")

    gateway = SimpleNamespace(private="/private", request=reject)
    with pytest.raises(ReportFailure, match="report_template_render_rejected"):
        ReportGateway.office(gateway, "render", "xlsx", template=b"bad")
    with pytest.raises(GatewayFailure):
        ReportGateway.office(gateway, "verify", "xlsx", template=b"bad")


def test_wrong_cell_same_total():
    spec, facts, ctx, draft = inputs()
    doc = build_report(spec, facts, draft, writing=ctx)
    changed = deepcopy(doc)
    a, b = changed["sections"][0]["rows"][:2]
    a["value"], b["value"] = b["value"], a["value"]
    with pytest.raises(ReportFailure):
        f.validate_rows(changed)
    doc["sections"][0]["rows"].pop()
    with pytest.raises(ReportFailure):
        f.validate_rows(doc)


def synthetic_probe():
    """Local agent integration adapter. No I/O other than the synthetic stdin/stdout fixture."""
    import json
    import sys
    from hashlib import sha256

    request = json.load(sys.stdin)
    spec, facts, _, _ = inputs()
    entry = next(iter(facts.values()))
    chart = request["chart"]
    entry.update(
        claim_id="10000000-0000-4000-8000-000000000001",
        verification_id="10000000-0000-4000-8000-000000000002",
        chart_ref="10000000-0000-4000-8000-000000000003",
        chart_sha256=sha256(bytes.fromhex(chart)).hexdigest(),
    )
    facts = {entry["claim_id"]: entry}
    spec["report_sections"][0]["chart_required"] = True
    sections = sections_for_model(spec, facts)
    goal = "向管理层概括各门店实收差异；解释缺货原因；提出核查建议"
    writing = f.writing_context(goal, spec, facts, sections)
    result = {
        "operation": "report",
        "payload": {
            "goal": goal,
            "writing": writing,
            "presentation": {
                "style": "简明客观，先给结果再提行动",
                "audience": "区域经理",
            },
            "sections": sections,
            "claims": [{k: entry[k] for k in ("claim_id", "metric", "method")}],
        },
    }
    if "draft" in request:
        result = build_report(spec, facts, request["draft"], writing=writing)
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    synthetic_probe()
