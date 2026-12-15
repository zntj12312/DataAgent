"""External-only scoring, run AFTER the Gateway has stopped. No Agent imports or transport."""

import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile


def assess(folder, state, *, snapshot_only=False):
    expected = json.loads((folder.parent / "expected.json").read_text(encoding="utf-8"))

    def read(name):
        return json.loads((folder / (name + ".json")).read_text(encoding="utf-8"))

    receipt = read("analysis-receipt")
    if read("inputs")["mode"] == "replay":
        previous = json.loads(
            (folder.parent / "live-9ff89d7e3b" / "journal.json").read_text(
                encoding="utf-8"
            )
        )
        current = read("journal")
        (original_code,) = previous["codes"].values()
        (replayed_code,) = current["codes"].values()
        assert original_code["source"] == replayed_code["source"]
        (original,) = previous["attempts"].values()
        (replayed,) = current["attempts"].values()
        assert original["candidate"] == replayed["candidate"]
    (path,) = state.glob(
        "data/users/*/threads/" + receipt["job_id"] + "/p3-analysis.sqlite3"
    )
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        snap = json.loads(db.execute("SELECT snapshot FROM analysis").fetchone()[0])
    version = read("version")
    assert snap["source_data_version_id"] == version["data_version_id"]
    assert snap["input_sha256"] == version["sha256"]
    assert read("inputs")["files"] == expected["originals_sha256"]
    report = read("review")
    checks = {}

    def checked(key, actual, reference):
        if actual != reference:
            raise AssertionError((key, actual, reference))
        checks[key] = actual

    checked(
        "stock_n", len(snap["views"]["inventory"]["rows"]), expected["stock_active_n"]
    )
    panel = {
        (r["values"]["store"], int(r["values"]["month"][-2:])): r["values"]
        for r in snap["views"]["monthly"]["rows"]
    }
    checked("monthly_n", len(panel), len(expected["store_month"]))
    for point in expected["store_month"]:
        r = panel[point["store"], point["month"]]
        assert (int(r["month_net"]), int(r["target"])) == (
            point["net"],
            point["target"],
        )
    checked(
        "effective_target",
        100 * report["decisions"][0]["effective_amount"],
        expected["revision"]["approved_MC-04B"],
    )
    by_stock = defaultdict(Counter)
    for row in snap["views"]["inventory"]["rows"]:
        v = row["values"]
        by_stock[v["stockout"]].update(
            days=1, hours=int(v["hours"]), net=int(v["day_net"])
        )
    for flag, values in by_stock.items():
        for k, v in values.items():
            checked(flag + "_" + k, v, expected["stock_days"]["all/" + flag][k])
    campaigns = defaultdict(Counter)
    for row in snap["views"]["attributed"]["rows"]:
        v = row["values"]
        campaigns[v["campaign"]].update(
            count=1, redeemed=int(v["campaign_coupon"]), net=int(v["campaign_net"])
        )
    assert campaigns.keys() == expected["rules"].keys()
    for key, values in campaigns.items():
        checked(key, dict(values), expected["campaign_attribution"][key])
    if "calendar" in snap["views"]:
        windows = defaultdict(Counter)
        for row in snap["views"]["calendar"]["rows"]:
            v = row["values"]
            key = v["campaign"]
            rule = expected["rules"][key]
            assert v["day"] not in rule["exclude"]
            during = rule["start"] <= v["day"] <= rule["end"]
            assert v["window_label"] == ("活动期" if during else "对照期")
            field = "during" if during else "outside"
            windows[key][field] += int(v["eligible_net"])
            windows[key][field + "_days"] += 1
        assert windows.keys() == expected["campaign_windows"].keys()
        for campaign, totals in windows.items():
            for key, number in totals.items():
                checked(
                    campaign + "_" + key,
                    number,
                    expected["campaign_windows"][campaign][key],
                )
    for field in ("store", "category", "channel", "month"):
        groups = defaultdict(Counter)
        for row in snap["rows"]:
            v = row["values"]
            groups[v[field]].update(
                lines=1,
                net=int(v["net"]),
                gross_profit=int(v["profit"]),
                units=int(v["qty"]),
            )
        assert groups.keys() == expected["groups"][field].keys()
        for key, values in groups.items():
            for k, v in values.items():
                assert expected["groups"][field][key][k] == v
        checks[field + "_groups"] = len(groups)
    checked("net", sum(int(r["values"]["net"]) for r in snap["rows"]), expected["net"])
    if snapshot_only:
        # A valid input snapshot does not attest to the answer or to an Office file.
        result = {
            "scope": "verified_input_only",
            "rows": len(snap["rows"]),
            "checks": checks,
        }
        (folder / "snapshot-check.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(result, ensure_ascii=False))
        return
    claims = read("claims")
    proof = read("manifest")["manifest"]
    verified = {
        c["claim_id"]: c["latest_verification_id"]
        for c in claims
        if c["available"]
    }
    assert (
        verified
        and {i["claim_id"]: i["verification_id"] for i in proof["claims"]} == verified
    )
    evidence = {}
    for c in claims:
        if c["claim_id"] not in verified:
            continue
        assert c["latest_verification"]["code"] == "submission_recorded"
        assert c["source_dataset_version"] == version["data_version_id"]
        formula = c["formula"]
        op = formula["method"]
        field = formula["field"]
        rows = next(
            (v["rows"] for v in snap["views"].values() if field in v["measures"]),
            snap["rows"],
        )
        window = c["time_period"]
        groups = defaultdict(list)
        for row in rows:
            r = row["values"]
            if c["filters"]:
                raise ValueError("Filter requires separate review")
            period = None
            if window:
                period = r[window["field"]][: 7 if window["grain"] == "month" else 10]
                if not window["start"] <= period < window["end"]:
                    continue
            key = tuple((k, r[k]) for k in sorted(c["group_by"])), period
            groups[key].append(r)
        outputs = (
            c["value"]
            if isinstance(c["value"], list)
            else [{"groups": {}, "period": None, "value": c["value"]}]
        )
        if op not in {"sum", "avg", "count", "compare", "ratio", "share", "min", "max"}:
            raise ValueError("Unsupported external check method")
        remaining = set(groups)
        for q in outputs:
            key = tuple(sorted(q["groups"].items())), q["period"]
            remaining.remove(key)
            subset = groups[key]
            values = [
                Decimal(r[field])
                for r in subset
                if op != "count" and field and r[field] is not None
            ]
            total = sum(values, Decimal(0))
            if op == "sum":
                value = total
            if op == "count":
                value = Decimal(
                    len(subset)
                    if not field
                    else sum(r[field] is not None for r in subset)
                )
            if op == "avg":
                value = total / len(values)
            if op == "min":
                value = min(values)
            if op == "max":
                value = max(values)
            if op in ("compare", "ratio", "share"):
                other = (
                    sum(Decimal(r[field]) for g in groups.values() for r in g)
                    if op == "share"
                    else sum(Decimal(r[formula["other_field"]]) for r in subset)
                )
                value = (
                    total - other
                    if op == "compare"
                    else total
                    / other
                    * Decimal(str(formula["parameters"].get("multiplier", 1)))
                )
            assert abs(Decimal(q["value"]) - value) <= Decimal("0.000001"), c[
                "metric_id"
            ]
        assert not remaining
        evidence[c["metric_id"]] = len(outputs)
    doc = folder / "management.docx"
    assert (
        proof["verification"]["passed"]
        and sha256(doc.read_bytes()).hexdigest() == proof["verification"]["sha256"]
    )
    with ZipFile(doc) as package:
        # OOXML reuses a single media part for byte-identical drawings.
        rels = {
            n.get("Id"): n.get("Target")
            for n in ElementTree.fromstring(
                package.read("word/_rels/document.xml.rels")
            )
        }
        chart_hashes = {i["chart_sha256"] for i in proof["claims"] if i["chart_ref"]}
        embedded = (
            "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
        )
        charts = [
            rels[b.get(embedded)]
            for b in ElementTree.fromstring(package.read("word/document.xml")).iter(
                "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
            )
        ]
        assert all(
            sha256(package.read("word/" + ref)).hexdigest() in chart_hashes
            for ref in charts
        )
        assert len(charts) == proof["verification"]["checked_charts"]
    result = {
        "profile": read("inputs")["mode"],
        "checks": checks,
        "claims": evidence,
        "charts": len(charts),
        "rows": proof["verification"]["checked_rows"],
    }
    (folder / "external-check.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    if sys.argv[3:] not in ([], ["--snapshot-only"]):
        raise SystemExit("check_delivery RUN GATEWAY_STATE [--snapshot-only]")
    assess(Path(sys.argv[1]), Path(sys.argv[2]), snapshot_only=bool(sys.argv[3:]))
