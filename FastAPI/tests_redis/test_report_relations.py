from types import SimpleNamespace
from uuid import UUID

import pytest
from app.schemas.workflow_requests import NewWorkflow
from app.services.document_evidence import EvidenceError
from app.services.source_bindings import _relations, reviewed

from tests_redis.test_report_sources import schema, uid


def relation(
    detail,
    related,
    keys,
    reducers,
    *,
    orphan="reject",
    period="2026-04",
    ids=None,
    include=None,
    required=(),
):
    def rows(values):
        return [
            {"id": uid(i + 1), "values": row, "records": []}
            for i, row in enumerate(values)
        ]

    tables = {}
    roles = []
    primary = ids or ["contract"]
    for i, data, kind, key, on in [
        (1, detail, "detail", primary, []),
        (2, related, "related", keys, ["contract"]),
    ]:
        cols = set(data[0])
        tables[(uid(i), kind)] = (cols, rows(data))
        roles.append(
            {
                "document_id": uid(i),
                "table_id": kind,
                "role": kind,
                "keys": key,
                "on": on,
            }
        )
    roles[1].update(reducers=reducers, unmatched=orphan)
    if include is not None:
        roles[1]["include_fields"] = include
    fields = {
        k: SimpleNamespace(
            required=k in primary,
            data_type=(
                "date"
                if k == "day"
                else "text"
                if k in {"contract", "id"}
                else "decimal"
            ),
        )
        for cols, _ in tables.values()
        for k in cols
    }
    errors = set()
    _, _, reports, views = _relations(
        tables,
        roles,
        {
            "identity_fields": primary,
            "period": period,
            "additive_fields": [],
            "metric_fields": required,
        },
        fields,
        errors,
    )
    return errors, reports, views


def test_loan_repayments_and_balance():
    data = [
        {
            "contract": "A",
            "id": "x",
            "day": "2026-04-18",
            "paid": "20",
            "balance": "70",
        },
        {
            "contract": "A",
            "id": "y",
            "day": "2026-04-01",
            "paid": "10",
            "balance": "90",
        },
    ]
    rules = {
        "balance": {"method": "latest", "order_by": "day"},
        "paid": {"method": "sum"},
    }
    run = lambda: relation([{"contract": "A"}], data, ["id"], rules)
    errors, review, views = run()
    assert not errors and review[0]["requires_confirmation"]
    row = views["grain_1"]["rows"][0]["values"]
    assert row["balance"] == "70" and row["paid"] == "30"
    data[0]["day"] = "2026-04-01"
    assert "ambiguous_latest:balance" in run()[0]
    data[0]["day"] = "2026-05-01"
    assert "outside_period:balance" in run()[0]


def test_inspections_are_not_counted_as_products():
    checks = [
        {"contract": "A", "id": "1", "day": "2026-04-01", "qualified": "0"},
        {"contract": "A", "id": "2", "day": "2026-04-02", "qualified": "1"},
        {"contract": "B", "id": "3", "day": "2026-04-01", "qualified": "0"},
    ]
    errors, review, views = relation(
        [{"contract": "A"}, {"contract": "B"}],
        checks,
        ["id"],
        {"qualified": {"method": "latest", "order_by": "day"}},
    )
    assert not errors and review[0]["fanout"] == 1
    vals = [int(r["values"]["qualified"]) for r in views["grain_1"]["rows"]]
    assert len(vals) == 2 and sum(vals) / len(vals) == 0.5


