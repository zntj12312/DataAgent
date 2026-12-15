"""Real P1 parse objects and adversarial proposal mutations. No provider access."""

from decimal import Decimal
from hashlib import sha256
from uuid import UUID

import pytest
from app.schemas.workflow_documents import DocumentParseResult, ExtractionSchema
from app.services.document_evidence import EvidenceError
from app.services.source_bindings import bind_sources, catalog_for, reviewed


def uid(n):
    return str(UUID(int=n))


def sheet(data, name="销售"):
    def loc(i, j):
        return {"kind": "xlsx", "sheet": name, "row": i, "column": j}

    return {
        "table_id": name,
        "location": {"kind": "xlsx", "sheet": name},
        "rows": [
            {
                "row": i,
                "cells": [
                    {"location": loc(i, j), "value": v, "data_type": "text"}
                    for j, v in enumerate(row, 1)
                ],
            }
            for i, row in enumerate(data, 1)
        ],
    }


def doc(n, *tables, text=None):
    return DocumentParseResult.model_validate(
        {
            "document_id": uid(n),
            "document_type": "pdf" if text else "xlsx",
            "parser_version": "test",
            "parse_status": "ok",
            "tables": list(tables),
            "sections": [
                {
                    "section_id": "p1",
                    "text": text,
                    "location": {"kind": "pdf", "page": 1, "paragraph": 1},
                }
            ]
            if text
            else [],
        }
    )


def schema():
    return ExtractionSchema.model_validate(
        {
            "fields": [
                {
                    "field_id": key,
                    "display_name": label,
                    "data_type": kind,
                    "description": label,
                    "semantic_definition": label,
                    "aliases": aliases,
                    "required": required,
                }
                for key, label, kind, aliases, required in [
                    ("order", "订单", "text", ["单号"], True),
                    ("qty", "销量", "integer", ["销售量"], True),
                    ("refund_id", "核销号", "text", [], False),
                    ("credit", "核销金额", "decimal", [], False),
                ]
            ]
        }
    )


GOOD = "本期全部门店的销量按件统计"
SCOPE = {
    "period": "2026-04",
    "subject": "全部门店",
    "required_units": ["qty"],
    "additive_fields": ["qty", "credit"],
    "identity_fields": ["order"],
}


def base(header="销量"):
    return doc(1, sheet([["订单", header], ["A", "3"], ["B", "5"]]))


def run(docs, *, scope=None, change=None):
    digests = {
        str(d.document_id): sha256(d.model_dump_json().encode()).hexdigest()
        for d in docs
    }
    cat, packet = catalog_for(docs, schema(), scope or SCOPE, digests, "复核销量", [])
    proposals = {
        "table_mappings": [],
        "binding": {
            "tables": [],
            "units": [],
            "read_indices": list(range(len(packet["fragments"]))),
        },
    }
    for t in packet["tables"]:
        fields = {
            "订单": "order",
            "单号": "order",
            "销量": "qty",
            "销售量": "qty",
            "核销号": "refund_id",
            "核销金额": "credit",
        }
        cols = {
            str(h["column"]): fields[h["text"].split("（")[0]] for h in t["headers"]
        }
        ref = {k: t[k] for k in ("document_id", "table_id")}
        proposals["table_mappings"].append(ref | {"columns": cols})
        aux = "credit" in cols.values()
        proposals["binding"]["tables"].append(
            ref
            | {
                "role": "related" if aux else "detail",
                "keys": ["refund_id"] if aux else ["order"],
                "on": ["order"] if aux else [],
            }
        )
    for i, f in enumerate(packet["fragments"]):
        for text in f["text"].strip("。").split("。"):
            for u in ["件", "箱"]:
                if "按" + u + "统计" in text:
                    proposals["binding"]["units"].append(
                        {"fragment": i, "field_id": "qty", "unit": u, "quote": text}
                    )
    if change:
        change(proposals)
    return bind_sources([], cat, proposals)


def test_omitted_known_column_and_unseen_header_require_review():
    more = doc(
        3, sheet([["订单", "核销号", "核销金额"], ["A", "a", "2"], ["B", "b", "3"]])
    )

    def omit(p):
        del p["table_mappings"][1]["columns"]["3"]

    draft = run([base("销量（件）"), more], change=omit)
    assert "unmapped_column:credit" in draft["review"]["blockers"]
    unseen = doc(4, sheet([["工区", "净产量"], ["甲", "530"]]))
    draft = run([base("销量（件）"), unseen])
    assert "unmapped_table:销售" in draft["review"]["blockers"]


