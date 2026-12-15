"""Template-led scope, independent of generated numbers and of the report renderer."""

from copy import deepcopy
from uuid import uuid4

import pytest
from app.services.report_requirements import (
    analysis_key,
    derive_requirements,
    for_model,
    validate_binding,
)


def spec():
    return {
        "report_sections": [
            {
                "id": "s1",
                "title": "门店经营",
                "required": True,
                "metric_ids": ["收入"],
                "chart_required": False,
            },
            {
                "id": "s2",
                "title": "同比",
                "required": True,
                "metric_ids": ["销量"],
                "chart_required": False,
            },
        ],
        "source_sections": [
            {
                "id": "s1",
                "signals": [
                    {
                        "kind": "header",
                        "text": "收入（万元）",
                        "location": {"sheet": 1, "row": 1, "column": 2},
                        "unit": "万元",
                        "precision": 2,
                    }
                ],
            },
            {"id": "s2", "signals": []},
        ],
        "historical_facts": [{"text": "上期收入 991234.25 万元"}],
        "interpretation": {
            "sections": [
                {
                    "id": "s1",
                    "dimensions": ["门店", "月份"],
                    "required": False,
                    "metric_ids": ["目标"],
                    "objective": "核对门店完成率",
                },
                {"id": "s2", "comparison_methods": ["同比"]},
            ]
        },
        "writing_style": "管理摘要",
        "metric_definitions": {},
    }


def test_history_is_not_current_evidence():
    req = derive_requirements("核对经营", spec(), {})
    assert "991234" not in str(req)
    assert req[0]["required"] is True
    assert req[0]["display"][0]["unit"] == "万元"
    assert req[0]["display"][0]["location"]["column"] == 2
    assert req[0]["dimensions"] == ["门店", "月份"]
    assert "万元" not in str(for_model(req))
    assert "source_layout" not in str(for_model(req))


def test_extra_user_requirement():
    req = derive_requirements("核对经营。另加渠道销售对比", spec(), {})
    extra = [r for r in req if "渠道" in r["text"]]
    assert len(extra) == 1 and extra[0]["required"] and extra[0]["origin"] == "user"
    assert extra[0]["section_id"] == "supplement"
    assert len({r["id"] for r in req}) == len(req)
    assert req == derive_requirements("核对经营。另加渠道销售对比", spec(), {})


def test_missing_prior_period():
    req = derive_requirements("分析", spec(), {})
    assert req[1]["blockers"] == ["missing_prior_period"]
    assert not derive_requirements("分析", spec(), {"prior_period_confirmed": True})[1][
        "blockers"
    ]


def test_explicit_subset_and_style_only_reuse():
    a = spec()
    req = derive_requirements("只做门店经营", a, {})
    assert [r["section_id"] for r in req if r["origin"] == "template"] == ["s1"]
    b = deepcopy(a)
    b["writing_style"] = "供管理层阅读"
    b["source_sections"][0]["signals"][0]["precision"] = 1
    assert analysis_key(req, a) == analysis_key(
        derive_requirements("只做门店经营", b, {}), b
    )
    b["metric_definitions"] = {"收入": {"method": "avg"}}
    assert analysis_key(req, a) != analysis_key(req, b)
    with pytest.raises(ValueError):
        derive_requirements("只做未知章节", a, {})


def test_manual_edit_supersedes_model_hint():
    from app.services.report_requirements import retain_reviewed_interpretation

    previous = spec() | {"comparison_methods": ["同比"], "dimensions": ["门店"]}
    edited = deepcopy(previous)
    edited.update(comparison_methods=["环比"], dimensions=["地区"])
    edited["report_sections"][1]["title"] = "按月比较"
    retain_reviewed_interpretation(previous, edited)
    req = derive_requirements("核对经营", edited, {})
    assert req[1]["comparisons"] == ["环比"]
    assert req[0]["dimensions"] == ["地区"]
    assert all(not r["blockers"] for r in req)
    assert previous["interpretation"]["sections"][1]["comparison_methods"] == ["同比"]


def test_restyled_template_cannot_reuse_analysis_source(monkeypatch):
    from types import SimpleNamespace

    from app.services import workflow_records
    from app.services.report_content import ReportFailure
    from app.services.report_requirements import check_sources
    from app.workflow_models import DataVersion

    owner = uuid4()
    origin = SimpleNamespace(
        id=uuid4(), user_id=owner, extraction_version_id=uuid4(), parent_version_id=None
    )
    data = SimpleNamespace(
        id=uuid4(),
        user_id=owner,
        parent_version_id=origin.id,
        schema_definition={"fields": [{"field_id": "store", "display_name": "门店"}]},
    )
    db = SimpleNamespace(
        get=lambda table, key: (
            data if table is DataVersion and key == data.id else origin
        )
    )
    monkeypatch.setattr(
        workflow_records,
        "version_sources",
        lambda *_: [
            (SimpleNamespace(input_sha256="same"), SimpleNamespace(sha256="same"))
        ],
    )
    with pytest.raises(ReportFailure):
        check_sources(db, owner, data.id, SimpleNamespace(source_sha256="same"))
    assert check_sources(
        db, owner, data.id, SimpleNamespace(source_sha256="other")
    ) == {"store": "门店"}


def test_bound_version_and_owner():
    owner = uuid4()
    binding = {
        "owner_id": str(owner),
        "version_id": str(uuid4()),
        "spec_sha256": "x",
        "requirements": [],
    }
    with pytest.raises(ValueError):
        validate_binding(binding, uuid4())
    with pytest.raises(ValueError):
        validate_binding(binding, owner)


