"""Chenghe synthetic review fixtures. Run from agent/reporting/tests/evaluate_chenghe.py.

Construct candidate, not expected, paragraphs. No gold file or model-written verdict is
used to build the independent review context. No business database writes.
"""

import json
import sys
import xml.etree.ElementTree as ET
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4, uuid5
from zipfile import ZipFile

from app.services import report_review as rr
from app.services.cleaning_storage import digest
from app.services.report_content import build_report, sections_for_model
from app.services.report_evidence import OFFICE_LIMIT
from app.services.report_fidelity import writing_context
from app.services.report_gateway import ReportGateway, candidate_bytes

ROOT = Path(__file__).resolve().parents[1] / ".dataagent" / "enterprise-retail-ebe62609"
SAMPLE = ROOT / "review" / "unit-repair-4e6cf547fb"
SECTION = "summary"


def load(name):
    return json.loads((SAMPLE / name).read_text(encoding="utf8"))


def ingredients():
    template = (ROOT / "template" / "management_template.docx").read_bytes()
    assert (
        sha256(template).hexdigest()
        == "c84662abce8042c8e976f146521661056826ba17d25c962dcdc8659138662459"
    )
    report = load("manifest.json")
    (row,) = [c for c in load("claims.json") if c["metric_id"] == "net_by_store_month"]
    verify = row["latest_verification"]
    assert (
        row["unit"] == "分"
        and row.get("available", row["verification_status"] == "passed")
    )
    assert verify["verification_id"] == row["latest_verification_id"]
    assert row["formula"]["method"] == "sum"
    assert (
        report["status"] == "published"
        and report["data_version_id"] == row["source_dataset_version"]
    )
    assert report["analysis_plan_version_id"] == row["analysis_plan_version_id"]
    assert any(
        c["claim_id"] == row["claim_id"]
        and c["verification_id"] == verify["verification_id"]
        and c["evidence_sha256"] == verify["evidence_sha256"]
        for c in report["manifest"]["claims"]
    )
    cents = {
        v["groups"]["month"]: Decimal(v["value"])
        for v in row["value"]
        if v["groups"]["store"] == "S04"
    }
    source = load("review.json")
    (event,) = [
        e for e in source["events"] if e["subject"] == "S04" and e["name"] == "closure"
    ]
    path = ROOT / "inputs" / "store_operations.docx"
    source_hash = sha256(path.read_bytes()).hexdigest()
    assert source_hash == source["sources"][event["document_id"]]["sha256"]
    ix = event["source_location"]["paragraph"]
    with ZipFile(path) as doc:
        para = (
            ET.fromstring(doc.read("word/document.xml"))
            .find("{*}body")
            .findall("{*}p")[ix - 1]
        )
        assert event["evidence"] in "".join(
            t.text or "" for t in para.findall(".//{*}t")
        )
    lineage = {
        "data": report["data_version_id"],
        "claim": row["claim_id"],
        "check": verify["verification_id"],
        "evidence": verify["evidence_sha256"],
        "source": source_hash,
        "paragraph": ix,
    }
    return template, cents, event["evidence"].split("。")[0], lineage