def test_report_comparison_requires_evidence_even_without_manual_unit():
    from app.services.source_bindings import report_scope

    definitions = {
        "volume": {"field": "qty", "method": "sum"},
        "unused": {"field": "credit", "unit": "元"},
    }
    req = [{"required": True, "metrics": ["volume"], "comparisons": ["同比"]}]
    scope = report_scope(SCOPE | {"required_units": []}, req, definitions, schema())
    assert scope["required_units"] == ["qty"]
    assert "missing_unit:qty" in run([base()], scope=scope)["review"]["blockers"]
    assert not run([base("销量（件）")], scope=scope)["review"]["blockers"]
    req[0].update(metrics=["unused"], comparisons=[])
    scope = report_scope(SCOPE, req, definitions, schema())
    assert (
        "unmapped_metric:credit"
        in run([base("销量（件）")], scope=scope)["review"]["blockers"]
    )


def test_shuffled_sources():
    split = doc(
        1,
        sheet([["销量", "单号"], ["3", "A"]], "北"),
        sheet([["单号", "销售量"], ["B", "5"]], "南"),
    )
    report = doc(2, text=GOOD)
    a, b = run([split, report]), run([report, split])
    assert a["review"] == b["review"]
    review = a["review"]
    assert not review["blockers"]
    assert review["units"]["qty"]["unit"] == "件"
    evidence = review["units"]["qty"]["evidence"][0]
    assert evidence["location"]["page"] == 1 and evidence["document_id"] == uid(2)
    assert evidence["quote"] == GOOD and len(evidence["sha256"]) == 64
    assert {m["location"]["sheet"] for m in review["mapping"]} == {"北", "南"}
    assert all(r.unit is None for r in a["records"])


def test_row_fanout():
    other = doc(
        3,
        sheet(
            [
                ["订单", "核销号", "核销金额"],
                ["A", "x", "2.50"],
                ["A", "y", "1.25"],
                ["B", "z", "1.00"],
            ],
            "核销",
        ),
    )
    draft = run([base(), other, doc(2, text=GOOD)])
    report = draft["review"]
    assert not report["blockers"]
    (link,) = report["relations"]
    assert link["right_rows"] == 3 and link["joined_rows"] == 2
    assert link["before"] == link["after"] == {"qty": "8"}
    assert link["coverage"] == 1 and link["fanout"] == 1
    (view,) = draft["views"].values()
    # P1 normalizes 1.00 to 1. Compare exact monetary values, not display scale.
    assert [Decimal(row["values"]["credit"]) for row in view["rows"]] == [
        Decimal("3.75"),
        Decimal("1.00"),
    ]
    assert len(draft["records"]) == 4


@pytest.mark.parametrize(
    "note",
    [
        "上期全部门店的销量按件统计",
        "本期S02的销量按件统计",
        "2026-03全部门店的销量按件统计",
        "本期全部门店的销量按件统计（已驳回）",
        "说明缺失",
    ],
)
def test_no_applicable_evidence(note):
    r = run([base(), doc(2, text=note)])["review"]
    assert r["units"]["qty"]["unit"] is None
    assert "missing_unit:qty" in r["blockers"]


def test_unknown_approval():
    result = run(
        [
            base(),
            doc(2, text="已批准：" + GOOD),
            doc(3, text="已批准：" + GOOD.replace("件", "箱")),
        ]
    )
    r = result["review"]
    assert "conflicting_unit:qty" in r["blockers"]
    assert len(r["units"]["qty"]["evidence"]) == 2
    with pytest.raises(EvidenceError):
        reviewed(result, {"review_sha256": result["sha256"]})
    selected = r["units"]["qty"]["evidence"][0]
    quality = reviewed(
        result,
        {
            "review_sha256": result["sha256"],
            "unit_resolutions": {"qty": selected["id"]},
        },
    )
    assert quality["units"]["qty"]["unit"] == selected["unit"]
    assert quality["units"]["qty"]["decision"] == selected["id"]
    with pytest.raises(EvidenceError):
        reviewed(
            result,
            {
                "review_sha256": result["sha256"],
                "unit_resolutions": {"qty": "invented"},
            },
        )


