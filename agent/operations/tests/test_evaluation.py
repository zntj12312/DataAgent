from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import httpx

from operations import evaluation
from operations.cases import CASES


class EvaluationTests(unittest.TestCase):
    def test_numeric_and_required_coverage_accept_a_verified_auxiliary_operation(self):
        case = SimpleNamespace(checks={("describe", "mean"): 10}, shape=(2, 3), scope=CASES["describe"].scope)
        result = SimpleNamespace(scope=SimpleNamespace(row_count=2, column_count=3, operations=["schema", "describe", "iqr"]),
                                 evidence=[SimpleNamespace(operation="describe", data={"mean": 10})])
        files = {"result.json": b"", "report.md": b""}
        self.assertEqual(evaluation.check_success(case, result, files)["mismatches"], [])
        without_report = evaluation.check_success(case, result, {"result.json": b""})
        self.assertTrue(without_report["numeric_match"])
        self.assertEqual(without_report["mismatches"][0]["reason"], "artifact_set_mismatch")

    def test_tool_selection_and_parameter_quality_are_independent(self):
        scope = CASES["group"].scope
        messages = [{"type": "ai", "tool_calls": [
            {"name": "csv_schema", "args": {}},
            {"name": "csv_group", "args": {"group_by": "商品类别", "value_column": "实收额", "aggregation": "mean"}},
        ]}]
        self.assertEqual(evaluation.selection_quality(messages, scope), (True, False))
        messages[0]["tool_calls"][1]["args"]["aggregation"] = "sum"
        self.assertEqual(evaluation.selection_quality(messages, scope), (True, True))

    def test_numeric_checks_fail_if_a_required_number_is_wrong(self):
        data = {"describe": {"columns": [{"statistics": {"mean": 172.85714285714286}}]}}
        checks = {("describe", "columns", 0, "statistics", "mean"): 1210 / 7}
        self.assertEqual(evaluation.compare(data, checks), [])
        data["describe"]["columns"][0]["statistics"]["mean"] = 180
        self.assertEqual(evaluation.compare(data, checks)[0]["path"], "/describe/columns/0/statistics/mean")

    def test_missing_required_evidence_is_scored_as_mismatch(self):
        checks = {("group", "groups"): [{"key": "A", "value": 100}]}
        self.assertEqual(evaluation.compare({"schema": {}}, checks), [
            {"path": "/group/groups", "reason": "missing_evidence"},
        ])

    def test_refusal_rate_does_not_use_success_or_fault_cases(self):
        records = {
            "description": {"kind": "success", "passed": True, "status": "success"},
            "missing_field": {"kind": "refusal", "passed": False, "status": "evaluation_error"},
            "unauthorized": {"kind": "refusal", "passed": True, "status": "failed"},
            "partial_artifacts": {"kind": "fault", "passed": True, "status": "failed"},
            "monthly_trend": {"kind": "success", "passed": False, "status": "not_run_budget"},
        }
        summary = evaluation.summarize(records)
        self.assertEqual(summary["success"], {"planned": 2, "observed": 1, "passed": 1, "rate": 0.5})
        self.assertEqual(summary["refusal"], {"planned": 2, "observed": 1, "passed": 1, "rate": 0.5})
        self.assertEqual(summary["fault"], {"planned": 1, "observed": 1, "passed": 1, "rate": 1.0})

    def test_partial_download_returns_404_after_the_report_is_available(self):
        def gateway(request):
            return httpx.Response(200, content=b"real Gateway response")

        hook = evaluation.PartialDownload()
        with httpx.Client(transport=httpx.MockTransport(gateway), event_hooks={"response": [hook]}) as client:
            base = "http://127.0.0.1/api/threads/t/artifacts/mnt/user-data/outputs/"
            self.assertEqual(client.get(base + "result.json").status_code, 200)
            self.assertEqual(client.get(base + "report.md").status_code, 404)
        self.assertTrue(hook.injected)

    def test_real_preview_selects_only_real_cases_without_starting_gateway(self):
        names = evaluation.select_cases("real", None)
        self.assertIn("daily_trend", names)
        self.assertIn("unauthorized", names)
        self.assertNotIn("timeout", names)
        self.assertNotIn("partial_artifacts", names)
        self.assertTrue(all(CASES[name].real for name in names))

    def test_evidence_updates_preserve_observed_results(self):
        with TemporaryDirectory() as directory:
            target = Path(directory) / "evidence.json"
            evaluation.write_evidence(target, {"cases": {"first": {"status": "failed"}}})
            evaluation.write_evidence(target, {"cases": {"first": {"status": "failed"}, "second": {"status": "success"}}})
            self.assertIn('"status": "failed"', target.read_text(encoding="utf-8"))
            self.assertIn('"status": "success"', target.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