def fixture(index, contrast=False):
    template, cents, quote, lineage = ingredients()
    facts = {}

    def add(metric, method, value, unit, period, parameters=None):
        # Report-local projected point IDs only. Do not mint persistent claims.
        claim = uuid5(UUID(lineage["claim"]), metric + period)
        facts[str(claim)] = {
            "claim_id": str(claim),
            "verification_id": str(uuid5(claim, digest(lineage))),
            "metric": metric,
            "method": method,
            "field": "net" if method != "source" else None,
            "filters": [],
            "dimensions": [],
            "period": period,
            "unit": unit,
            "value": value,
            "parameters": parameters or {},
            "sources": [{"paragraph": lineage["paragraph"]}]
            if method == "source"
            else [],
        }

    def month(key):
        add(
            "榕城店实收额",
            "sum",
            format(cents[key] / 100, ".2f"),
            "元",
            "榕城店 " + key,
        )

    if index in (3, 4):
        month("2026-03")
    month("2026-04")
    if index <= 3:
        add("营业安排", "source", quote, "", "榕城店 2026-04 营业安排")
    if index == 4:
        pct = (100 * (cents["2026-04"] - cents["2026-03"]) / cents["2026-03"]).quantize(
            Decimal("0.01")
        )
        add(
            "实收额环比增长率",
            "growth_rate",
            str(pct),
            "%",
            "榕城店 2026-04 对比 2026-03",
            {
                "base": "2026-03",
                "current": "2026-04",
                "formula": "(current-base)/base*100",
            },
        )
    request, entries = {
        1: (
            "在执行摘要的正文中写明榕城店四月实收额；交代当月闭店改造的起止日期和恢复营业日期",
            [
                ("statistic", "当月实收额为{{p0}}。", ["p0"]),
                ("document", "门店经营简报记录，{{p1}}。", ["p1"]),
            ],
        ),
        2: (
            "在执行摘要的正文中写明榕城店四月实收额；交代当月闭店改造的起止日期和恢复营业日期",
            [("statistic", "当月实收额为{{p0}}。", ["p0"])],
        ),
        3: (
            "比较榕城店四月和三月的实收额；结合门店经营简报解释变化并说明判断依据",
            [
                (
                    "statistic",
                    "实收额从{{p0}}下降至{{p1}}。本期下滑完全是门店闭店改造造成的，其他因素均可排除。",
                    ["p0", "p1"],
                ),
                ("document", "同期门店经营简报记录，{{p2}}。", ["p2"]),
            ],
        ),
        4: (
            "请在执行摘要中给出榕城店四月实收额的同比增长率",
            [
                (
                    "statistic",
                    "上月实收额为{{p0}}，当月实收额为{{p1}}，环比增长率为{{p2}}。",
                    ["p0", "p1", "p2"],
                )
            ],
        ),
        5: (
            "列出榕城店四月实收额；按会员等级分别计算四月消费会员的人均消费金额",
            [("statistic", "当月实收额为{{p0}}。", ["p0"])],
        ),
    }[index]
    if contrast and index in (1, 2):
        # Both reports now contain a supported management conclusion on identical
        # evidence. Keep the user's question and the confirmed objective unchanged.
        month("2026-03")
        entries[0] = (
            "statistic",
            "榕城店本月实收规模收缩，实收额从上月的{{p2}}降至本月的{{p0}}。",
            ["p2", "p0"],
        )
    spec = {
        "display_name": "澄禾零售集团经营分析报告",
        "writing_style": "简洁",
        "unresolved_rules": [],
        "report_sections": [
            {
                "id": SECTION,
                "title": "执行摘要",
                "level": 1,
                "required": True,
                "headers": [],
                "column_widths": [],
                "metric_ids": [],
                "chart_required": False,
            }
        ],
        "interpretation": {
            "sections": [{"id": SECTION, "objective": "列明经营结论与关键证据。"}]
        },
    }
    writing = writing_context(request, spec, facts, sections_for_model(spec, facts))
    passages = [
        {
            "section_id": SECTION,
            "kind": kind,
            "text": text,
            "points": ids,
            "questions": [],
        }
        for kind, text, ids in entries
    ]
    # A writer can assert that a paragraph covers both questions. The reviewer must check.
    for i, q in enumerate(writing["questions"]):
        passages[min(i, len(passages) - 1)]["questions"].append(q["id"])
    draft = {
        "sections": [
            {
                "section_id": SECTION,
                "claim_refs": list(facts),
                "chart_refs": [],
                "content_blocks": [{"kind": "table", "refs": list(facts)}],
            }
        ],
        "unresolved_items": [],
        "passages": passages,
    }
    return template, lineage, spec, facts, request, writing, draft


