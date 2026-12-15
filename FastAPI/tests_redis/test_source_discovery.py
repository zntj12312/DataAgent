"""General source graph, immutable evidence and negative controls. Never uses a provider."""

from hashlib import sha256
from types import SimpleNamespace as Row
from uuid import uuid4

import pytest
from app.schemas.workflow_requests import NewWorkflow
from app.services import source_snapshot
from app.services.document_evidence import EvidenceError
from app.services.source_discovery import wire

from tests_redis.legacy_source_fixture import build


def sample():
    uid = str(uuid4())

    def table(name, cols, rows):
        return {
            "document_id": uid,
            "table_id": name,
            "location": {"kind": "xlsx", "sheet": name},
            "fields": {f"{name}_c{i}": c for i, c in enumerate(cols, 1)},
            "columns": [1, 2],
            "rows": rows,
            "positions": list(range(2, len(rows) + 2)),
        }

    data = {
        "files": {uid: {"name": "lab.xlsx", "sha256": "b" * 64, "status": "ok"}},
        "sections": {
            "s1": {
                "document_id": uid,
                "location": {"kind": "docx", "paragraph": 3},
                "text": "首次为十天。已批准五天。两天申请被驳回。",
            }
        },
        "tables": {
            "t1": table("t1", ["仪器", "批次"], [["D", "a"], ["D", "b"], ["E", "a"]]),
            "t2": table("t2", ["仪器", "检测批号"], [["D", "a"], ["D", "b"]]),
        },
    }
    rules = [
        {"ref": "s1", "quote": q, "meaning": "复核周期", "status": s}
        for q, s in (
            ("首次为十天", "historical"),
            ("已批准五天", "active"),
            ("两天申请被驳回", "rejected"),
        )
    ]
    link = {
        "mode": "exact",
        "left": "t1",
        "right": "t2",
        "left_on": ["t1_c1", "t1_c2"],
        "right_on": ["t2_c1", "t2_c2"],
        "cardinality": "n:1",
        "reason": "按仪器与批次关联，保留缺失。",
    }
    plan = {
        "primary": "t1",
        "tables": {"t1": "检测批次", "t2": "逐批校准"},
        "links": [link],
        "rules": rules,
        "questions": [],
    }
    return data, {
        "plan": plan,
        "input_sha256": sha256(wire(data, sort=True)).hexdigest(),
        "mode": "model",
        "commands": 2,
    }


def test_same_labels_different_names_maintain_row_grain_and_audit(monkeypatch):
    data, out = sample()
    d = build(data, out, uuid4())
    assert not d["review"]["blockers"]
    assert len(d["lineage"]) == 3 and d["source_links"]["links"][0]["pairs"] == [
        [0, 0],
        [1, 1],
    ]
    rel = d["review"]["relations"][0]
    assert rel["orphan_left"] == 1 and rel["coverage"] == pytest.approx(2 / 3)
    assert rel["examples"] == [[2, 2], [3, 3]]
    rules = d["review"]["source_statements"]
    assert [r["chosen"] for r in rules] == [False, True, False]
    assert all(r["location"]["paragraph"] == 3 and r["scope"] for r in rules)
    root = Row(
        id=uuid4(), quality_json={"source_statements": d["review"]["source_statements"]}
    )
    schema = {"fields": d["fields"].copy()}
    monkeypatch.setattr(source_snapshot, "confirmed", lambda *args: d)
    views, links = source_snapshot.authorized_views(None, root, root, [], schema)
    assert len({f["display_name"] for f in schema["fields"]}) == 4
    assert views["t2"]["rows"][1]["values"]["t2_c2"] == "b" and links["primary"] == "t1"


def test_derived_match_and_exact_cell_anchor():
    data, out = sample()
    out["plan"]["links"][0].update(mode="derived", pairs=[[0, 1], [1, 0]])
    out["plan"]["rules"].append(
        {"ref": "t2.1.0", "quote": "D", "meaning": "受检仪器", "status": "active"}
    )
    d = build(data, out, uuid4())
    assert d["source_links"]["links"][0]["pairs"] == [[0, 1], [1, 0]]
    assert d["review"]["source_statements"][-1]["location"] == {
        "kind": "xlsx",
        "sheet": "t2",
        "row": 3,
        "column": 1,
    }