def test_left_match_rate_needs_confirmation():
    sales = [{"contract": k} for k in "ABCD"]
    right = [
        {"contract": "A", "id": "1", "amt": "2"},
        {"contract": "A", "id": "2", "amt": "3"},
        {"contract": "B", "id": "3", "amt": "1"},
    ]
    rules = {"amt": {"method": "sum"}}
    assert "incomplete_join" in relation(sales, right, ["id"], rules)[0]
    errors, reports, views = relation(sales, right, ["id"], rules, orphan="retain_left")
    assert not errors and reports[0]["coverage"] == 0.5
    assert reports[0]["orphan_left"] == 2 and reports[0]["requires_confirmation"]
    vals = [r["values"] for r in views["grain_1"]["rows"]]
    assert [v["grain_1_matched"] for v in vals] == ["1", "1", "0", "0"]
    assert vals[-1]["amt"] is None
    draft = {
        "review": {"relations": reports, "blockers": [], "units": {}},
        "sha256": "x",
    }
    with pytest.raises(EvidenceError):
        reviewed(draft, {"review_sha256": "x"})
    assert reviewed(draft, {"review_sha256": "x", "confirm_relations": True})[
        "relations_confirmed"
    ]
    right[0]["contract"] = "Z"
    assert (
        "incomplete_join"
        in relation(sales, right, ["id"], rules, orphan="retain_left")[0]
    )


def test_bad_reducer_and_key():
    right = [{"contract": "A", "id": str(i), "amt": "2"} for i in range(2)]
    for rule in [
        {"amt": {"method": "python"}},
        {"amt": {"method": "latest", "order_by": "id"}},
    ]:
        assert relation([{"contract": "A"}], right, ["id"], rule)[0]
    assert (
        "duplicate_related_key"
        in relation(
            [{"contract": "A"}], right, ["contract"], {"amt": {"method": "sum"}}
        )[0]
    )


def test_identity_can_be_proposed():
    request = NewWorkflow(
        goal="对比",
        document_ids=[UUID(int=1)],
        target_schema=schema(),
        source_scope={"subject": "全部门店", "period": "2026-04"},
    )
    assert not request.identity_fields


def test_explicit_membership_counts_each_left_key_once():
    sales = [{"contract": k} for k in "ABCD"]
    events = [
        {"contract": k, "id": str(i), "amount": "10"} for i, k in enumerate("AAB")
    ]
    args = (sales, events, ["id"], {})
    errors, reports, views = relation(*args, orphan="retain_left", include=[])
    assert not errors and reports[0]["requires_confirmation"]
    assert reports[0]["include_fields"] == [] and reports[0]["fanout"] == 1
    view = views["grain_1"]
    assert view["measures"] == ["grain_1_matched"]
    assert [r["values"]["grain_1_matched"] for r in view["rows"]] == [
        "1",
        "1",
        "0",
        "0",
    ]
    assert len(view["rows"][0]["contributors"]) == 3
    assert "aggregation_unconfirmed:amount" in relation(*args, orphan="retain_left")[0]
    assert "invalid_projection" in relation(*args, include=[])[0]
    assert "invalid_projection" in relation(*args, include=["absent"])[0]
    assert (
        "invalid_projection"
        in relation(*args, orphan="retain_left", include=[], required=["amount"])[0]
    )
    events[1]["id"] = events[0]["id"]
    assert (
        "duplicate_related_key" in relation(*args, orphan="retain_left", include=[])[0]
    )


def test_reviewer_can_distinguish_raw_rows_and_consumed_ordering_field():
    from app.services.report_coverage import review_contract
    entries = [
        {"contract": "A", "id": "x", "day": "2026-04-26", "balance": "70"},
        {"contract": "A", "id": "y", "day": "2026-04-01", "balance": "90"},
        {"contract": "B", "id": "z", "day": "2026-04-05", "balance": "45"},
    ]
    errors, descriptions, views = relation([{"contract":"A"},{"contract":"B"}], entries, ["id"],
            {"balance":{"method":"latest","order_by":"day"}})
    assert not errors
    assert "day" not in views["grain_1"]["rows"][0]["values"]
    descriptions[0]["ordering"]["day"]["private"]="do not project"
    check=review_contract({},{"relations":descriptions},{"fields":[]})["relations"][0]
    assert (check["left_rows"],check["right_rows"],check["joined_rows"])==(2,3,2)
    assert check["view"]=="grain_1"
    assert check["ordering"]=={"day":{"first":"2026-04-01","last":"2026-04-26","observations":3}}
