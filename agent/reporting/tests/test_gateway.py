"""P4 private contracts, durable fencing and the native offline model."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from uuid import uuid4

from pydantic import ValidationError


def report_packet():
    return {
        "operation": "report",
        "payload": {
            "goal": "Explain the monthly revenue.",
            "sections": [
                {"id": "summary", "title": "Summary", "required": True, "claim_ids": ["claim"], "chart_refs": []},
                {"id": "data", "title": "Trend chart", "required": False, "claim_ids": ["claim"], "chart_refs": ["chart"]},
            ],
            "claims": [{"claim_id": "claim", "metric": "Revenue", "method": "sum", "value": "9007199254740993.12"}],
        },
    }


class GatewayContractsTest(unittest.TestCase):
    def test_structured_context_excludes_untrusted_values_and_historical_facts(self):
        from reporting.contracts import preparation

        report = preparation(report_packet())
        self.assertEqual(report["payload"]["claims"], [{"claim_id": "claim", "metric": "Revenue", "method": "sum"}])
        template = preparation({
            "operation": "template",
            "payload": {
                "sections": [{"id": "headline", "title": "Summary", "level": 1, "text": "2021 gross revenue was 999."}],
                "diagnostics": [],
                "template_type": "historical_report",
                "historical_facts": [{"value": "999"}],
                "content_b64": "untrusted",
            },
        })
        self.assertNotIn("999", str(template))
        self.assertNotIn("content_b64", template["payload"])
        changed = report_packet()
        changed["payload"]["sections"][0]["claim_ids"] = ["unverified"]
        with self.assertRaises(ValueError):
            preparation(changed)

    def test_offline_model_uses_structure_and_result_rejects_facts_and_unbound_refs(self):
        from reporting.contracts import checked_result, preparation
        from reporting.semantic import decide

        snapshot = preparation(report_packet())
        result = checked_result(snapshot, decide(snapshot))
        self.assertEqual(result["sections"][0]["content_blocks"], [{"kind": "summary", "refs": ["claim"]}])
        self.assertEqual(result["sections"][1]["content_blocks"], [
            {"kind": "table", "refs": ["claim"]}, {"kind": "chart", "refs": ["chart"]},
        ])
        altered = deepcopy(result)
        altered["sections"][0]["content_blocks"][0]["value"] = "1.3"
        with self.assertRaises(ValidationError):
            checked_result(snapshot, altered)
        altered = deepcopy(result)
        altered["sections"][0]["claim_refs"] = ["unverified"]
        with self.assertRaises(ValueError):
            checked_result(snapshot, altered)

    def test_template_semantics_identifies_optional_charts_and_missing_scope(self):
        from reporting.contracts import checked_result, preparation
        from reporting.semantic import decide

        snapshot = preparation({
            "operation": "template",
            "payload": {
                "sections": [
                    {"id": "revenue", "title": "同比收入与利润率图", "level": 1},
                    {"id": "appendix", "title": "附录", "level": 2},
                ],
                "template_type": "blank_template",
                "diagnostics": [],
            },
        })
        result = checked_result(snapshot, decide(snapshot))
        self.assertEqual(result["metrics"], ["收入", "利润率"])
        self.assertEqual(result["comparison_methods"], ["同比"])
        self.assertTrue(result["chart_requirements"])
        self.assertTrue(result["unresolved_rules"])
        self.assertEqual([item["required"] for item in result["sections"]], [True, False])

    def test_office_binding_replays_results_and_retirement_fences_new_work(self):
        from reporting.journal import Journal

        with TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "report.sqlite3")
            self.assertEqual(journal.reserve_office("render", "packet", "attempt"), ("start", None))
            self.assertEqual(journal.reserve_office("render", "packet", "attempt"), ("active", None))
            self.assertEqual(journal.reserve_office("render", "changed", "attempt"), ("changed", None))
            journal.finish_office("render", "packet", {"sha256": "foo"}, None)
            result = {"sha256": "foo"}
            self.assertEqual(journal.reserve_office("render", "packet", "attempt"), ("cached", result))
            self.assertEqual(journal.retire()[0]["resource"], "attempt")
            self.assertEqual(journal.reserve_office("render", "packet", "attempt"), ("cached", result))
            self.assertEqual(journal.reserve_office("verify", "packet", "new"), ("retired", None))

    def test_native_binding_cannot_replay_model_or_move_to_second_run(self):
        from reporting.contracts import preparation
        from reporting.journal import Journal

        with TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "report.sqlite3")
            packet = preparation(report_packet())
            self.assertTrue(journal.prepare(packet))
            self.assertTrue(journal.prepare(packet))
            self.assertFalse(journal.prepare({**packet, "operation": "template"}))
            run, other = str(uuid4()), str(uuid4())
            self.assertEqual(journal.reserve_model(run), packet)
            self.assertIsNone(journal.reserve_model(run))
            self.assertIsNone(journal.reserve_model(other))
            journal.finish_model(run, {"sections": []}, 10, 12)
            self.assertEqual(journal.outcome(run)["result"], {"sections": []})
            self.assertEqual(journal.outcome(run)["model_calls"], 1)
            self.assertEqual(journal.outcome(run)["tokens"], 10)
            self.assertIsNone(journal.outcome(other))
            journal.retire()
            self.assertIsNone(journal.reserve_model(run))

@unittest.skipUnless(os.environ.get("DATAAGENT_P4_GATEWAY_TEST") == "1", "requires the private offline Gateway")
class GatewayRestartTest(unittest.TestCase):
    def test_existing_semantic_outcome_survives_gateway_restart(self):
        import socket
        from argparse import Namespace
        from secrets import token_hex, token_urlsafe
        from time import monotonic, sleep

        import httpx

        from documents.runtime import build_environment
        from launch import ROOT, assert_baseline, gateway
        from reporting.contracts import ASSISTANT, RUN_INSTRUCTION
        from reporting.launch import enable_reporting

        repo = ROOT.parent / "DeerFlow"
        assert_baseline(repo)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        args = Namespace(repo=repo, port=port, model="offline", sandbox="aio", aio_registry="ghcr")
        state = ROOT / ".runtime" / ("p4-native-" + uuid4().hex[:12])
        state.mkdir(parents=True)
        token, csrf = token_urlsafe(40), token_hex(16)
        env, _ = build_environment(state, args, token)
        enable_reporting(env)
        headers = {
            "X-DeerFlow-Internal-Token": token,
            "X-DeerFlow-Owner-User-Id": "fastapi-" + uuid4().hex,
            "X-CSRF-Token": csrf, "Cookie": f"csrf_token={csrf}",
        }
        outsider = headers | {"X-DeerFlow-Owner-User-Id": "fastapi-" + uuid4().hex}
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as client:
            def request(method, path, **kwargs):
                return client.request(method, path, headers=headers, **kwargs).raise_for_status().json()

            with gateway(args, env, client, state / "gateway.log"):
                identifier = request("POST", "/api/threads", json={"assistant_id": ASSISTANT})["thread_id"]
                private = f"/api/dataagent/v1/p4/threads/{identifier}"
                native = f"/api/threads/{identifier}"
                packet = report_packet()
                request("POST", private + "/preparation", json=packet)
                self.assertEqual(client.post(private + "/preparation", headers=outsider, json=packet).status_code, 404)
                run = request("POST", native + "/runs", json={
                    "assistant_id": ASSISTANT,
                    "input": {"messages": [{"role": "user", "content": RUN_INSTRUCTION}]},
                })["run_id"]
                deadline = monotonic() + 30
                while (record := request("GET", f"{native}/runs/{run}"))["status"] in {"pending", "running"}:
                    if monotonic() >= deadline:
                        self.fail("Native P4 model exceeded the synthetic deadline")
                    sleep(0.20)
                self.assertEqual(record["status"], "success")
                url = f"{private}/runs/{run}/outcome"
                expected = request("GET", url)
                self.assertEqual(expected["model_calls"], 1)
                self.assertNotIn("9007199254740993.12", repr(expected))
                self.assertEqual(request("POST", private + "/retire", json={}), {"released": True})
            with gateway(args, env, client, state / "gateway-restart.log"):
                self.assertEqual(request("GET", url), expected)
                self.assertEqual(client.get(url, headers=outsider).status_code, 404)
                self.assertEqual([row["run_id"] for row in request("GET", native + "/runs")], [run])