@pytest.mark.parametrize(
    "bad",
    [
        {"left_on": ["missing"]},
        {"mode": "derived", "pairs": [[0, 0], [0, 0]]},
        {"mode": "derived", "pairs": [[0, 0], [0, 1]]},
        {"mode": "derived", "pairs": [[0, 2]]},
        {"mode": "derived", "pairs": [[-1, 0]]},
        {"mode": "exact", "pairs": [[0, 0]]},
        {"left_on": ["t1_c1"], "right_on": ["t2_c1"]},
        {"right": "unowned"},
    ],
)
def test_invalid_joins_block_publication(bad):
    data, out = sample()
    out["plan"]["links"][0].update(bad)
    assert build(data, out, uuid4())["review"]["status"] == "needs_review"


@pytest.mark.parametrize(
    "bad",
    [
        {"ref": "s99"},
        {"ref": "t2.-1.0"},
        {"quote": "伪造的记录"},
        {"quote": "天"},
        {"status": "uncertain"},
    ],
)
def test_unresolved_or_fabricated_evidence_blocks_publication(bad):
    data, out = sample()
    out["plan"]["rules"][0].update(bad)
    assert build(data, out, uuid4())["review"]["blockers"]


def test_closed_protocol_and_source_fingerprint():
    with pytest.raises(ValueError):
        NewWorkflow(
            goal="按日期分析", document_ids=[uuid4()], source_profile="retail-v1"
        )
    data, out = sample()
    out["plan"]["questions"] = ["缺少审批材料"]
    assert build(data, out, uuid4())["review"]["status"] == "needs_review"
    out["plan"]["tables"].pop("t2")
    with pytest.raises(EvidenceError, match="invalid_source_tables"):
        build(data, out, uuid4())
    data["tables"]["t1"]["rows"][0][0] = "changed"
    with pytest.raises(EvidenceError, match="snapshot_version_mismatch"):
        build(data, out, uuid4())


def test_reordered_clean_rows_use_stable_ids(monkeypatch):
    from app.services import cleaning_storage

    data, out = sample()
    d = build(data, out, uuid4())
    rows = [
        {"id": ref["row_id"], "values": {"t1_c1": r[0], "t1_c2": r[1]}}
        for ref, r in zip(d["lineage"], data["tables"]["t1"]["rows"], strict=True)
    ]
    monkeypatch.setattr(source_snapshot, "confirmed", lambda *args: d)
    monkeypatch.setattr(
        cleaning_storage, "source_snapshot", lambda *args: Row(rows=rows)
    )

    def project(now):
        return source_snapshot.authorized_views(
            None,
            Row(
                id=uuid4(),
                quality_json={"source_statements": d["review"]["source_statements"]},
            ),
            Row(
                id=uuid4(),
                quality_json={"source_statements": d["review"]["source_statements"]},
            ),
            now,
            {"fields": []},
        )[1]

    with pytest.raises(EvidenceError, match="source_links_changed"):
        project([rows[0] | {"values": {"t1_c1": "invalid"}}])
    result = project([rows[2], rows[0]])
    link = result["links"][0]
    assert result["positions"]["t1"] == [4, 2]
    assert (
        link["pairs"] == [[1, 0]]
        and link["coverage"] == 0.5
        and link["orphan_right"] == 1
    )


def test_incomplete_cli_cleanup_does_not_return_slot():
    from unittest.mock import Mock

    from app.services.workflow_gateway import GatewayFailure, P1Gateway

    gateway = object.__new__(P1Gateway)
    gateway.thread = "/threads/" + str(uuid4())
    gateway.request = Mock(return_value={"status": "success"})
    gateway.confirm_terminal_release = Mock(return_value=True)
    gateway.retire_parser = Mock(return_value=False)
    release = Mock()
    with pytest.raises(GatewayFailure, match="gateway_cleanup_unconfirmed"):
        gateway.extract(
            {"discovery": {"files": {}}}, uuid4(), True, Mock(), Mock(), release
        )
    release.assert_not_called()


