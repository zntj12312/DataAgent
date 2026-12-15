"""Protect the provider from misleading projections of its latest tool call."""

import unittest
from asyncio import run
from json import dumps, loads
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.messages import AIMessage, ToolMessage

from analysis.agent_boundary import AnalysisBoundary, _compact
from analysis.agent_contracts import Plan, STAGE, TimeRange, bind_plan, plan_preserves_scope


class AnalysisProjectionTests(unittest.TestCase):
    def test_only_executed_code_is_projected_out_of_the_latest_stage(self):
        from analysis.agent_contracts import EXECUTE
        def pair(name, key, arguments, data):
            return [
                AIMessage(content="", tool_calls=[{"name": name, "id": key, "args": arguments}]),
                ToolMessage(name=name, tool_call_id=key, content=dumps({"status": "ok", "data": data})),
            ]
        staged = pair(STAGE, "stage", {"source": "print(123)"}, {"code_ref": "active"})
        done = {"attempt_id": "one", "candidate": {"results": {"total": 123}}}
        other = pair(EXECUTE, "other", {"code_ref": "other"}, done)
        self.assertIn("source", _compact(staged + other)[0].tool_calls[0]["args"])
        self.assertIn("source", _compact(staged + pair(EXECUTE,"err",{"code_ref":"active"},{}))[0].tool_calls[0]["args"])
        projected = _compact(staged + pair(EXECUTE, "run", {"code_ref": "active"}, done))
        self.assertNotIn("source", projected[0].tool_calls[0]["args"])
        self.assertEqual(loads(projected[-1].content)["data"], done)
        self.assertIn("source", staged[0].tool_calls[0]["args"])
        from analysis.agent_contracts import PROPOSE
        newer = pair(PROPOSE, "new", {"plan": {}}, {"plan_version_id": "v2", "definition": {"goal":"repair"}})
        history = staged + pair(EXECUTE, "run", {"code_ref":"active"}, done) + newer
        self.assertEqual(len(_compact(history)), 2)
        self.assertEqual(len(history), 6)

    def test_latest_accepted_stage_keeps_its_full_source(self):
        messages = []
        for index, source in enumerate(("print(1)", "print(2)")):
            identity = f"tool-{index}"
            messages.append(AIMessage(content="", tool_calls=[{
                "name": STAGE, "args": {"plan_version_id": "plan", "source": source},
                "id": identity,
            }]))
            messages.append(ToolMessage(
                name=STAGE, tool_call_id=identity,
                content=dumps({"status": "ok", "data": {"code_ref": f"code-{index}"}}),
            ))
        projected = _compact(messages)
        self.assertIn("Previously staged", projected[0].tool_calls[0]["args"]["source"])
        self.assertEqual(projected[2].tool_calls[0]["args"]["source"], "print(2)")
        self.assertEqual(loads(projected[3].content), loads(messages[3].content))
        self.assertEqual(messages[0].tool_calls[0]["args"]["source"], "print(1)")

    def test_projection_retains_every_obligation_and_decision(self):
        from analysis.agent_contracts import CONTEXT
        from analysis.plan_review import model_requirements

        requirements = [
            {
                "origin": "user",
                "required": True,
                "section_id": "summary",
                "text": f"问题{i}",
                "id": str(i),
                "conditions": ["verified_response"],
                "chart_required": i == 0,
            }
            for i in range(12)
        ]
        raw = [dumps(item, ensure_ascii=False) for item in requirements]
        self.assertEqual(model_requirements(["plain text"]), ["plain text"])
        original = {
            "analysis_goal": "需求",
            "report_requirements": raw,
            "planning_context": {"original_goal": "需求", "purpose": "report"},
        }
        ev = {
            "id": "a",
            "document_id": "d1",
            "location": {"page": 1},
            "kind": "target",
            "approval": "approved",
            "chosen": True,
            "quote": "原始证据",
        }
        other = ev | {
            "id": "b",
            "kind": "change",
            "approval": "rejected",
            "chosen": False,
        }
        sources = [
            ev,
            other,
            ev | {"id": "c", "document_id": "d2"},
            ev | {"id": "d", "location": {"page": 2}},
        ]
        messages = [
            ToolMessage(
                name=CONTEXT,
                tool_call_id=str(i),
                content=dumps({"status": "ok", "data": data}),
            )
            for i, data in enumerate(
                [original, original] + [{"evidence": s} for s in sources]
            )
        ]
        output = [loads(x.content)["data"] for x in _compact(messages)]
        self.assertEqual(output[0]["analysis_goal"], "需求")
        self.assertEqual(output[0]["planning_context"], {"purpose": "report"})
        self.assertEqual(output[1], {"same_as_tool_call_id": "0"})
        restored = [
            g["applies_to_each_item"] | item
            for g in output[0]["report_requirements"]
            for item in g["items"]
        ]
        self.assertEqual(restored, requirements)
        self.assertEqual(output[2]["evidence"], ev)
        decision = output[3]["evidence"]
        self.assertEqual(decision.pop("same_quote_as_evidence_id"), "a")
        self.assertEqual(decision | {"quote": ev["quote"]}, other)
        self.assertEqual([x["evidence"] for x in output[4:]], sources[2:])
        self.assertEqual(loads(messages[0].content)["data"], original)
        self.assertEqual(
            loads(_compact(messages[3:])[0].content)["data"]["evidence"], other
        )

    def test_shell_history_preserves_complete_pairs_and_pages_under_pressure(self):
        from analysis.agent_contracts import PROPOSE

        def inspect(key, text):
            return [
                AIMessage(content="", tool_calls=[{
                    "id": key, "name": "workspace_shell", "args": {"command": f"cat {key}"},
                }]),
                ToolMessage(name="workspace_shell", tool_call_id=key, content=dumps({
                    "status": "ok", "data": {"stdout": text, "exit_code": 0, "workspace_sha256": key},
                })),
            ]

        history = inspect("oversized", "x" * 18000) + inspect("a", "old") + inspect("b", "grain") + inspect("c", "old")
        projected = _compact(history)
        self.assertEqual(len(history), len(projected))
        import model_window as window

        self.assertEqual(loads(projected[1].content)["data"]["stdout"], "x" * 18000)
        self.assertEqual(loads(projected[3].content)["data"]["stdout"], "old")
        self.assertEqual(window.fit_messages(projected), projected)
        with patch.object(window, "INPUT_BUDGET", 1800):
            compressed = window.fit_messages(projected)
        self.assertNotIn("stdout", compressed[1].content)
        self.assertEqual(compressed[1].tool_call_id, "oversized")
        self.assertEqual(compressed[2:], projected[2:])
        name = window._name(compressed[1])
        entry = loads(window.recall("cat /inputs/" + name, history)[name])
        self.assertEqual(entry["observation"], history[1].content)
        self.assertEqual(window.recall("cat /inputs/" + name, history[2:]), {})
        self.assertEqual(projected[4].tool_calls[0]["args"]["command"], "cat b")
        self.assertEqual(loads(projected[5].content)["data"]["stdout"], "grain")
        self.assertEqual(loads(projected[7].content)["data"]["stdout"], "old")
        self.assertEqual(loads(history[3].content)["data"]["stdout"], "old")
        plan = ToolMessage(name=PROPOSE, tool_call_id="plan", content=dumps({
            "status": "ok", "data": {"plan_version_id": "new"},
        }))
        after = _compact(history + [plan] + inspect("d", "x" * 18000))
        self.assertEqual(loads(after[5].content)["data"]["stdout"], "grain")
        self.assertEqual(loads(after[-1].content)["data"]["stdout"], "x" * 18000)

    def test_month_grouping_accepts_day_boundaries(self):
        window = TimeRange(field="day", grain="month", start="2026-01-02", end="2026-06-25")
        self.assertEqual(window.end, "2026-06-25")
        with self.assertRaises(ValueError):
            TimeRange(field="day", grain="month", start="2026-02-01", end="2026-02")

    def test_provider_is_not_usable_outside_native_analysis(self):
        request = SimpleNamespace(runtime=object(), model=object())
        with (
            patch("analysis.agent_boundary._target", return_value=False),
            patch("analysis.agent_boundary._authorized_model", return_value=True),
            patch("analysis.agent_boundary.stop", side_effect=lambda code: code),
        ):
            self.assertEqual(
                run(AnalysisBoundary().awrap_model_call(request, None)),
                "analysis_model_unauthorized",
            )

    def test_original_goal_and_requested_outputs_bind_to_autonomous_plan(self):
        scope = {
            "metric_definitions": [], "dimensions": [], "filters": [], "time_range": None,
            "assumptions": [], "expected_outputs": ["table", "chart"], "fact_refs": [],
        }
        model_plan = Plan.model_validate({
            "analysis_goal": "Rephrased goal",
            "expected_outputs": ["chart", "table"],
            "metric_definitions": [{"id": "total", "method": "sum", "field": "sales"}],
        })
        result = bind_plan(model_plan, scope, "Original goal.")
        self.assertEqual(result["analysis_goal"], "Original goal.")
        self.assertEqual(result["expected_outputs"], scope["expected_outputs"])
        self.assertTrue(plan_preserves_scope(scope, result, {"fields": [
            {"field_id": "sales", "data_type": "decimal"},
        ]}))
        self.assertFalse(plan_preserves_scope(scope, result, {"fields": []}))

    def test_repeated_growth_grain_is_normalized_only_when_it_agrees(self):
        scope = {"expected_outputs": ["table", "chart"]}
        window = {"field": "day", "start": "2026-01", "end": "2026-07", "grain": "month"}
        for repeated in ("month", "day"):
            plan = Plan.model_validate({
                "metric_definitions": [{"id": "sales_growth", "method": "growth_rate",
                    "field": "sales", "parameters": {"multiplier": "100", "grain": repeated}}],
                "metric_scopes": {"sales_growth": {"time_range": window}},
            })
            result = bind_plan(plan, scope, "Growth")
            parameters = result["metric_definitions"][0]["parameters"]
            self.assertEqual("grain" in parameters, repeated != "month")