def test_source_priority_and_missing():
    assert run([base("销量（件）")])["review"]["units"]["qty"]["unit"] == "件"
    two = run([base("销量（箱）"), doc(2, text=GOOD)])["review"]
    assert "conflicting_unit:qty" in two["blockers"]
    r = run([base()], scope=SCOPE | {"required_units": []})["review"]
    assert not r["blockers"] and r["units"]["qty"]["unit"] is None


def test_unbound_or_omitted_quote():
    docs = [base(), doc(2, text=GOOD)]
    for change in (
        lambda p: p["binding"]["units"][0].update(unit="箱"),
        lambda p: p["binding"].update(read_indices=[]),
        lambda p: p["binding"].update(units=[]),
        lambda p: p["table_mappings"][0].update(document_id=uid(99)),
    ):
        assert run(docs, change=change)["review"]["blockers"]


def test_duplicate_and_orphan():
    other = doc(
        3,
        sheet(
            [
                ["订单", "核销号", "核销金额"],
                ["A", "x", "2"],
                ["A", "x", "2"],
                ["C", "z", "1"],
            ],
            "核销",
        ),
    )
    r = run([base(), other, doc(2, text=GOOD)])["review"]
    assert r["blockers"]
    assert (
        r["relations"][0]["orphan_right"] == 1 and r["relations"][0]["orphan_left"] == 1
    )


def test_fragment_pages_and_incomplete_sources():
    assert not run([base(), doc(2, text="背景。" * 1700 + GOOD)])["review"]["blockers"]
    assert run([base(), doc(2, text="背景。" * 15000 + GOOD)])["review"]["blockers"]


def test_valid_version_and_unapproved_proposals():
    scope = SCOPE | {"version": "V2"}
    data = run(
        [
            base(),
            doc(2, text="已批准：版本V2：" + GOOD),
            doc(3, text="已批准：版本V1：" + GOOD.replace("件", "箱")),
        ],
        scope=scope,
    )
    assert data["review"]["units"]["qty"]["unit"] == "件"
    assert not data["review"]["blockers"]
    for lead in ("待审批：", "审批不明：", "草案："):
        denied = run([base(), doc(2, text=lead + GOOD)])
        assert "ambiguous_approval:qty" in denied["review"]["blockers"]
        with pytest.raises(EvidenceError):
            reviewed(denied, {"review_sha256": denied["sha256"]})


def test_multi_grain_keys():
    data = schema().model_dump()
    for key, label, kind, required in [
        ("shop", "网点", "text", True),
        ("day", "经营日", "date", True),
        ("month", "月份", "month", True),
        ("goal", "月度目标", "integer", False),
        ("hours", "营业时长", "integer", False),
    ]:
        data["fields"].append(
            dict(
                field_id=key,
                display_name=label,
                description=label,
                semantic_definition=label,
                data_type=kind,
                required=required,
            )
        )
    docs = [
        doc(
            1,
            sheet(
                [
                    ["订单", "网点", "经营日", "月份", "销量（件）"],
                    ["A", "甲", "2026-04-01", "2026-04", "1"],
                    ["B", "甲", "2026-04-01", "2026-04", "2"],
                    ["C", "甲", "2026-04-02", "2026-04", "3"],
                ]
            ),
        ),
        doc(2, sheet([["网点", "月份", "月度目标"], ["甲", "2026-04", "100"]], "月")),
        doc(
            3,
            sheet(
                [
                    ["网点", "经营日", "营业时长"],
                    ["甲", "2026-04-01", "8"],
                    ["甲", "2026-04-02", "7"],
                ],
                "日",
            ),
        ),
    ]
    catalog, packet = catalog_for(
        docs,
        ExtractionSchema.model_validate(data),
        SCOPE,
        {str(d.document_id): str(i) * 64 for i, d in enumerate(docs)},
        "按日及月对照",
        [],
    )
    mappings = []
    roles = []
    for table, (keys, names) in zip(
        packet["tables"],
        [
            (["order"], ["order", "shop", "day", "month", "qty"]),
            (["shop", "month"], ["shop", "month", "goal"]),
            (["shop", "day"], ["shop", "day", "hours"]),
        ],
        strict=True,
    ):
        ref = {k: table[k] for k in ("document_id", "table_id")}
        roles.append(
            ref
            | {
                "role": "detail" if "order" in keys else "related",
                "keys": keys,
                "on": [] if "order" in keys else keys,
            }
        )
        mappings.append(ref | {"columns": dict(enumerate(names, 1))})
    candidate = {"table_mappings": mappings, "binding": {"tables": roles}}
    draft = bind_sources([], catalog, candidate)
    assert not draft["review"]["blockers"]
    assert len(draft["views"]) == 2
    views = {v["dimensions"][-1]: v["rows"] for v in draft["views"].values()}
    assert [p["values"]["goal"] for p in views["month"]] == ["100"]
    assert [p["values"]["hours"] for p in views["day"]] == ["8", "7"]
    assert all(
        rel["before"] == rel["after"] == {"qty": "6"}
        for rel in draft["review"]["relations"]
    )
    roles[1]["on"] = ["shop"]
    assert bind_sources([], catalog, candidate)["review"]["blockers"]


