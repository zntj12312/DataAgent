"""Offline contracts for author CLI -> Markdown review -> execution -> direct submission."""

import base64
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Box
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from analysis import agent_tools as tools
from analysis import compound
from analysis.agent_journal import Journal, _has_submitted_outputs
from analysis.plan_review import review_once
from analysis.tests.test_intent import Reviewer, snapshot

MD = "# 门店分析\n按 shop 查看门店净额（元）及各店净额占比（%），按净额合计作分母。分母为零须澄清。\n"
PASS = {"decision": "pass", "issues": []}
CODE = """import json
from decimal import Decimal
xs = [r["values"] for r in INPUT["views"]["stores"]["rows"]]
s = sum(Decimal(x["net"]) for x in xs)
rows = [{"shop":x["shop"],"net":x["net"],"share":str(Decimal(x["net"])/s*100)} for x in xs]
print(json.dumps({"results":{"store."+k:{"definition":"门店净额" if k=="net" else "该店净额占总额百分比",
"unit":"元" if k=="net" else "%","inputs":["net"],"value":[{"groups":{"shop":r["shop"]},"value":r[k]} for r in rows]}
for k in ("net","share")}}))
"""


class MarkdownTest(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = snapshot()
        self.s["analysis_goal"] = "统计各门店净额及其占比"
        self.j = Journal(Path(tmp.name) / "test.db")
        self.j.prepare(self.s)
        self.r = Box(context={}, state={}, tool_call_id="author")
        self.run = uuid4()
        self.j.model_start(str(self.run), "first", 1)
        self.j.model_finish(str(self.run), "first", 1)
        self.enterContext(
            patch.object(tools, "_open_run", return_value=(self.j, self.run))
        )
        self.enterContext(
            patch.dict(
                os.environ,
                DATAAGENT_P3_DEEPSEEK="1",
                DATAAGENT_WORKSPACE_CLI="1",
                DATAAGENT_P3_EXECUTOR_ENABLED="1",
                DATAAGENT_P3_EXECUTOR_IMAGE=os.getenv(
                    "DATAAGENT_TEST_CLI_IMAGE", "sha256:" + "1" * 64
                ),
            )
        )

    def put(self, raw):
        with self.j.transaction() as (_, state):
            state["workspace"] = {
                "files": {"analysis_plan.md": base64.b64encode(raw).decode()},
                "receipts": {},
            }

    async def submit(self):
        return await tools._submit_plan(self.r, file="analysis_plan.md")

    async def review(self, *answers):
        model = Reviewer(*answers)
        result = await review_once(self.j, str(self.run), model)
        return result, model

    async def test_snapshot_revise_and_latest_only(self):
        self.assertEqual((await self.submit())["status"], "analysis_markdown_missing")
        self.assertNotEqual(
            (await tools._submit_plan(self.r, file="../analysis_plan.md"))["status"],
            "ok",
        )
        for raw in (b"\xff", b"\x00", b" ", b"x" * 65537):
            self.put(raw)
            self.assertEqual(
                (await self.submit())["status"], "analysis_markdown_invalid"
            )
        text = "A free form paragraph { not JSON }"
        self.put(text.encode())
        first = await self.submit()
        self.assertEqual(first, await self.submit())
        self.put(MD.encode())
        verdict, model = await self.review(
            {
                "decision": "revise",
                "issues": [
                    {
                        "target": "coverage",
                        "evidence": "proposal",
                        "reason": "missing net",
                        "action": "add net",
                    }
                ],
            }
        )
        self.assertEqual(verdict["decision"], "revise")
        self.assertEqual(model.inputs[0]["proposal"]["analysis_plan.md"], text)
        self.assertEqual(len(model.inputs), 1)
        with self.j.transaction(read_only=True) as (snap, state):
            self.assertFalse(
                _has_submitted_outputs(snap, state["plans"], [], state["attempts"])
            )
        second = await self.submit()
        self.assertEqual(second["data"]["revision"], 2)
        ok, model = await self.review(PASS)
        self.assertEqual(ok["decision"], "pass", ok)
        self.assertEqual(model.inputs[0]["proposal"]["analysis_plan.md"], MD)
        self.assertNotIn("outputs", model.inputs[0]["proposal"])
        self.assertEqual(len(model.inputs), 1)
        self.assertEqual(await review_once(self.j, str(self.run), model), ok)
        self.put((MD + "新版本").encode())
        await self.submit()
        self.assertNotEqual(
            (await tools._stage(UUID(ok["plan_version_id"]), CODE, self.r))["status"],
            "ok",
        )
        self.put(text.encode())
        self.assertEqual((await self.submit())["status"], "analysis_plan_superseded")

    def test_row_alignment_and_unknown_field(self):
        tables = [{"id":"store","by":["shop"],"columns":["net","share"]}]
        a = {"shop": "甲", "net": "4", "share": "66"}
        out = compound.flatten({"store": [a]}, tables)
        self.assertEqual(out["store.net"][0]["groups"], out["store.share"][0]["groups"])
        for rows in (
            [],
            [a, a],
            [{"shop": "x", "net": "5"}],
            [a | {"net": "NaN"}],
            [a | {"extra": "2"}],
        ):
            with self.assertRaises(ValueError):
                compound.flatten({"store": rows}, tables)
        with self.assertRaises(ValueError):
            from analysis import executed
            executed.unpack({"results":{"n":{"definition":"核查","inputs":["secret"],"value":"1"}}},
                            self.s | {"plan":{"intent":MD}})
        with self.assertRaises(ValueError):
            json.loads('{"a":1,"a":2}', object_pairs_hook=compound.unique_object)

    async def test_model_boundary_exposes_file_then_direct_execution(self):
        from langchain_core.messages import AIMessage, ToolMessage

        from analysis import agent_boundary as boundary
        from analysis.agent_contracts import ASSISTANT, CONTEXT, PROPOSE, SUBMIT

        request = Box(
            runtime=Box(context={"agent_name": ASSISTANT}), model=Reviewer(PASS)
        )

        request.override = lambda **kw: vars(request).update(kw) or request

        async def handler(req):
            schemas = {
                t.name: t.tool_call_schema.model_json_schema() for t in req.tools
            }
            self.assertEqual(set(schemas["workspace_shell"]["properties"]), {"command"})
            data = json.loads(req.messages[-1].content)
            if req.messages[-1].name == CONTEXT:
                self.assertEqual(set(schemas[PROPOSE]["properties"]), {"file"})
                self.assertNotIn(SUBMIT, schemas)
                self.assertEqual(
                    data["workflow_progress"]["next"], tools.workspace.NAME
                )
            else:
                self.assertIn(SUBMIT, schemas)
                self.assertEqual(data["data"]["markdown"], MD)
                self.assertNotIn(PROPOSE, schemas)
                self.assertNotIn("result_tables", data["data"])
                self.assertNotIn("batches", data["data"])
                self.assertEqual(data["task_state"]["next"], "execute_markdown")
                self.assertNotIn("audit_checks", data["data"])
            return Box(result=[AIMessage(content="ok")])

        with (
            patch.object(boundary, "_authorized_model", return_value=True),
            patch.object(
                boundary, "identity", return_value=("owner", uuid4(), self.run)
            ),
            patch.object(boundary, "for_thread", return_value=self.j),
        ):
            for kind in (CONTEXT, PROPOSE):
                packet = {"status": "ok", "data": {"schema": self.s["schema"]}}
                if kind == PROPOSE:
                    self.put(MD.encode())
                    packet = await self.submit()
                request.messages = [
                    ToolMessage(
                        content=json.dumps(packet), name=kind, tool_call_id=kind
                    )
                ]
                request.state = {"messages": request.messages}
                request.tools = [
                    tools.propose_analysis_plan,
                    tools.workspace_shell,
                    tools.submit_analysis_claim,
                ]
                reply = await boundary.AnalysisBoundary().awrap_model_call(
                    request, handler
                )
                self.assertEqual(reply.result[0].content, "ok", reply)

    async def test_filename_not_mistaken_for_repeated_call(self):
        from deerflow.agents.middlewares.loop_detection_middleware import (
            _hash_tool_calls,
        )
        from langchain_core.messages import AIMessage

        from analysis.agent_boundary import _bind_submission, _compact_model_call
        from analysis.agent_contracts import PROPOSE

        def call(raw):
            self.put(raw)
            args = {"file": "analysis_plan.md"}
            result = Box(
                result=[
                    AIMessage(
                        content="",
                        tool_calls=[{"name": PROPOSE, "id": "c", "args": args}],
                    )
                ]
            )
            with self.j.transaction(read_only=True) as (_, state):
                _bind_submission(result, state)
            msg = result.result[0]
            compact = _compact_model_call(msg, 0, {PROPOSE: 0}, {}, set(), 0, set())
            self.assertEqual(compact.tool_calls[0]["args"], args)
            return msg.tool_calls

        first = call(MD.encode())
        second = call((MD + "更新").encode())
        self.assertNotEqual(_hash_tool_calls(first), _hash_tool_calls(second))
        self.assertEqual(
            _hash_tool_calls(second), _hash_tool_calls(call((MD + "更新").encode()))
        )
        stale = await tools._submit_plan(self.r, **first[0]["args"])
        self.assertEqual(stale["status"], "analysis_markdown_changed")
        self.assertEqual(
            (await tools._submit_plan(self.r, **second[0]["args"]))["status"], "ok"
        )

    async def test_fix_invalid_review_citation_once(self):
        self.put(MD.encode())
        await self.submit()
        issue = {
            "target": "coverage",
            "reason": "需核算分母",
            "action": "补充定义",
            "evidence": "unknown",
        }
        bad = {"decision": "revise", "issues": [issue]}
        corrected = {"decision": "revise", "issues": [issue | {"evidence": "proposal"}]}
        verdict, model = await self.review(bad, corrected)
        self.assertEqual(verdict["decision"], "revise")
        self.assertIn("proposal", model.inputs[1]["evidence_ids"])
        self.assertEqual(
            model.inputs[1]["protocol_feedback"]["error"], "invalid_review_reference"
        )
        self.assertEqual(verdict["issues"], corrected["issues"])
        self.assertNotIn("unknown", str(verdict))
        self.assertFalse(self.j.export(str(self.run), successful=True)["complete"])

    async def test_correction_cannot_turn_a_rejection_into_pass(self):
        self.put(MD.encode())
        await self.submit()
        verdict, model = await self.review({"decision": "revise", "issues": [{}]}, PASS)
        self.assertEqual(len(model.inputs), 2)
        self.assertEqual(verdict["decision"], "needs_review")
        self.assertEqual(verdict["error_code"], "review_decision_changed")
        self.assertFalse(self.j.export(str(self.run), successful=True)["plans"])

    async def test_transport_failure_not_reissued(self):
        self.put(MD.encode())
        await self.submit()
        verdict, model = await self.review()
        self.assertEqual(len(model.inputs), 1)
        self.assertEqual(verdict["decision"], "needs_review")
        self.assertEqual(verdict["error_code"], "review_transport_failed")

    @skipUnless(os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "requires AIO")
    async def test_derived_key_and_source_binding(self):
        self.put("按核查项统计门店数和正净额门店数，使用派生标签 check。".encode())
        await self.submit()
        verdict, _ = await self.review(PASS)
        version = UUID(verdict["plan_version_id"])
        code = """import json
rows = INPUT["views"]["stores"]["rows"]
out = [{"groups":{"check":"全部"},"value":len(rows)},
       {"groups":{"check":"正净额"},"value":sum(float(r["values"]["net"])>0 for r in rows)}]
print(json.dumps({"results":{"quality":{"inputs":["net"],"definition":"按核查项（全部、正净额）计门店数","unit":"家","value":out}}}))
"""
        stage = await tools._stage(version, code, self.r)
        done = await tools._execute(version, UUID(stage["data"]["code_ref"]), self.r)
        self.assertEqual(done["status"], "ok")
        sub = await tools._submit_request(version, self.r, UUID(done["data"]["attempt_id"]))
        self.assertEqual(sub["data"]["submissions"][0]["data"]["receipt"]["status"], "submitted")
        bundle = self.j.export(str(self.run), successful=True)
        self.assertTrue(bundle["complete"])
        self.assertEqual(bundle["claims"][-1]["claim"]["group_by"], ["check"])
        if folder := os.getenv("TEST_MD_EVIDENCE"):
            with (Path(folder) / "derived.json").open("x", encoding="utf8") as f:
                json.dump({"packet": self.s, "bundle": bundle}, f)

    async def test_review_alone_never_certifies_outputs(self):
        self.put(MD.encode())
        await self.submit()
        verdict, model = await self.review(PASS)
        self.assertEqual(verdict["decision"], "pass")
        self.assertEqual(len(model.inputs), 1)
        bundle = self.j.export(str(self.run), successful=True)
        self.assertFalse(bundle["complete"])
        self.assertNotIn("result_tables", bundle["plans"][0]["definition"])

    @skipUnless(os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "requires AIO")
    async def test_real_workspace_and_submitted_columns(self):
        reply = await tools._shell(
            "cat > analysis_plan.md <<'MD'\n" + MD + "MD\necho private > private.txt",
            self.r,
        )
        self.assertEqual(reply["status"], "ok", reply)
        self.assertEqual((await self.submit())["data"]["revision"], 1)
        verdict, model = await self.review(
            {
                "command": "test ! -f private.txt && ! echo bad >> /inputs/analysis_plan.md && cat /inputs/analysis_plan.md"
            },
            PASS,
        )
        self.assertEqual(verdict["decision"], "pass", verdict)
        self.assertEqual(
            model.inputs[1]["audit_checks"][0]["observation"]["stdout"], MD
        )
        version = UUID(verdict["plan_version_id"])
        stage = await tools._stage(version, CODE, self.r)
        self.assertEqual(stage["status"], "ok", stage)
        done = await tools._execute(version, UUID(stage["data"]["code_ref"]), self.r)
        self.assertEqual(done["status"], "ok", done)
        result = await tools._submit_request(version, self.r, UUID(done["data"]["attempt_id"]))
        checks = {x["metric_id"]: x["data"]["receipt"]["status"] for x in result["data"]["submissions"]}
        self.assertEqual(checks, {"store.net": "submitted", "store.share": "submitted"})
        with self.j.transaction(read_only=True) as (snap, state):
            rows = list(state["claims"].values())
            self.assertTrue(_has_submitted_outputs(snap, state["plans"], rows, state["attempts"]))
            self.assertTrue(tools._done(state, state["plans"][-1], 0))
            rows[0]["attempt_id"] = str(uuid4())
            self.assertFalse(_has_submitted_outputs(snap, state["plans"], rows, state["attempts"]))
        bundle = self.j.export(str(self.run), successful=True)
        self.assertTrue(bundle["complete"])
        if folder := os.getenv("TEST_MD_EVIDENCE"):
            with (Path(folder) / "tables.json").open("x", encoding="utf8") as f:
                json.dump({"packet": self.s, "bundle": bundle}, f)

    @skipUnless(
        os.getenv("DATAAGENT_TEST_CLI_IMAGE") and os.getenv("REPLAY_SOURCE"),
        "requires an immutable synthetic Chenghe snapshot and AIO",
    )
    async def test_chenghe_store_month_table(self):
        """Focused offline check, independent of the real model's release decision."""
        import sqlite3
        from contextlib import closing

        path = Path(os.environ["REPLAY_SOURCE"])
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as db:
            snap = json.loads(db.execute("select snapshot from analysis").fetchone()[0])
        self.assertEqual(
            (len(snap["rows"]), len(snap["views"]["monthly"]["rows"])), (2885, 36)
        )
        goal = (
            "按门店和月份汇总净收入，对照审批生效目标，计算达成率，并列出全期净收入。"
        )
        snap["analysis_goal"] = goal
        snap["review_context"].update(original_goal=goal, purpose="task")
        snap.pop("report_requirements", None)
        self.j = Journal(self.j.path.with_name("monthly.db"))
        self.j.prepare(snap)
        self.j.model_start(str(self.run), "initial", 1)
        self.j.model_finish(str(self.run), "initial", 1)
        self.enterContext(
            patch.object(tools, "_open_run", return_value=(self.j, self.run))
        )
        md = "# 经营表现\n按 store、month 汇总 net（分），逐组对应 monthly 的 target（分），以实收除以正目标乘 100 得达成率。全期另列净收入合计。"
        result = await tools._shell(
            "cat > analysis_plan.md <<'END'\n" + md + "\nEND", self.r
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual((await self.submit())["status"], "ok")
        layout = {
            "tables": {
                "monthly": {
                    "by": ["store", "month"],
                    "columns": {
                        "net": {
                            "inputs": ["net"],
                            "definition": "按店月汇总明细净收入",
                            "unit": "分",
                        },
                        "target": {
                            "inputs": ["target"],
                            "definition": "按店月唯一有效目标",
                            "unit": "分",
                        },
                        "rate": {
                            "inputs": ["net", "target"],
                            "definition": "净收入合计除以同期正目标乘100",
                            "unit": "%",
                        },
                    },
                },
                "overall": {
                    "by": [],
                    "columns": {
                        "net": {
                            "inputs": ["net"],
                            "definition": "全部明细合计",
                            "unit": "分",
                        }
                    },
                },
            }
        }
        verdict, reviewer = await self.review(PASS)
        self.assertEqual(len(reviewer.inputs), 1)
        self.assertEqual(verdict["decision"], "pass", verdict)
        version = UUID(verdict["plan_version_id"])
        code = """import json
from decimal import Decimal
from collections import defaultdict
def key(v):return v["store"],v["month"]
net = defaultdict(int)
for r in INPUT["rows"]:
    v=r["values"]
    net[key(v)]+=int(v["net"])
monthly=INPUT["views"]["monthly"]["rows"]
targets={key(r["values"]):int(r["values"]["target"]) for r in monthly}
assert len(monthly)==len(targets) and net.keys()==targets.keys() and min(targets.values())>0
rows=[dict(store=s,month=m,net=str(v),target=str(targets[s,m]),rate=str(Decimal(v)/targets[s,m]*100)) for (s,m),v in sorted(net.items())]
print(json.dumps({"results":{**{"monthly."+k:spec | {"value":[{"groups":{"store":r["store"],"month":r["month"]},"value":r[k]} for r in rows]}
for k,spec in columns.items()},"overall.net":{"value":str(sum(net.values())),"inputs":["net"],"unit":"分","definition":"全部明细合计"}}}))
"""
        code = "columns=" + repr(layout["tables"]["monthly"]["columns"]) + "\n" + code
        stage = await tools._stage(version, code, self.r)
        done = await tools._execute(version, UUID(stage["data"]["code_ref"]), self.r)
        self.assertEqual(done["status"], "ok", done)
        result = await tools._submit_request(
            version, self.r, UUID(done["data"]["attempt_id"])
        )
        checks = {
            v["metric_id"]: v["data"]["receipt"]["status"]
            for v in result["data"]["submissions"]
        }
        self.assertEqual(
            checks,
            {
                k: "submitted"
                for k in (
                    "monthly.net",
                    "monthly.target",
                    "monthly.rate",
                    "overall.net",
                )
            },
        )
        bundle = self.j.export(str(self.run), successful=True)
        self.assertTrue(bundle["complete"])
        values = done["data"]["candidate"]["results"]
        self.assertEqual(values["overall.net"], "13570100")
        for key in ("monthly.net", "monthly.target", "monthly.rate"):
            self.assertEqual(len(values[key]), 36)
        self.assertEqual(
            next(
                row["value"]
                for row in values["monthly.target"]
                if row["groups"] == {"store": "S04", "month": "2026-04"}
            ),
            "225000",
        )
        if folder := os.getenv("TEST_MD_EVIDENCE"):
            with (Path(folder) / "monthly-offline.json").open(
                "x", encoding="utf-8"
            ) as out:
                json.dump(
                    {
                        "mode": "scripted-offline",
                        "definition": bundle["plans"][-1]["definition"],
                        "results": values,
                        "checks": checks,
                    },
                    out,
                    ensure_ascii=False,
                )
