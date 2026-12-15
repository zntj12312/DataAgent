"""Check two independent paths across whole files vs parsed monthly shards."""
import json
from hashlib import sha256
from math import isclose
from pathlib import Path
import sys


def compare(case):
    review = case / "review"
    expected = json.loads((review / "expected.json").read_text(encoding="utf-8"))
    evidence = json.loads((review / "aio.json").read_text(encoding="utf-8"))
    for line in (case / "sources.sha256").read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ")
        path = case / name
        assert sha256(path.read_bytes()).hexdigest() == digest
        if path.name in evidence["parses"]:
            assert evidence["parses"][path.name]["sha256"] == digest
    sql = evidence["independent_sql"]
    assert sql["accepted"] == expected["quality"]["accepted"]
    assert len(sql["by_store_month"]) == len(expected["store_month"]) == 36
    annual = sum(item[2] for item in sql["by_store_month"])
    assert annual == expected["net"]
    targets = evidence["parses"]["store_operations.docx"]["target_cells"]
    revised = "".join(evidence["parses"]["management_revision.pdf"]["sections"][0]["text"].split())
    assert "2,250元" in revised and "2,100元" in revised and "被驳回" in revised
    def close(ratio, reference):
        return isclose(float(ratio), reference, rel_tol=0, abs_tol=5.01e-9)

    prior_by_store = {}
    for (store, month, net, _, _), row in zip(sql["by_store_month"], expected["store_month"], strict=True):
        assert (store, month, net) == (row["store"], row["month"], row["net"])
        original = next(r for r in targets[1:] if r["cells"][0]["value"] == store)
        plan = 225000 if (store, month) == ("S04", 4) else int(original["cells"][month]["value"]) * 100
        assert row["target"] == plan and close(row["attainment"], net / plan)
        if month == 1:
            assert row["mom"] is None
        else:
            assert close(row["mom"], net / prior_by_store[store] - 1)
        prior_by_store[store] = net
    for key, row in expected["groups"]["store"].items():
        totals = [sum(item[i] for item in sql["by_store_month"] if item[0] == key) for i in (2, 3, 4)]
        assert totals == [row["net"], row["units"], row["gross_profit"]]
        assert close(row["share"], totals[0] / annual)
        assert close(row["gross_margin"], totals[2] / totals[0])
    assert len(sql["campaigns"]) == len(expected["rules"]) == 2
    for code, n, redeemed, sales in sql["campaigns"]:
        assert expected["campaign_attribution"][code] == {"count": n, "redeemed": redeemed, "net": sales}
    assert len(sql["stock_by_flag"]) == 2
    for flag, days, net in sql["stock_by_flag"]:
        item = expected["stock_days"]["all/" + ("是" if flag else "否")]
        assert [days, net] == [item["days"], item["net"]]
    assert abs(float(sql["stock_correlation"]["statistic"]) - expected["pearson"]) < 1e-9
    assert int(sql["stock_correlation"]["n"]) == expected["stock_active_n"]
    assert sql["quality"]["passed"]
    assert all(evidence["parses"][f.name]["status"] == "ok" for f in (case / "p1-parts").iterdir())
    cells = evidence["parses"]["store_operations.docx"]["target_cells"]
    assert cells[4]["cells"][4]["value"] == "3750"
    assert cells[4]["cells"][0]["value"] == "S04"
    anchors = {
        "store_operations.docx": {"paragraph-3": ["OP-01", "达成率"], "paragraph-5": ["榕城店", "日内缺货"]},
        "finance_policy.docx": {"paragraph-3": ["F-26", "按原交易日", "折让已含活动抵扣"], "paragraph-5": ["不得倒填", "毛利率"]},
        "management_revision.pdf": {"page-1": ["MC-04B", "MC-04C", "2,250", "驳回", "2,100"]},
        "marketing_review.pdf": {"page-1": ["M01", "M02", "联调日", "归因"]},
    }
    for key, expected_sections in anchors.items():
        content = {p["section_id"]: p["text"] for p in evidence["parses"][key]["sections"]}
        for section, terms in expected_sections.items():
            assert all(term in "".join(content[section].split()) for term in terms)
    print("PASS source hashes, 12 shards, rule locations, 36 store-month totals, 6 store margins/units,"
          " 2 campaign totals, stock samples and correlation, 3 verifier cases")
    if (review / "http-intake.json").is_file():
        http = json.loads((review / "http-intake.json").read_text(encoding="utf-8"))
        assert http["profile"] == "offline"
        assert {k: v["sha256"] for k, v in http["files"].items()} == expected["originals_sha256"]
        assert http["template_job"]["status"] == "succeeded"
        assert http["template"]["source_digest"] == sha256((case / "template/management_template.docx").read_bytes()).hexdigest()
        titles = [item["title"] for item in http["template"]["spec"]["report_sections"]]
        assert titles == [item["title"] for item in evidence["template"]["sections"]]
        for group in ("narrative", "structured"):
            outcome = http[group]
            assert outcome["job"]["status"] == "succeeded"
            assert outcome["workflow"]["status"] == "needs_review"
            assert outcome["workflow"]["data_version_id"] is None
            for source in outcome["first_page"]["sources"]:
                assert source["status"] == evidence["parses"][source["file_name"]]["status"]
        grid_rows = http["narrative"]["first_page"]["records"]
        target_table = http["files"]["store_operations.docx"]["id"]
        extracted = [(f["source_location"], f["extracted_value"]) for row in grid_rows for f in row["field_values"]
                   if f["document_id"] == target_table and f["source_location"]["table"] == 1]
        assert len({(loc["row"], loc["column"]) for loc, _ in extracted}) == 42
        for location, value in extracted:
            assert cells[location["row"] - 1]["cells"][location["column"] - 1]["value"] == value
        print("PASS offline HTTP upload receipts, template structure and 42 original cells. Review only.")


if __name__ == "__main__":
    compare(Path(sys.argv[1]))
