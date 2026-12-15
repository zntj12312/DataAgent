"""The author receives a compact copy, never a modified checkpoint."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest import TestCase, skipUnless

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from analysis import agent_boundary as b, compound, execution_context as view, intent
from analysis.agent_contracts import PROPOSE, STAGE, SUBMIT, batch_plan, canonical


def pair(name, call_id, **data):
    return [
        AIMessage(content="", tool_calls=[{"id": call_id, "name": name, "args": {}}]),
        ToolMessage(
            name=name,
            tool_call_id=call_id,
            content=json.dumps({"status": "ok", "data": data}),
        ),
    ]


class ExecutionWindowTests(TestCase):
    def test_only_complete_turns_cut_and_failed_handoff_retained(self):
        source = [
            HumanMessage(content="goal"),
            *pair("analysis_context", "old", private="planning-only"),
            *pair(PROPOSE, "p", draft_id="approved"),
            *pair(STAGE, "s", code_ref="bound"),
            *pair(
                "execute_analysis",
                "exec",
                attempt_id="trial",
                candidate={"results": {"x": "12.250"}},
            ),
            *pair(
                SUBMIT, "v", submissions=[{"status": "failed", "code": "mismatch"}]
            ),
            *pair(
                "analysis_context",
                "read",
                evidence={"id": "needed", "quote": "fresh text"},
            ),
        ]
        before = [m.model_dump() for m in source]
        visible = view.window(source, {"draft_id": "approved"}, b._reply)
        self.assertEqual(
            [m.tool_call_id for m in visible if isinstance(m, ToolMessage)],
            ["p", "s", "exec", "v", "read"],
        )
        self.assertIn("mismatch", str(visible))
        self.assertIn("12.250", str(visible))
        passed = source[:9] + pair(
            SUBMIT,
            "confirmed",
            submissions=[{"data": {"receipt": {"status": "submitted"}}}],
        )
        pruned = view.window(passed, {"draft_id": "approved"}, b._reply)
        self.assertNotIn("12.250", str(pruned))
        self.assertIn("confirmed", str(pruned))
        self.assertNotIn("planning-only", str(visible))
        self.assertEqual(before, [m.model_dump() for m in source])
        self.assertEqual(view.window(source, {"draft_id": "stale"}, b._reply), source)

    def test_group_identity_decimal_strings_and_scalar(self):
        tables = [
            {"id": "out", "by": ["shop"], "columns": ["x", "y"]},
            {"id": "all", "by": [], "columns": ["total"]},
        ]
        original = {
            "out": [
                {"shop": "A", "x": "0.1234567890123456789", "y": "0"},
                {"shop": "B", "x": "1", "y": "2"},
            ],
            "all": [{"total": "9007199254740993"}],
        }
        packet = {"results": compound.flatten(original, tables)}
        self.assertEqual(
            view.rows(packet, {"result_tables": tables})["results"], original
        )
        packet["results"]["out.y"].reverse()
        self.assertIs(view.rows(packet, {"result_tables": tables}), packet)

    @skipUnless(os.getenv("EXECUTION_REPLAY"), "needs a synthetic compound candidate")
    def test_persisted_receipt_roundtrip_and_active_batch(self):
        url = Path(os.environ["EXECUTION_REPLAY"]).as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(url, uri=True)) as db:
            snap, state = map(
                json.loads, db.execute("SELECT snapshot,state FROM analysis").fetchone()
            )
        before = canonical(state)
        plan = state["plans"][-1]
        d = plan["definition"]
        progress = intent.progress(state, plan["review"])
        current = view.brief(snap, state, progress)
        self.assertEqual(current["markdown"], d["intent"])
        self.assertEqual(
            current["source_data_version_id"], snap["source_data_version_id"]
        )
        self.assertEqual(
            [i["id"] for i in current["evidence_index"]],
            [x["id"] for x in snap["review_context"]["sources"]],
        )
        self.assertNotIn("quote", current["evidence_index"][0])
        attempt = next(iter(state["attempts"].values()))
        self.assertEqual(current["batch_index"], attempt["batch_index"])
        tables = batch_plan(d, attempt["batch_index"])["result_tables"]
        self.assertEqual(set(current["result_tables"]), {t["id"] for t in tables})
        result = view.rows(attempt["candidate"], d)
        self.assertEqual(
            compound.flatten(result["results"], tables), attempt["candidate"]["results"]
        )
        self.assertLess(len(canonical(result)), len(canonical(attempt["candidate"])))
        self.assertEqual(canonical(state), before)
        pending = progress["pending"]
        self.assertGreater(len(pending), 1)
        reordered = view.brief(
            snap, state, progress | {"pending": list(reversed(pending))}
        )
        self.assertEqual(reordered["batch_index"], attempt["batch_index"])
        later = view.brief(snap, state, progress | {"pending": pending[1:]})
        self.assertNotEqual(current["batch_index"], later["batch_index"])
        self.assertTrue(
            set(current["result_tables"]).isdisjoint(later["result_tables"])
        )