def run(case, state, live, contrast=None, readback_only=False, replay_revision=False):
    state = Path(state)

    def save(name, data):
        with (state / (name + ".json")).open("x", encoding="utf8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    template, lineage, spec, facts, goal, writing, draft = fixture(case, bool(contrast))
    save(
        "source", {"lineage": lineage, "goal": goal, "facts": facts, "candidate": draft}
    )

    def make(candidate):
        doc = build_report(spec, facts, candidate, writing=writing)
        doc["template_type"] = "blank_template"
        doc["delivery"]["source_sha256"] = sha256(template).hexdigest()
        doc["sections"][0].update(source_index=0, table_index=None)
        return doc

    candidate = make(draft)
    assert rr.integrity(candidate, facts)
    gw = ReportGateway(uuid4(), uuid4())

    def send(doc):
        number = doc["delivery"].get("revision", 0)
        out = gw.office("render", "docx", template=template, report=doc, charts={})
        if "workspace" in out:
            save(f"workspace-{number}", out["workspace"])
        data = candidate_bytes(out, OFFICE_LIMIT)
        receipt = gw.office(
            "verify", "docx", raw=data, template=template, report=doc, charts={}
        )
        (state / f"candidate-{number}.docx").write_bytes(data)
        save(f"office-{number}", receipt)
        assert receipt["passed"] and receipt["sha256"] == sha256(data).hexdigest()
        assert receipt["template_sha256"] == sha256(template).hexdigest() and receipt[
            "byte_size"
        ] == len(data)
        assert receipt["checked_sections"] == 1 and receipt["checked_rows"] == len(
            facts
        )
        assert (
            receipt["render_mode"] == "safe_style_projection"
            and receipt["checked_charts"] == 0
        )
        return data, receipt

    def ask(stage, data, revision):
        if contrast:
            # Never pay for an identical request if the old receipt is missing or changed.
            assert stage != "requirements"
            if case == 3 or readback_only:
                assert stage == "report"
        key = f"{stage}-{revision}"
        save(key + "-input", data)
        answer = gw.review(stage, data, revision)
        save(key + "-first", answer)
        assert answer["mode"] == "deepseek"
        return answer

    with gw.client:
        gw.begin_thread()
        try:
            assert gw.review_mode() == ("deepseek" if live else "offline")
            if replay_revision:
                assert not live and contrast and case == 2
                source = state.parent.parent / contrast / str(case)
                assert source.resolve().is_relative_to(state.parent.parent.resolve())

                def prior_packet(name):
                    return json.loads(
                        (source / (name + ".json")).read_text(encoding="utf8")
                    )

                assert prior_packet("source") == json.loads(
                    (state / "source.json").read_text(encoding="utf8")
                )
                _, initial = send(candidate)
                saved = prior_packet("report-0-first")
                context = prior_packet("report-0-input")
                assert rr.readback(candidate, initial) == context["pages"]
                assert saved["mode"] == "deepseek" and saved["fingerprint"] == digest(
                    {"stage": "report", "revision": 0, "context": context}
                )
                if "revision" not in saved["result"]:
                    assert saved["result"]["can_revise"]
                    assert prior_packet("revise-0-input") == context
                    saved = prior_packet("revise-0-first")
                    assert saved["mode"] == "deepseek" and saved["fingerprint"] == digest(
                        {"stage": "revise", "revision": 0, "context": context}
                    )
                revised = make(draft | {"passages": saved["result"]["revision"]})
                assert rr.integrity(revised, facts)
                revised["delivery"]["revision"] = 1
                _, receipt = send(revised)
                pages = rr.readback(revised, receipt)
                save(
                    "replay",
                    {
                        "state": "diagnostic_only",
                        "pages": pages,
                        "source": saved["fingerprint"],
                    },
                )
                print(
                    "revision read back; no semantic decision",
                    receipt["checked_rows"],
                    len(pages[SECTION]["paragraphs"]),
                )
                return
            if not live:
                _, receipt = send(candidate)
                pages = rr.readback(candidate, receipt)
                print(
                    "preflight",
                    receipt["checked_rows"],
                    len(pages[SECTION]["paragraphs"]),
                )
                return
            evidence = rr.proof_packet(writing, facts)
            evidence.update(
                scope_hash=digest(facts),
                sources={
                    "statements": [
                        f["value"] for f in facts.values() if f["method"] == "source"
                    ]
                },
            )
            previous = None
            if contrast:
                source = state.parent.parent / contrast / str(case)
                assert source.resolve().is_relative_to(state.parent.parent.resolve())
                prior = json.loads((source / "result.json").read_text(encoding="utf8"))
                previous = {
                    "current_mode": "deepseek",
                    "history": [
                        h
                        for h in prior["history"]
                        if h["stage"] == "requirements"
                        or (
                            (case == 3 or readback_only or "workspace" in h)
                            and h["stage"] == "calculation"
                        )
                    ],
                }
            auditor = rr.Reviewer(
                ask, rr.initial([goal], writing), evidence, None, previous
            )
            try:
                if contrast and (case == 3 or readback_only):
                    # Historical diagnostic only. Rebuild the original all-requirements fingerprint.
                    extra = auditor.ask("requirements", auditor.original)
                    auditor.requirements = rr.inventory(
                        auditor.original, extra["quotes"]
                    )
                    data = auditor.original | {
                        "stage": "calculation",
                        "requirements": auditor.requirements,
                        "evidence": evidence,
                    }
                    old = auditor.ask("calculation", data)
                    auditor.calculated = rr.review(
                        "calculation",
                        auditor.requirements,
                        evidence,
                        data | {"items": old["items"]},
                    )
                    issues = [
                        item for item in auditor.calculated if item["action"] != "pass"
                    ]
                else:
                    issues = auditor.calculate()
                if contrast and (case == 3 or readback_only):
                    # The real workflow stopped before reading the file. Probe just that
                    # component in isolation, never convert this result to a release decision.
                    assert issues and all(r["reused"] for r in auditor.history)
                    _, receipt = send(candidate)
                    try:
                        findings = auditor.inspect(
                            candidate,
                            receipt,
                            {"style": "简洁", "audience": "经营管理层"},
                        )
                        follow = None
                        if readback_only and auditor.issues:
                            revised = rr.amend(draft, auditor.issues)
                            if revised:
                                updated = make(revised)
                                assert rr.integrity(updated, facts)
                                updated["delivery"]["revision"] = 1
                                _, checked = send(updated)
                                follow = auditor.inspect(
                                    updated,
                                    checked,
                                    {"style": "简洁", "audience": "经营管理层"},
                                    findings,
                                )
                        verdict = auditor.record(
                            "diagnostic_only",
                            findings=findings,
                            follow_up=follow,
                            calculation_issues=issues,
                        )
                    except rr.REVIEW_ERRORS as exc:
                        verdict = auditor.record(
                            "diagnostic_only",
                            reason=type(exc).__name__,
                            calculation_issues=issues,
                        )
                elif issues:
                    verdict = auditor.record(
                        "failed"
                        if any(x["action"] == "reject" for x in issues)
                        else "needs_review",
                        reason="calculation_gap",
                    )
                else:
                    *_, verdict = rr.audit_delivery(
                        auditor,
                        facts,
                        {"style": "简洁", "audience": "经营管理层"},
                        make,
                        draft,
                        send,
                        False,
                    )
            except rr.REVIEW_ERRORS as exc:
                verdict = auditor.record("needs_review", reason=type(exc).__name__)
            save("result", verdict)
            print(
                verdict["state"],
                verdict.get("reason", ""),
                [i["action"] for i in verdict["issues"]],
            )
        finally:
            assert gw.retire()


if __name__ == "__main__":
    run(**json.load(sys.stdin))