def test_scope_uses_confirmed_version_and_reports_both_unit_locations():
    from types import SimpleNamespace

    from app.services.report_content import ReportFailure
    from app.services.report_requirements import make_binding, projection, scope_report

    owner = uuid4()
    version = SimpleNamespace(id=uuid4(), spec=spec(), spec_sha256="a" * 64)
    binding = make_binding(owner, version, "核实收入", ["s1"])
    assert [
        s["id"] for s in scope_report(version, binding, owner)["report_sections"]
    ] == ["s1"]
    styled = deepcopy(version)
    styled.id = uuid4()
    styled.spec["writing_style"] = "简要"
    assert scope_report(styled, binding, owner)["writing_style"] == "简要"
    styled.spec["report_sections"][0]["metric_ids"] = ["利润"]
    with pytest.raises(ReportFailure):
        scope_report(styled, binding, owner)
    assert "万元" not in str(projection({"report_binding": binding}, owner))
    binding["requirements"][0]["required"] = False
    with pytest.raises(ValueError):
        projection({"report_binding": binding}, owner)
    version.spec["source_sections"][0]["signals"].append(
        {"kind": "body", "location": {"paragraph": 2}, "unit": "元"}
    )
    binding = make_binding(owner, version, "核实收入", ["s1"])
    requirement = binding["requirements"][0]
    assert requirement["blockers"] == ["display_unit_conflict"]
    assert len(requirement["display"]) == 2
    with pytest.raises(ReportFailure):
        scope_report(version, binding, owner)


def test_selected_sections_and_verified_supplement():
    from types import SimpleNamespace

    from app.services.report_content import ReportFailure
    from app.services.report_requirements import make_binding, scope_report

    owner = uuid4()
    template = spec()
    template["comparison_methods"] = ["同比"]
    template["interpretation"]["sections"][0]["comparison_methods"] = []
    version = SimpleNamespace(id=uuid4(), spec=template, spec_sha256="b" * 64)
    binding = make_binding(owner, version, "核实收入，另加渠道销售对比", ["s1"])
    assert not binding["requirements"][0]["blockers"]
    with pytest.raises(ReportFailure):
        scope_report(
            version, binding, owner, [{"metric": "收入", "dimensions": ["门店"]}]
        )
    scoped = scope_report(
        version, binding, owner, [{"metric": "收入", "dimensions": ["channel"]}]
    )
    assert [s["id"] for s in scoped["report_sections"]] == ["s1", "supplement"]
    assert scoped["comparison_methods"] == []


def test_yoy_requires_matched_verified_periods():
    from types import SimpleNamespace

    from app.services.report_content import ReportFailure
    from app.services.report_requirements import make_binding, scope_report

    owner = uuid4()
    version = SimpleNamespace(id=uuid4(), spec=spec(), spec_sha256="c" * 64)
    binding = make_binding(owner, version, "分析", ["s2"])
    points = [{"period": "2026-01", "groups": {"store": "北"}, "value": "200"}]
    facts = [
        {"metric": "销量", "method": "sum", "value": points, "time_grain": "month"}
    ]
    with pytest.raises(ReportFailure):
        scope_report(version, binding, owner, facts)
    points.append({"period": "2025-01", "groups": {"store": "南"}, "value": "100"})
    with pytest.raises(ReportFailure):
        scope_report(version, binding, owner, facts)
    points[-1]["groups"] = {"store": "北"}
    assert (
        scope_report(version, binding, owner, facts)["report_sections"][0]["id"] == "s2"
    )


def test_template_section_count_matches_office_limit():
    from app.services.report_runner import ReportFailure, template_candidate

    parts = [{"id":f"s{i}", "title":f"第{i}节"} for i in range(37)]
    packet = {"sections":parts[:36]}
    assert len(template_candidate(packet, packet).report_sections) == 36
    with pytest.raises(ReportFailure):
        template_candidate({"sections":parts}, {"sections":parts})


def test_large_binding_and_task_note_preserve_business_context(monkeypatch):
    from types import SimpleNamespace

    from app.services import report_requirements as requirements
    from app.services.workflow_context import role_step

    note = "应当保留已确认的分母与生效期间。" * 500
    rows = [{"id": "a", "goal": note, "blockers": []}]
    monkeypatch.setattr(requirements, "derive_requirements", lambda *_: rows)
    version = SimpleNamespace(id=uuid4(), spec={}, spec_sha256="a" * 64)
    owner = uuid4()
    binding = requirements.make_binding(owner, version, "按模板交付")
    assert len(for_model(binding["requirements"])[0].encode()) > 16000
    validate_binding(binding, owner)
    assert role_step("AUDIT", 1, "修订", note)["summary"] == note


def test_gateway_accepts_large_token_receipt_and_checks_window():
    from unittest.mock import Mock

    from app.services.report_content import REPORT_MODEL_WINDOW, ReportFailure
    from app.services.report_gateway import ReportGateway

    gateway = Mock(private="/p4")
    gateway.get_status.return_value = "success"
    receipt = {"model_calls": 1, "wall_ms": 10, "tokens": 64000, "result": {}}
    gateway.request.return_value = receipt

    def read():
        return ReportGateway.recognize(
            gateway, "report", {}, uuid4(), True, Mock(), Mock()
        )

    assert read()[1]["tokens"] == 64000
    for invalid in (-1, True, REPORT_MODEL_WINDOW + 1):
        receipt["tokens"] = invalid
        with pytest.raises(ReportFailure, match="report_model_budget"):
            read()
