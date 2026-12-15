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