@pytest.mark.parametrize("second", ["销量（箱）", "销量"])
def test_incompatible_sheet_units_never_pool(second):
    main = doc(
        1,
        sheet([["订单", "销量（件）"], ["A", "3"]], "北"),
        sheet([["订单", second], ["B", "5"]], "南"),
    )
    draft = run([main])
    assert "incompatible_source_units:qty" in draft["review"]["blockers"]
    with pytest.raises(EvidenceError):
        reviewed(
            draft,
            {
                "review_sha256": draft["sha256"],
                "unit_resolutions": {
                    "qty": draft["review"]["units"]["qty"]["evidence"][0]["id"]
                },
            },
        )


def test_repeated_numeric_is_not_implicitly_additive():
    other = doc(
        3,
        sheet(
            [
                ["订单", "核销号", "核销金额"],
                ["A", "x", "10"],
                ["A", "y", "10"],
                ["B", "z", "10"],
            ],
            "核销",
        ),
    )
    review = run(
        [base(), other, doc(2, text=GOOD)], scope=SCOPE | {"additive_fields": ["qty"]}
    )["review"]
    assert "aggregation_unconfirmed:credit" in review["blockers"]


def test_cleaned_views_restrict_and_recompute():
    from types import SimpleNamespace

    from app.services.source_bindings import authorized_views, bound_schema

    other = doc(
        3,
        sheet(
            [["订单", "核销号", "核销金额"], ["A", "x", "2"], ["B", "z", "3"]], "核销"
        ),
    )
    draft = run([base(), other, doc(2, text=GOOD)])
    quality = reviewed(draft, {"review_sha256": draft["sha256"]})
    source = SimpleNamespace(id=UUID(int=9))
    fields = bound_schema(draft, quality)
    raw = [
        {"values": {"order": "A", "qty": "3"}},
        {"values": {"order": "B", "qty": "5"}},
    ]
    changed = [{"values": {"order": "B", "qty": "7"}}]
    views = authorized_views(
        source, draft, {"fields": list(fields["fields"])}, quality, changed, raw
    )
    assert [r["values"] for r in views["grain_1"]["rows"]] == [
        {"order": "B", "grain_1_qty": "7", "credit": "3"}
    ]
    with pytest.raises(EvidenceError):
        authorized_views(
            source,
            draft,
            fields,
            quality,
            [{"values": {"order": "C", "qty": "6"}}],
            raw,
        )


def test_scope_statements_are_located_and_keep_counterevidence():
    from app.services.report_coverage import review_contract

    docs = [base("销量（件）")] + [doc(i, text="包含全部订单。数据不完整。") for i in range(2, 5)]
    draft = run(docs)
    q = draft["review"]
    ctx = review_contract({},q,{"fields":[{"field_id":"order"},{"field_id":"qty"}]})
    evidence = [s for s in ctx["sources"] if s.get("kind") == "source_statement"]
    assert len(evidence) == 6
    assert all(s["location"]["page"] == 1 and s["sha256"] == q["sources"][s["document_id"]] for s in evidence)
    assert {s["quote"] for s in evidence} == {"包含全部订单","数据不完整"}
    assert "完整" not in str(ctx["decisions"])
    note = doc(2, text="范围包含全部订单。")
    note.sections = [note.sections[0].model_copy(update={"section_id":str(i),
        "location":note.sections[0].location.model_copy(update={"paragraph":i})}) for i in range(1,54)]
    docs = [base(), note]
    hashes = {str(d.document_id):"e"*64 for d in docs}
    _, packet = catalog_for(docs, schema(), SCOPE, hashes, "复核", [], filenames={str(docs[0].document_id):"C:/private/x.xlsx"})
    assert len(packet["fragments"])==53
    assert "source_name" not in packet["tables"][0]
