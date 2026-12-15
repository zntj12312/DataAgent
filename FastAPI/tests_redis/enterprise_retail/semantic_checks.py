"""Read the pre-existing independent baseline ONLY after shutting the Agent down."""

import json


def verify(case, result):
    reference = json.loads((case / "review" / "expected.json").read_bytes())
    report = result["review"]
    assert {k: v["sha256"] for k, v in result["files"].items()} == reference[
        "originals_sha256"
    ]
    assert len(report["sources"]) == 8
    assert (
        report["inventory_scope"]["trading_days_by_sku"] == reference["stock_active_n"]
    )
    assert report["date_normalized"] == reference["quality"]["date_reformatted"]
    assert all(r["status"] == "ok" for r in report["sources"].values())
    assert all(
        r["document_id"] in report["sources"] and r["evidence"] and r["source_location"]
        for r in report["business"] + report["targets"]
    )
    assert report["mapping"]["sales"]["rows"] == reference["inputs"]["raw_rows"]
    assert report["mapping"]["inventory"]["rows"] == reference["inputs"]["inventory"]
    assert report["keys"]["sales"]["unique"] == reference["inputs"]["unique_lines"]
    assert report["keys"]["coupons"]["unique"] == reference["inputs"]["redemptions"]
    assert all(
        r["coverage"] == 1 and not r["duplicates"] for r in report["joins"].values()
    )
    for k, vals in report["exclusions"].items():
        assert (
            len(vals)
            == reference["exclusion_counts"][
                "exact_duplicate" if k == "identical_duplicate" else k
            ]
        )
    assert result["stored"]["totals"]["net"] == reference["net"]
    assert (
        result["stored"]["distinct"]
        == result["confirmed"]["row_count"]
        == reference["quality"]["accepted"]
    )
    targets = {
        (v["subject"], int(v["month"][-2:])): v["effective_amount"] * 100
        for v in report["targets"]
    }
    assert len(targets) == 36 and targets == {
        (v["store"], v["month"]): v["target"] for v in reference["store_month"]
    }
    assert len(report["decisions"]) == 1
    original = next(x for x in report["targets"] if x["conflict_id"])
    assert original["amount"] * 100 == reference["revision"]["original"]
    amend = {x["approval"]: x for x in report["business"] if x["name"] == "amendment"}
    assert amend["rejected"]["amount"] * 100 == reference["revision"]["rejected_MC-04C"]
    assert amend["approved"]["amount"] * 100 == reference["revision"]["approved_MC-04B"]
    assert original["selected_id"] == amend["approved"]["rule_id"]
    assert len(report["campaigns"]) == len(reference["rules"])
    for c in report["campaigns"]:
        k = c["subject"]
        rule = reference["rules"][k]
        attrs = c["attributes"]
        assert [result["stored"]["stores"][v] for v in attrs["stores"]] == rule[
            "stores"
        ]
        assert (
            attrs["channels"] == rule["channels"]
            and attrs["categories"] == rule["categories"]
        )
        assert c["effective_from"] == rule["start"] and c["effective_to"] == rule["end"]
        assert attrs["excluded_dates"] == rule["exclude"]
        assert result["stored"]["campaigns"][k] == reference["campaign_attribution"][k]
    assert {
        (e["subject"], e["name"], e["effective_from"], e["effective_to"])
        for e in report["events"]
    } == {
        ("S04", "closure", "2026-04-06", "2026-04-17"),
        ("S03", "stockout", "2026-05-08", "2026-05-19"),
    }
    assert next(e for e in report["events"] if e["name"] == "stockout")["attributes"][
        "sku"
    ] == ["K02"]
    assert {"scope", "net", "refund", "coupon", "quality_cost"} == {
        x["name"] for x in report["business"] if x["domain"] == "finance"
    }
    assert (
        result["lost"]["failure_code"] == "gateway_deadline"
        and result["lost_audit"]["holds"] == 0
    )
    assert (
        result["workflow_audit"]["holds"] == 0
        and result["workflow_audit"]["jobs"][0]["run"]
    )
    assert (
        result["missing"]["rejection"] == "needs_review"
        and result["wrong_digest"] == "review_confirmation_required"
    )
    return {
        "targets": len(targets),
        "campaigns": len(report["campaigns"]),
        "events": len(report["events"]),
        "accepted": result["stored"]["distinct"],
        "net": result["stored"]["totals"]["net"],
    }
