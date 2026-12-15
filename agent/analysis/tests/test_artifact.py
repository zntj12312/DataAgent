"""Synthetic CLI transport, real sandbox and durable attempt receipts."""

import json
import os
from pathlib import Path
from uuid import UUID
from unittest import skipUnless

from analysis import agent_tools as tools
from analysis.plan_review import review_once
from analysis.tests import test_markdown as md


class ArtifactTest(md.IsolatedAsyncioTestCase):
    setUp = md.MarkdownTest.setUp
    put = md.MarkdownTest.put
    submit = md.MarkdownTest.submit
    review = md.MarkdownTest.review

    async def test_small_inputs_are_complete_authorized_and_optional(self):
        from analysis.context_board import inline_inputs
        from analysis.runner import workspace_input

        enriched = self.s | {"private": "not-in-input", "facts": {"outside": {"value": "hidden"}}}
        packet, = inline_inputs(enriched).values()
        self.assertEqual(packet, workspace_input(enriched))
        self.assertNotIn("private", packet)
        self.assertNotIn("outside", packet["facts"])
        self.assertNotIn("review_context", packet)
        larger = self.s | {"rows": self.s["rows"] * 1000}
        self.assertEqual(inline_inputs(larger), {})
        self.assertEqual(len(workspace_input(larger)["rows"]), len(larger["rows"]))
        self.assertNotEqual((await tools._submit_plan(self.r, markdown=md.MD))["status"], "ok")

    @skipUnless(os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "requires AIO")
    async def test_direct_submission_execution_and_terminal_receipt(self):
        from langchain_core.messages import ToolMessage
        from analysis import agent_boundary as boundary
        from analysis.agent_contracts import SUBMIT, ASSISTANT
        from analysis.tests.test_context_board import Native, decision

        self.s["review_context"]["result_protocol"] = "model-cli.v2"
        self.j = md.Journal(self.j.path.with_name("direct.db"))
        self.j.prepare(self.s)
        self.j.model_start(str(self.run), "start", 1)
        self.j.model_finish(str(self.run), "start", 1)
        self.enterContext(md.patch.object(tools, "_open_run", return_value=(self.j, self.run)))
        for invalid in ({"markdown": " "}, {"markdown": md.MD, "file": "analysis_plan.md"}):
            self.assertNotEqual((await tools._submit_plan(self.r, **invalid))["status"], "ok")
        proposal = await tools._submit_plan(self.r, markdown=md.MD)
        self.assertEqual(proposal, await self.submit())
        version = UUID(proposal["data"]["draft_id"])
        code = 'print(sum(int(r["values"]["net"]) for r in INPUT["views"]["stores"]["rows"]))'
        before = await tools._execute_request(version, self.r, source=code)
        self.assertNotEqual(before["status"], "ok")
        reviewer = Native(decision("approve_plan"))
        verdict = await review_once(self.j, str(self.run), reviewer)
        self.assertEqual(verdict["decision"], "pass")
        self.assertEqual(len(reviewer.calls), 1)
        self.assertIn("授权输入全量", reviewer.calls[0][1].content)
        self.assertIn("乙", reviewer.calls[0][1].content)
        invalid = await tools._execute_request(version, self.r, source=code, script="other.py")
        self.assertNotEqual(invalid["status"], "ok")
        done = await tools._execute_request(version, self.r, source=code)
        self.assertEqual(done["status"], "ok", done)
        self.assertEqual(done, await tools._execute_request(version, self.r, source=code))
        self.assertEqual(done["data"]["candidate"]["results"]["analysis"].strip(), "6")
        submission = await tools._submit_request(version, self.r, UUID(done["data"]["attempt_id"]))
        msg = ToolMessage(content=json.dumps(submission), name=SUBMIT, tool_call_id="submit")
        with self.j.transaction(read_only=True) as (snap, state):
            self.assertEqual(len(state["codes"]), 1)
            self.assertEqual(len(state["attempts"]), 1)
            self.assertEqual(state["usage"]["executions"], 1)
            self.assertTrue(boundary._submission_complete([msg], snap, state))
            self.assertFalse(boundary._submission_complete([msg], snap, state | {"claims": {}}))
            self.assertFalse(boundary._submission_complete([msg], snap, state | {"pending_parts": [{}]}))
            state["operations"]["pending"] = {"finished_at": None}
            self.assertFalse(boundary._submission_complete([msg], snap, state))
        request = md.Box(
            runtime=md.Box(context={"agent_name": ASSISTANT}), model=reviewer, messages=[msg], state={}
        )
        with (
            md.patch.object(boundary, "_authorized_model", return_value=True),
            md.patch.object(boundary, "identity", return_value=("owner", md.uuid4(), self.run)),
            md.patch.object(boundary, "for_thread", return_value=self.j),
        ):
            async def no_transport(_):
                self.fail("unexpected provider call after a committed submission")
            reply = await boundary.AnalysisBoundary().awrap_model_call(request, no_transport)
            self.assertFalse(reply.result[0].tool_calls)
        self.assertTrue(self.j.export(str(self.run), successful=True)["complete"])

    @skipUnless(os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "requires AIO")
    async def test_free_artifact(self):
        self.s["review_context"]["result_protocol"] = "model-cli.v2"
        self.j = md.Journal(self.j.path.with_name("new.db"))
        self.j.prepare(self.s)
        self.j.model_start(str(self.run), "start", 1)
        self.j.model_finish(str(self.run), "start", 1)
        self.enterContext(
            md.patch.object(tools, "_open_run", return_value=(self.j, self.run))
        )
        self.put(md.MD.encode())
        await self.submit()
        verdict, _ = await self.review(md.PASS)
        version = UUID(verdict["plan_version_id"])
        code = """import json
rows = INPUT["views"]["stores"]["rows"]
total = sum(int(row["values"]["net"]) for row in rows)
print(json.dumps({"checks":{"环比":None},"results":{"区间":"1~2月","销售合计":total}},ensure_ascii=False))
"""
        stage = await tools._stage(version, code, self.r)
        done = await tools._execute(version, UUID(stage["data"]["code_ref"]), self.r)
        self.assertEqual(done["status"], "ok", done)
        # Reopening an approved plan must not make another model call.
        self.assertEqual(await review_once(self.j, str(self.run), object()), verdict)
        attempt = UUID(done["data"]["attempt_id"])
        result = await tools._submit_request(version, self.r, attempt)
        self.assertEqual(result["data"]["submissions"][0]["data"]["receipt"]["status"], "submitted")
        self.assertEqual(await tools._submit_request(version, self.r, attempt), result)
        from analysis.context_board import timeline
        with self.j.transaction(read_only=True) as (snap, state):
            self.assertEqual(timeline(snap, state)[-1]["role"], "SUBMIT")
        bundle = self.j.export(str(self.run), successful=True)
        self.assertTrue(bundle["complete"])
        self.assertEqual(len(bundle["claims"]), 1)
        claim = bundle["claims"][0]
        self.assertEqual(json.loads(claim["claim"]["value"])["results"]["销售合计"], 6)
        self.assertEqual(claim["claim"]["value"], bundle["attempts"][0]["candidate"]["results"]["analysis"])
        self.assertEqual(claim["receipt"]["method"], "execution")
        if folder := os.getenv("TEST_MD_EVIDENCE"):
            with (Path(folder) / "artifact.json").open("x", encoding="utf8") as f:
                json.dump({"packet": self.s, "bundle": bundle}, f)
