"""No external transport. Use temporary ledgers and synthetic source fragments."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from model_client.transport import Ledger, A5_EVALUATION_SCOPE, RETAIL_SCOPE, BudgetBlocked
from types import SimpleNamespace
from documents.semantic import anchor
from analysis.agent_contracts import bind_metric_view, metric_view


class TestRetail(unittest.TestCase):
    def test_view_is_a_checked_hint_not_an_authorization(self):
        snap = {
            "views": {"inventory": {"dimensions": ["sku"], "measures": ["day_net"]}},
            "rows": [{"values": {"net": "1"}}],
        }
        scope = {"filters": [], "dimensions": [], "time_range": None}
        metric = dict(
            field="day_net",
            parameters={"view": "inventory"},
            method="count",
            unit="observations",
        )
        for changes in (dict(field="net"), dict(parameters={"view": "monthly"})):
            with self.assertRaises(ValueError):
                bind_metric_view(snap, metric | changes, scope)
        with self.assertRaises(ValueError):
            bind_metric_view({}, metric, scope)
        bind_metric_view(snap, metric, scope)
        self.assertEqual((metric["unit"], metric["parameters"]), ("条", {}))

    def extracted(self, fragments, items):
        model = SimpleNamespace(
            name="local", version="test", extract=lambda _: json.dumps({"items": items})
        )
        return anchor(
            model,
            [
                dict(
                    text=t,
                    document_id=str(uuid4()),
                    logical_record_id=str(uuid4()),
                    source_location={"kind": "pdf", "page": i + 1},
                )
                for i, t in enumerate(fragments)
            ],
        )

    def test_spans(self):
        item = dict(
            kind="fact",
            domain="生产",
            name="停工",
            subject="车间",
            fragment=0,
            approval="observed",
            confidence=0.8,
            content="停工日。次日恢复。",
            evidence="停工日。次日恢复。",
        )

        def take(**changes):
            return self.extracted(["巡检。停工日。次日恢复。"], [item | changes])

        self.assertEqual(take()[0]["source_location"]["page"], 1)
        for error in (
            dict(evidence="fake"),
            dict(first=0),
            dict(last=6),
            dict(fragment=1),
        ):
            with self.assertRaises(ValueError):
                take(**error)

    def test_only_explicit_shared_policy_can_be_consolidated(self):
        # Discovery no longer assigns a document-level approval to neighbouring facts.
        policy = "批准Z号政策，自2027年1月起适用。"
        rule = dict(
            kind="rule",
            domain="质量",
            name="验收范围",
            subject="Z",
            fragment=0,
            approval="approved",
            confidence=0.95,
            content=policy,
            evidence=policy,
        )
        observation = rule | dict(
            name="例外",
            approval="observed",
            content="质量规则。",
            evidence="质量规则。",
            fragment=1,
        )
        docs = [policy, "质量规则。"]
        rows = self.extracted(docs, [rule, observation])
        self.assertEqual([i["approval"] for i in rows], ["approved", "observed"])
        self.assertNotEqual(rows[0]["document_id"], rows[1]["document_id"])
        with self.assertRaises(ValueError):
            self.extracted(
                docs,
                [
                    observation
                    | {"evidence": policy + docs[1], "content": policy + docs[1]}
                ],
            )

    def test_retail_global_only_and_unresolved(self):
        with TemporaryDirectory() as temp:
            db = Path(temp) / "ledger.db"
            old = Ledger(db, stage=A5_EVALUATION_SCOPE, legacy_limits=True)
            old.finish(old.reserve(1536), "timeout")
            self.assertFalse(old.can_start())
            before = list(map(dict, old.records()))
            new = Ledger(db, stage=RETAIL_SCOPE, legacy_limits=True)
            for _ in range(7):
                new.finish(new.reserve(1536, run_id=str(uuid4())), "timeout")
            self.assertEqual(before, list(map(dict, old.records()))[:1])
            self.assertFalse(new.can_start())
            with self.assertRaises(BudgetBlocked):
                new.reserve(1536)

    def test_cross_grain(self):
        panel = {"measures": ["target"], "dimensions": ["month"]}
        snapshot = {
            "views": {"monthly": panel},
            "schema": {
                "fields": [{"field_id": f} for f in ["amount", "target", "month"]]
            },
        }
        scope = dict(dimensions=["month"], time_range=None, filters=[])
        self.assertIs(
            metric_view(snapshot, {"field": "target", "method": "sum"}, scope), panel
        )
        calendar = {
            "measures": ["daily"],
            "dimensions": ["campaign", "period"],
            "required_dimensions": ["campaign"],
        }
        snapshot["views"]["calendar"] = calendar
        with self.assertRaises(ValueError):
            metric_view(
                snapshot,
                {"field": "daily", "method": "sum"},
                scope | {"dimensions": ["period"]},
            )
        self.assertIs(
            metric_view(
                snapshot,
                {"field": "daily", "method": "sum"},
                scope | {"dimensions": ["campaign", "period"]},
            ),
            calendar,
        )
        with self.assertRaises(ValueError):
            metric_view(
                snapshot,
                {"field": "target", "method": "ratio", "other_field": "amount"},
                scope,
            )
        with self.assertRaises(ValueError):
            metric_view(
                snapshot,
                {"field": "target", "method": "sum"},
                scope | {"dimensions": ["sku"]},
            )
