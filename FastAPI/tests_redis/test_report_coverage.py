from app.services.report_coverage import coverage, review_contract

REQ = {
    "id": "Q",
    "required": True,
    "metrics": ["gross"],
    "dimensions": ["shop"],
    "period": "month",
}
RULE = {
    "gross": {"method": "sum", "field": "amount", "unit": "元", "time_grain": "month"}
}


def fact(**changes):
    return {
        "metric": "gross",
        "id": "c1",
        "verification_id": "v1",
        "version": "v",
        "verification_status": "passed",
        "latest_verification_id": "v1",
        "method": "sum",
        "field": "amount",
        "unit": "元",
        "time_grain": "month",
        "dimensions": ["shop"],
        "filters": [],
        "other_field": None,
        "parameters": {},
        "time_range": {
            "grain": "month",
            "field": "day",
            "start": "2026-01",
            "end": "2026-06",
        },
    } | changes


def check(*items, req=REQ, rules=RULE):
    return coverage([req], list(items), {"version": "v", "definitions": rules})[
        "items"
    ][0]


def test_month_marginals_not_joint():
    assert (
        check(fact(dimensions=[]), fact(time_grain=None, time_range=None))["status"]
        != "satisfied"
    )
    row = check(fact())
    assert row["status"] == "satisfied" and row["evidence"] == [
        {"claim_id": "c1", "verification_id": "v1"}
    ]


def test_same_metric_twice():
    assert check(fact(), fact(id="c2"))["status"] == "conflict"


def test_unsupported_method():
    assert check(fact(verification_status="unverifiable"))["status"] == "unverifiable"
    assert (
        check(fact(method="forecast"), rules={"gross": {"method": "forecast"}})[
            "status"
        ]
        == "unverifiable"
    )


def test_changed_scope_or_unbound_claim_cannot_count():
    for key, bad in [
        ("unit", "万元"),
        ("version", "other"),
        ("field", "cost"),
        ("latest_verification_id", "new"),
        ("verification_id", None),
        ("verification_status", "failed"),
        ("method", "avg"),
    ]:
        assert check(fact(**{key: bad}))["status"] != "satisfied"
    assert check(fact(), req=REQ | {"metrics": []})["status"] == "unverifiable"
    assert (
        check(
            fact(),
            req=REQ
            | {
                "time_range": {
                    "grain": "month",
                    "field": "day",
                    "start": "2026-02",
                    "end": "2026-06",
                }
            },
        )["status"]
        == "conflict"
    )


def test_ratio_and_samples():
    rule = {
        "gross": {
            "method": "ratio",
            "field": "used",
            "other_field": "orders",
            "parameters": {"multiplier": "100"},
        }
    }
    v = fact(
        method="ratio",
        field="used",
        other_field="orders",
        parameters={"multiplier": "100"},
    )
    assert check(v, rules=rule)["status"] == "satisfied"
    assert check(v | {"other_field": "used"}, rules=rule)["status"] == "conflict"
    assert (
        check(
            fact(),
            req=REQ | {"comparison_groups": ["closed", "open"], "minimum_sample": 3},
        )["status"]
        != "satisfied"
    )


def test_review_scope_has_only_authorized_evidence():
    root = {
        "profile": "report-v1",
        "relations": [
            {"on": ["order"], "coverage": 0.5, "orphan_left": 2, "private": "no"}
        ],
        "units": {
            "amount": {
                "unit": "元",
                "decision": "e1",
                "evidence": [
                    {
                        "id": "e1",
                        "location": {"page": 1},
                        "eligible": True,
                        "quote": "本期全部门店的销量按件统计",
                        "private": "secret",
                    }
                ],
            }
        },
    }
    out = review_contract({"goal": "原始问题"}, root, {})
    assert out["original_goal"] == "原始问题" and out["sources"][0]["location"] == {
        "page": 1
    }
    assert "private" not in str(out) and out["relations"][0]["orphan_left"] == 2


def test_only_full_report_requires_all_template_metrics():
    binding = {"goal": "销售总览", "requirements": [REQ], "metric_definitions": RULE}
    ctx = {"analysis_goal": "只看渠道核销", "report_binding": binding}
    data = {"fields": [{"field_id": "shop"}]}
    task = review_contract(ctx, {}, data)
    assert task["original_goal"] == "销售总览" and task["targets"] == []
    whole = review_contract(ctx | {"analysis_purpose": "report"}, {}, data)
    assert whole["targets"][0]["metrics"] == ["gross"] and whole["definitions"] == RULE


def test_planning_context_keeps_authorized_table_provenance():
    from app.services.report_coverage import review_contract

    ref = {"document_id": "a", "table_id": "tab-a"}
    quality = {
        "scope": {"period": "2026-04", "subject": "有效订单"},
        "tables": [ref | {"keys": ["order"], "on": [], "role": "detail"}],
        "mapping": [
            ref
            | {"field_id": k, "location": {"sheet": "四月有效订单"}, "path": "private"}
            for k in ("order", "hidden")
        ],
    }
    schema = {"fields": [{"field_id": "order"}]}
    data = review_contract({"analysis_goal": "核销率"}, quality, schema)
    assert data["tables"] == [
        ref
        | {
            "sheet": "四月有效订单",
            "role": "detail",
            "keys": ["order"],
            "on": [],
            "fields": ["order"],
        }
    ]
    assert data["decisions"] == quality["scope"]
    del quality["tables"]
    historical = review_contract({}, quality, schema)
    assert historical["tables"][0]["sheet"] == "四月有效订单"
    assert "role" not in historical["tables"][0]


def test_new_formula_requires_explicit_inputs_and_exact_submitted_definition():
    from uuid import uuid4
    from app.schemas.analysis_workflow import AnalysisRequest, assert_scope
    from app.schemas.workflow_documents import ExtractionSchema
    import pytest
    m = {
        "id": "gross",
        "method": "spread",
        "field": "amount",
        "unit": "元",
        "parameters": {"definition": "极差"},
    }
    req = {
        "source_data_version_id": uuid4(),
        "kind": "analysis",
        "analysis_goal": "比较极差",
    }
    schema = ExtractionSchema.model_validate(
        {
            "fields": [
                {
                    "field_id": "amount",
                    "display_name": "金额",
                    "description": "金额",
                    "semantic_definition": "金额",
                    "data_type": "decimal",
                    "unit": "元",
                    "required": False,
                }
            ]
        }
    )
    assert_scope(AnalysisRequest(**req, metric_definitions=[m]), schema)
    for change in (
        {"parameters": {"definition": "极差", "inputs": ["hidden"]}},
        {"unit": "千元"},
        {"parameters": {"definition": " "}},
    ):
        with pytest.raises(ValueError):
            assert_scope(
                AnalysisRequest(**req, metric_definitions=[m | change]), schema
            )
    rule = {"gross": m}
    row = fact(method=m["method"], parameters=m["parameters"])
    assert check(row, rules=rule)["status"] == "satisfied"
    assert check(row | {"parameters": {"definition": "方差"}}, rules=rule)["status"] == "unverifiable"