def test_report_uses_only_effective_rules_and_retains_decisions(monkeypatch):
    from app.services.report_review import source_context

    data, out = sample()
    draft = build(data, out, uuid4())
    owner = uuid4()
    root = Row(
        id=uuid4(),
        user_id=owner,
        parent_version_id=None,
        extraction_version_id=uuid4(),
        quality_json=draft["review"]
        | {"sources": {k: v["sha256"] for k, v in data["files"].items()}},
        schema_definition={},
        lineage_sha256="l",
        content_sha256="c",
    )
    monkeypatch.setattr(source_snapshot, "confirmed", lambda session, source: draft)
    ctx = source_context(
        Row(get=lambda *a: root), Row(user_id=owner, data_version_id=root.id), []
    )
    assert ctx["statements"] == ["已批准五天"]
    assert [r["chosen"] for r in ctx["approval_history"]] == [False, True, False]
    assert all(r["scope"] and r["quote"] for r in ctx["approval_history"])


def test_unjoined_snapshot_passes_sources_to_planning_and_report(monkeypatch):
    from app.services.report_review import source_context
    from app.services.source_discovery import build as snapshot

    data, _ = sample()
    d = snapshot(data, uuid4())
    review = d["review"]
    assert review["profile"] == "source-bundle-v2" and review["commands"] == 0
    assert review["section_count"] == 1 and review["status"] == "snapshot_ready"
    assert not {"relations", "source_statements", "confirmed_by"}.intersection(review)
    assert [t["rows"] for t in review["tables"]] == [3, 2]
    assert d["views"]["t2"]["rows"] == data["tables"]["t2"]["rows"]
    assert d["source_links"]["positions"] == {"t1": [2, 3, 4], "t2": [2, 3]}
    monkeypatch.setattr(
        source_snapshot,
        "preview",
        lambda *a: {"review": review, "review_sha256": "a" * 64},
    )
    quality = source_snapshot.quality(None, None, [])
    assert quality["validation"] == "source_integrity" and "confirmed_by" not in quality
    owner = uuid4()
    root = Row(
        id=uuid4(),
        user_id=owner,
        parent_version_id=None,
        extraction_version_id=uuid4(),
        quality_json=quality,
        schema_definition={"fields": d["fields"]},
        lineage_sha256="x",
        content_sha256="y",
    )
    monkeypatch.setattr(source_snapshot, "confirmed", lambda *_: d)
    views, raw = source_snapshot.authorized_views(
        None, root, root, [], {"fields": list(d["fields"])}
    )
    assert len(views["t2"]["rows"]) == 2 and "links" not in raw and "rules" not in raw
    assert raw["files"] == data["files"] and raw["sections"] == data["sections"]
    ctx = source_context(
        Row(get=lambda *a: root), Row(user_id=owner, data_version_id=root.id), []
    )
    assert ctx["statements"] == [] and "approval_history" not in ctx
    assert ctx["catalog"]["sections"] == raw["sections"]
    assert "rows" not in ctx["catalog"]["tables"][0] or isinstance(
        ctx["catalog"]["tables"][0]["rows"], int
    )


def test_blocked_file_and_confirmation_digest_cannot_be_overridden(monkeypatch):
    from app.services.source_discovery import build as snapshot

    data, _ = sample()
    data["files"]["missing"] = {"name": "scan.pdf", "status": "needs_ocr"}
    draft = snapshot(data, uuid4())
    assert "needs_ocr" in draft["review"]["blockers"][0]
    monkeypatch.setattr(source_snapshot, "load", lambda *_: draft)
    version = Row(
        schema_definition={
            "source_snapshot": {"sha256": "a" * 64},
            "fields": draft["fields"],
        }
    )
    confirmation = {
        "review_sha256": "a" * 64,
        "accept_failed_sources": False,
        "accepted_record_ids": None,
        "resolutions": {},
    }
    with pytest.raises(EvidenceError, match="needs_review"):
        source_snapshot.selection(None, version, [object()], confirmation)
    with pytest.raises(EvidenceError, match="review_confirmation_required"):
        source_snapshot.selection(
            None, version, [object()], confirmation | {"review_sha256": "b" * 64}
        )


def test_business_question_only_for_unresolved_review():
    from app.services.analysis_runner import clarification_question

    question = {
        "stopped_reason": "review_needs_clarification",
        "clarification": "同日生效的两份合同以哪份为准？",
    }
    assert clarification_question(question) == question["clarification"]
    assert (
        clarification_question(question | {"stopped_reason": "model_call_uncertain"})
        is None
    )
    assert (
        clarification_question(question | {"clarification": {"internal": "x"}}) is None
    )
    assert clarification_question(question | {"clarification": "  "}) is None
