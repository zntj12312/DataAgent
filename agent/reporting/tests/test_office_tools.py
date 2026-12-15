"""Offline provider envelopes, using the same session and dispatcher as live calls."""

import json
import os
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from reporting import office_tools as tools
from reporting.workspace import Session


def reply(args, name=tools.NAME, cid="call_0"):
    return {
        "finish_reason": "tool_calls",
        "message": {
            "role": "assistant",
            "reasoning_content": "private",
            "tool_calls": [
                {
                    "type": "function",
                    "id": cid,
                    "function": {
                        "name": name,
                        "arguments": args
                        if isinstance(args, str)
                        else json.dumps(args),
                    },
                }
            ],
        },
    }


def session(image="unused"):
    return Session(SimpleNamespace(retired=lambda: False), uuid4().hex, image)


class OfficeTools(TestCase):
    def test_correct_then_pair_without_leaking_malformed_command(self):
        s = session()
        with (
            patch(
                "reporting.semantic._metered_choice",
                side_effect=[
                    reply('{"command":"bad-secret"'),
                    reply({"command": "ls"}),
                    reply({"command": "make"}, cid="call_1"),
                ],
            ) as model,
            patch(
                "cleaning.workspace.execute",
                side_effect=[
                    ({"exit_code": 0, "stdout": "file.txt"}, {"a": "QQ=="}),
                    ({"exit_code": 0}, {"report.docx": "Qg=="}),
                ],
            ) as run,
        ):
            s.ask({}, "writer", target="report.docx", native=True)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[-1], {"a": "QQ=="})
        self.assertEqual(s.receipt()["corrections"][0]["line"], 1)
        second, last = model.call_args_list[1:]
        self.assertIn("invalid_arguments_json", second.args[0][-1]["content"])
        self.assertNotIn("bad-secret", str(model.call_args_list) + str(s.receipt()))
        self.assertNotIn("private", str(last))
        self.assertEqual(last.kwargs["tools"], [tools.SHELL])
        msgs = last.args[0]
        self.assertEqual(
            [m["role"] for m in msgs], ["system", "user", "assistant", "tool"]
        )
        self.assertEqual(msgs[-2]["tool_calls"][0]["id"], msgs[-1]["tool_call_id"])
        self.assertIn("file.txt", msgs[-1]["content"])

    def test_no_early_review_or_arbitrary_dispatch(self):
        s = session()
        decision = reply({"decision": "pass", "reason": "checked"}, tools.DECIDE)
        with (
            patch(
                "reporting.semantic._metered_choice",
                side_effect=[
                    decision,
                    reply({"command": "check"}),
                    decision,
                ],
            ) as model,
            patch(
                "cleaning.workspace.execute",
                return_value=({"exit_code": 0, "stdout": "data"}, {}),
            ) as run,
        ):
            result, _ = s.ask({}, "reviewer", native=True)
        self.assertEqual(result["decision"], "pass")
        run.assert_called_once()
        self.assertEqual(model.call_args_list[0].kwargs["tools"], [tools.SHELL])
        self.assertIn(tools.VERDICT, model.call_args.kwargs["tools"])

    def test_last_decision_can_correct_without_an_extra_shell(self):
        s = session()
        with (
            patch(
                "reporting.semantic._metered_choice",
                side_effect=[
                    reply({"command": "inspect"}),
                    reply({"command": "late"}),
                    reply(
                        {"decision": "needs_review", "reason": "unclear"}, tools.DECIDE
                    ),
                ],
            ) as model,
            patch(
                "cleaning.workspace.execute",
                return_value=({"exit_code": 0, "stdout": "data"}, {}),
            ) as run,
        ):
            result, _ = s.ask({}, "reviewer", native=True, rounds=2)
        run.assert_called_once()
        self.assertEqual(result["decision"], "needs_review")
        self.assertEqual(s.receipt()["corrections"][0]["error"], "invalid_tool")
        self.assertEqual(
            model.call_args_list[0].args[0][:2], model.call_args_list[1].args[0][:2]
        )
        for step in model.call_args_list[1:]:
            self.assertEqual(step.kwargs["tools"], [tools.VERDICT])
            self.assertIn(tools.DECIDE, step.args[0][-1]["content"])

    def test_provider_forces_tool_but_not_review_decision(self):
        from unittest.mock import AsyncMock

        import httpx

        from model_client.transport import A4_SCOPE_ENV, RETAIL_SCOPE
        from reporting.semantic import _metered_choice

        with (
            patch.dict(
                os.environ,
                {
                    A4_SCOPE_ENV: RETAIL_SCOPE,
                    "DATAAGENT_P4_REPORT_DEEPSEEK": "1",
                    "DATAAGENT_A31_LEDGER": "unused",
                    "DEEPSEEK_API_KEY": "offline-placeholder",
                },
            ),
            patch("model_client.transport.Ledger"),
            patch("model_client.transport.AsyncMeteredTransport"),
            patch("httpx.AsyncClient") as http,
        ):
            os.environ.pop("DATAAGENT_P4_EVAL_LAST_ID", None)
            client = http.return_value.__aenter__.return_value
            client.post = AsyncMock(
                return_value=httpx.Response(
                    200,
                    json={
                        "choices": [
                            reply(
                                {"decision": "reject", "reason": "unsupported"},
                                tools.DECIDE,
                            )
                        ]
                    },
                )
            )
            choice = _metered_choice([], True, seconds=3, tools=[tools.VERDICT])
            payload = client.post.call_args.kwargs["json"]
        self.assertEqual(
            payload["tool_choice"],
            {"type": "function", "function": {"name": tools.DECIDE}},
        )
        self.assertEqual(
            payload["tools"][0]["function"]["parameters"]["required"],
            ["reason", "decision"],
        )
        self.assertNotIn("response_format", payload)
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(tools.parse(choice, (tools.DECIDE,))[0]["decision"], "reject")

    def test_slow_body_respects_total_deadline_and_keeps_one_unsettled_attempt(self):
        import asyncio
        from pathlib import Path
        from tempfile import TemporaryDirectory

        import httpx

        from model_client.transport import A4_SCOPE_ENV, RETAIL_SCOPE, Ledger
        from reporting.semantic import _metered_choice

        class SlowStream(httpx.AsyncByteStream):
            chunks = 0
            closed = False

            async def __aiter__(self):
                for _ in range(100):
                    await asyncio.sleep(0.01)
                    self.chunks += 1
                    yield b" "

            async def aclose(self):
                self.closed = True

        body = SlowStream()
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, stream=body)
        )
        with (
            TemporaryDirectory() as folder,
            (
                patch.dict(
                    os.environ,
                    {
                        A4_SCOPE_ENV: RETAIL_SCOPE,
                        "DATAAGENT_P4_REPORT_DEEPSEEK": "1",
                        "DATAAGENT_A31_LEDGER": str(Path(folder) / "ledger.sqlite"),
                        "DEEPSEEK_API_KEY": "offline-placeholder",
                    },
                )
            ),
            patch("httpx.AsyncHTTPTransport", return_value=transport),
        ):
            os.environ.pop("DATAAGENT_P4_EVAL_LAST_ID", None)
            with self.assertRaisesRegex(ValueError, "workspace_deadline"):
                _metered_choice(
                    [{"role": "user", "content": "test"}],
                    True,
                    seconds=0.25,
                    tools=[tools.SHELL],
                )
            db = Ledger(os.environ["DATAAGENT_A31_LEDGER"], stage=RETAIL_SCOPE)
            (attempt,) = db.records()
            self.assertFalse(attempt["usage_known"])
            self.assertGreater(attempt["charged_microyuan"], 0)
            self.assertTrue(body.closed)
            self.assertGreater(body.chunks, 1)
            self.assertLess(body.chunks, 100)

    def test_writer_and_auditor_see_historical_quotes_in_context(self):
        from reporting.authored import AUDITOR, WRITER, materials
        from reporting.model_context import describe

        rows = [
            {
                "scope": "store",
                "kind": kind,
                "approval": status,
                "chosen": active,
                "quote": text,
                "location": {"page": 1},
            }
            for kind, status, active, text in [
                ("original", "observed", False, "原定 80"),
                ("amendment", "approved", True, "改为 50"),
                ("amendment", "rejected", False, "驳回 40"),
            ]
        ]
        info, files = materials(
            {
                "format": "docx",
                "plan": "复核",
                "evidence": {"value": "原定 70"},
                "requirements": {},
                "sources": {"approval_history": rows},
                "goal": "对照",
                "revision_note": None,
                "template_type": "blank_template",
                "feedback": None,
                "workflow_steps": [],
            },
            b"",
        )
        for prompt in (WRITER, AUDITOR):
            context = describe(info, prompt, True)
            for row in rows:
                self.assertIn(row["quote"], context)
        self.assertEqual(json.loads(files["sources.json"])["approval_history"], rows)
        self.assertEqual(files["analysis.txt"].decode(), "原定 70")

    def test_stalled_audit_closes_shell_without_forcing_approval(self):
        s = session()
        with (
            patch(
                "reporting.semantic._metered_choice",
                side_effect=[
                    *[reply({"command": "inspect"}) for _ in range(4)],
                    reply({"command": "more"}),
                    reply(
                        {"decision": "needs_review", "reason": "conflict"}, tools.DECIDE
                    ),
                ],
            ) as model,
            patch(
                "cleaning.workspace.execute",
                return_value=({"exit_code": 0, "stdout": "same"}, {}),
            ) as run,
        ):
            result, _ = s.ask({}, "reviewer", native=True, rounds=24)
        self.assertEqual(run.call_count, 4)
        self.assertEqual(result["decision"], "needs_review")
        for call in model.call_args_list[4:]:
            self.assertEqual(call.kwargs["tools"], [tools.VERDICT])
        self.assertIn("重复操作", model.call_args_list[2].args[0][-1]["content"])

    def test_new_dialog_needs_its_own_observations(self):
        s = session()
        decision = reply({"decision": "pass", "reason": "checked"}, tools.DECIDE)
        note = reply({"changes": "old -> new"}, tools.RECORD)
        with (
            patch(
                "reporting.semantic._metered_choice",
                side_effect=[
                    reply({"command": "diff"}),
                    decision,
                    note,
                    decision,
                    reply({"command": "check"}),
                    decision,
                ],
            ) as model,
            patch(
                "cleaning.workspace.execute",
                side_effect=[
                    ({"exit_code": 0, "stdout": "private diff"}, {}),
                    ({"exit_code": 0, "stdout": "data"}, {}),
                ],
            ) as run,
        ):
            written, _ = s.ask({"stage": "compare"}, "compare", native=True, rounds=2)
            self.assertEqual(written, {"changes": "old -> new"})
            result, _ = s.ask({}, "reviewer", native=True)
        self.assertEqual(model.call_args_list[0].kwargs["tools"], [tools.SHELL])
        self.assertEqual(model.call_args_list[1].kwargs["tools"], [tools.CHANGES])
        self.assertEqual(model.call_args_list[3].kwargs["tools"], [tools.SHELL])
        self.assertNotIn("private diff", str(model.call_args_list[3:]))
        self.assertEqual(
            [x["error"] for x in s.receipt()["corrections"]], ["invalid_tool"] * 2
        )
        self.assertEqual(run.call_count, 2)
        self.assertEqual(result["decision"], "pass")

    def test_only_successful_comparison_stdout_crosses_into_new_audit(self):
        from hashlib import sha256

        from reporting.authored import assess

        s = session()
        s.journal.reviewed_file = lambda n: {"candidate.docx": [b"old", b"new"][n]}
        s.journal.require_material = lambda *_: None
        packet = {
            "revision": 1,
            "context": {
                "artifact_sha256": sha256(b"new").hexdigest(),
                "template_b64": "QQ==",
                "material": {
                    "format": "docx", "goal": "check", "delivery": {"revision": 1},
                    "revision_note": None, "workflow_steps": [], "feedback": "earlier feedback",
                    "template_type": "blank", "plan": "plan", "sources": {},
                    "requirements": [], "evidence": {"value": "source text"},
                },
            },
        }
        decision = reply({"decision": "revise", "reason": "wrong row"}, tools.DECIDE)
        with (
            patch("reporting.semantic._metered_choice", side_effect=[
                reply({"command": "failed script"}),
                reply({"command": "private script"}),
                reply({"changes": "two rows"}, tools.RECORD),
                decision,
                reply({"command": "inspect current"}),
                decision,
            ]) as model,
            patch("cleaning.workspace.execute", side_effect=[
                ({"exit_code": 1, "stdout": "failed output"}, {}),
                ({"exit_code": 0, "stdout": "row evidence", "stderr": "hidden trace",
                  "truncated": True, "output_pages": {"stdout": {"file": "private.txt"}}},
                 {"private.txt": "QQ=="}),
                ({"exit_code": 0, "stdout": "confirmed"}, {}),
            ]) as cli,
        ):
            outcome = assess(s, packet)
        self.assertNotIn("earlier feedback", str(model.call_args_list[:3]))
        audit = str(model.call_args_list[3:])
        self.assertIn("earlier feedback", audit)
        self.assertIn("row evidence", audit)
        self.assertIn("已截断", audit)
        self.assertIn("two rows", audit)
        for private in ("failed output", "hidden trace", "private script", "private.txt"):
            self.assertNotIn(private, audit)
        self.assertEqual(model.call_args_list[3].kwargs["tools"], [tools.SHELL])
        self.assertEqual(cli.call_count, 3)
        self.assertEqual(cli.call_args.args[-1], {})
        raw = cli.call_args.args[-2]["observations.jsonl"]
        self.assertEqual(json.loads(raw), {"step": 2, "stdout": "row evidence", "truncated": True})
        proof = outcome["workspace"]["comparison"]
        self.assertEqual(proof["observations_sha256"], sha256(raw).hexdigest())
        self.assertNotIn("row evidence", str(outcome))
        self.assertEqual(outcome["result"]["decision"], "revise")

    def test_large_comparison_stays_mounted_without_evicting_audit_history(self):
        raw = json.dumps({"step": 1, "stdout": "evidence " * 5000, "truncated": False}).encode()
        with (
            patch("model_window.INPUT_BUDGET", 4000),
            patch("reporting.semantic._metered_choice", side_effect=[
                reply({"command": "inspect"}),
                reply({"decision": "needs_review", "reason": "missing data"}, tools.DECIDE),
            ]) as model,
            patch("cleaning.workspace.execute", return_value=({"exit_code": 0, "stdout": "fresh read"}, {})) as cli,
        ):
            session().ask({"stage": "report"}, "review", native=True,
                          files={"observations.jsonl": raw})
        self.assertEqual(cli.call_args.args[-2]["observations.jsonl"], raw)
        audit = str(model.call_args.args[0])
        self.assertNotIn("evidence evidence", audit)
        self.assertIn("observations.jsonl", audit)
        self.assertIn("fresh read", audit)

    def test_empty_comparison_cannot_reach_a_verdict(self):
        from time import monotonic

        from reporting.authored import _compare

        with self.assertRaises(tools.Correction):
            tools.parse(reply({"changes": " "}, tools.RECORD), (tools.RECORD,))
        with self.assertRaisesRegex(ValueError, "review_comparison_invalid"):
            _compare(
                session(),
                {"candidate.xlsx": b"b"},
                {"candidate.xlsx": b"a"},
                1,
                lambda *_: {"changes": "no evidence"},
                monotonic() + 20,
            )

    def test_strict_boundary(self):
        extra = reply({"command": "echo"})
        extra["message"]["tool_calls"] *= 2
        for item in (
            extra,
            reply({"command": "x"}, "host"),
            reply('{"command":"bad","command":"ok"}'),
            reply({"command": ["x"]}),
            reply({"command": "x", "extra": True}),
            reply({"command": "\x00"}),
            reply({"command": " "}),
            reply({"decision": "pass", "reason": ""}, tools.DECIDE),
        ):
            with self.assertRaises(tools.Correction):
                tools.parse(item, tools.TOOL_NAMES)

    def test_bounded_and_no_retry_on_uncertainty(self):
        for result, expected, count in [
            (reply("invalid"), "office_tool_corrections_exhausted", 3),
            ({"finish_reason": "length"}, "office_reply_incomplete", 1),
            (
                ValueError("office_provider_unavailable"),
                "office_provider_unavailable",
                1,
            ),
        ]:
            with (
                patch("reporting.semantic._metered_choice", side_effect=[result] * 4) as model,
                patch("cleaning.workspace.execute") as run,
                self.assertRaisesRegex(ValueError, expected),
            ):
                session().ask({}, "writer", target="report.docx", native=True)
            self.assertEqual(model.call_count, count)
            run.assert_not_called()

    @skipUnless(os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "needs AIO")
    def test_real_shell(self):
        s = session(os.environ["DATAAGENT_TEST_CLI_IMAGE"])
        with patch(
            "reporting.semantic._metered_choice",
            side_effect=[
                reply({"command": "cat /inputs/plan.md > draft"}),
                reply({"command": "cp draft report.txt"}, cid="call_1"),
            ],
        ):
            _, work = s.ask(
                {}, "writer", target="report.txt", native=True, files={"plan.md": b"A"}
            )
        self.assertEqual(work["report.txt"], "QQ==")
