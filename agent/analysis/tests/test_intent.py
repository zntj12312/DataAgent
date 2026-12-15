"""Synthetic cross-grain review and submission. No provider calls."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from langchain_core.messages import AIMessage

from analysis import agent_tools as t
from analysis.agent_contracts import Preparation
from analysis.agent_journal import Journal
from analysis.intent import Intent, available, progress
from analysis.plan_review import review_ok, review_once
from analysis.tests.test_review import sample


def snapshot():
    s = sample()
    s["analysis_goal"] = "分别汇总明细和门店表并对账"
    s["review_context"] = {"purpose": "task", "targets": [], "definitions": {}}
    s["batch_policy"] = {"size": 8, "version": 2}
    s["budget"].update(seconds=240, executions=4, submissions=8)
    s["schema"]["fields"].append(
        {"field_id": "net", "data_type": "decimal", "unit": "元"}
    )
    for f in s["schema"]["fields"]:
        name = f["field_id"]
        f.update(
            display_name=name,
            description=name,
            semantic_definition=name,
            required=False,
        )
    s["views"] = {
        "stores": {
            "dimensions": ["shop"],
            "measures": ["net"],
            "grain": "门店",
            "rows": [
                {"id": str(uuid4()), "values": {"shop": "甲", "net": "4"}},
                {"id": str(uuid4()), "values": {"shop": "乙", "net": "2"}},
            ],
        }
    }
    return Preparation.model_validate(s).model_dump(mode="json", by_alias=True)


def proposal():
    return Intent.model_validate(
        {
            "intent": "两个来源分别汇总后相减，不直接连接明细",
            "outputs": {
                "delta": {
                    "definition": "门店实收总和减去明细金额总和，空值忽略",
                    "inputs": ["net", "amount"],
                    "unit": "元",
                }
            },
        }
    )


CODE = """import json
left = sum(int(x["values"]["net"]) for x in INPUT["views"]["stores"]["rows"])
right = sum(int(x["values"]["amount"] or 0) for x in INPUT["rows"])
print(json.dumps({"results":{"delta":str(left-right)}}))
"""


class Reviewer:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.inputs = []

    async def ainvoke(self, messages, **kwargs):
        self.inputs.append(json.loads(messages[1].content))
        return AIMessage(content=json.dumps(next(self.answers)))


class Autonomous(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.j = Journal(Path(tmp.name) / "journal.db")
        self.s = snapshot()
        self.j.prepare(self.s)
        self.run = uuid4()
        self.r = SimpleNamespace(context={}, state={})
        self.j.model_start(str(self.run), "first", 1)
        self.j.model_finish(str(self.run), "first", 1)
        self.enterContext(patch.object(t, "_open_run", return_value=(self.j, self.run)))
        self.enterContext(
            patch.dict(
                os.environ,
                DATAAGENT_WORKSPACE_CLI="1",
                DATAAGENT_P3_EXECUTOR_ENABLED="1",
                DATAAGENT_P3_EXECUTOR_IMAGE=os.getenv(
                    "DATAAGENT_TEST_CLI_IMAGE", "sha256:" + "1" * 64
                ),
            )
        )

    def test_scope_and_schema(self):
        schema = t.propose_analysis_plan.model_copy(
            update={"args_schema": t.IntentArgs}
        ).tool_call_schema
        self.assertNotIn("metric_definitions", str(schema.model_json_schema()))
        self.assertTrue(available(self.s))
        self.s["scope"]["filters"] = [{"field": "shop", "op": "eq", "value": "甲"}]
        self.assertFalse(available(self.s))

    def test_status_needs_current_attempt_and_distinct_subtasks(self):
        verdict = {"decision": "pass", "plan_version_id": "new"}
        state = {
            "plans": [
                {
                    "plan_version_id": "new",
                    "definition": {"metric_batches": [["total", "by_month"]]},
                }
            ],
            "attempts": {
                "a": {
                    "plan_version_id": "new",
                    "attempt_id": "a",
                    "sequence": 3,
                    "status": "succeeded",
                }
            },
            "claims": {},
        }
        for i, (version, mid) in enumerate([("old", "by_month"), ("new", "total")]):
            state["claims"][str(i)] = {
                "attempt_id": "a",
                "plan_version_id": version,
                "claim": {"metric_id": mid},
                "sequence": i,
                "receipt": {"status": "submitted"},
            }
        current = progress(state, verdict)
        self.assertEqual(current["submitted"], ["total"])
        self.assertEqual(
            current["pending"][0]["outputs"], {"by_month": "awaiting_submission"}
        )
        state["attempts"]["b"] = dict(
            state["attempts"]["a"], sequence=4, attempt_id="b"
        )
        self.assertEqual(progress(state, verdict)["submitted"], [])

    async def test_multiple_batches_use_one_plan_review(self):
        self.s["batch_policy"]["size"] = 1
        with self.j.transaction() as (snap, state):
            snap["batch_policy"]["size"] = 1
        p = proposal()
        p.outputs["by_store"] = p.outputs["delta"].model_copy(
            update={"group_by": ["shop"]}
        )
        await t._propose(p, self.r)
        model = Reviewer({"decision": "pass", "issues": []})
        first = await review_once(self.j, str(self.run), model)
        self.assertEqual(first, await review_once(self.j, str(self.run), model))
        self.assertEqual(len(model.inputs), 1)
        with self.j.transaction(read_only=True) as (_, state):
            self.assertEqual(len(state["plans"][-1]["definition"]["metric_batches"]), 2)

    async def test_unbound_and_stale(self):
        p = proposal()
        p.outputs["delta"].inputs.append("outside")
        self.assertEqual(
            (await t._propose(p, self.r))["status"], "analysis_plan_scope_mismatch"
        )
        p = await t._propose(proposal(), self.r)
        ver = UUID(p["data"]["plan_version_id"])
        self.assertEqual(
            (await t._stage(ver, CODE, self.r))["status"], "analysis_review_required"
        )
        reviewer = Reviewer(
            {
                "decision": "revise",
                "issues": [
                    {
                        "target": "delta",
                        "reason": "范围不清",
                        "action": "明确期间",
                        "evidence": "goal",
                    }
                ],
            }
        )
        verdict = await review_once(self.j, str(self.run), reviewer)
        self.assertEqual(verdict["decision"], "revise")
        self.assertFalse(review_ok(self.s, p["data"] | {"review": verdict}))
        self.assertEqual(
            (await t._propose(proposal(), self.r))["status"], "analysis_no_progress"
        )

    async def test_boundary_exposes_only_planner_state(self):
        from langchain_core.messages import ToolMessage

        from analysis import agent_boundary as boundary
        from analysis.agent_contracts import ASSISTANT, PROPOSE, SUBMIT

        model = Reviewer({"decision": "pass", "issues": []})
        plan = await t._propose(proposal(), self.r)
        receipt = ToolMessage(content=json.dumps(plan), name=PROPOSE, tool_call_id="p")
        # A model's Runtime has context only. The graph state belongs to ModelRequest.
        agent = SimpleNamespace(context={"agent_name": ASSISTANT})
        request = SimpleNamespace(
            runtime=agent,
            model=model,
            messages=[receipt],
            state={"messages": [receipt]},
            tools=[t.propose_analysis_plan, t.submit_analysis_claim],
        )

        def override(**kw):
            request.__dict__.update(kw)
            return request

        request.override = override

        async def handler(req):
            self.assertIn("business approach", req.system_message.content)
            self.assertNotIn("Never join across grains", req.system_message.content)
            schemas = {
                tool.name: tool.tool_call_schema.model_json_schema()
                for tool in req.tools
            }
            self.assertNotIn("metric_definitions", str(schemas[PROPOSE]))
            self.assertNotIn("claim", schemas[SUBMIT]["properties"])
            projected = json.loads(req.messages[-1].content)
            self.assertEqual(
                projected["task_state"]["pending"][0]["outputs"], {"delta": "planned"}
            )
            self.assertNotIn("metric_definitions", projected["data"]["definition"])
            self.assertNotIn("calculate(data)", req.messages[-1].content)
            return SimpleNamespace(result=[AIMessage(content="ok")])

        with (
            patch.dict(os.environ, DATAAGENT_P3_DEEPSEEK="1"),
            patch.object(boundary, "_authorized_model", return_value=True),
            patch.object(
                boundary, "identity", return_value=("owner", uuid4(), self.run)
            ),
            patch.object(boundary, "for_thread", return_value=self.j),
        ):
            for carrier in (request.state, agent.context):
                key = "sandbox" if carrier is request.state else "sandbox_id"
                carrier[key] = {"sandbox_id": "outer"} if key == "sandbox" else "outer"
                blocked = await boundary.AnalysisBoundary().awrap_model_call(request, None)
                self.assertEqual(
                    blocked.result[0].additional_kwargs["a3_budget_reason"],
                    "analysis_outer_sandbox_held",
                )
                del carrier[key]
            result = await boundary.AnalysisBoundary().awrap_model_call(
                request, handler
            )
        self.assertEqual(result.result[0].content, "ok")

    async def test_only_cited_aggregate_goes_to_author(self):
        from analysis.review_workspace import summary

        self.assertFalse(summary({"exit_code": 0, "stdout": '{"a":"raw row"}'}))
        self.assertFalse(summary({"exit_code": 0, "stdout": '{"a":NaN}'}))
        await t._propose(proposal(), self.r)
        reviewer = Reviewer(
            {"command": "private command"},
            {
                "decision": "revise",
                "issues": [
                    {
                        "target": "delta",
                        "reason": "两侧粒度不同",
                        "action": "先各自汇总",
                        "evidence": "audit_0",
                    }
                ],
            },
        )
        with patch.object(
            t.workspace,
            "execute",
            return_value=(
                {
                    "exit_code": 0,
                    "stdout": '{"lines":4,"stores":2}',
                    "stderr": "private",
                },
                {},
            ),
        ):
            verdict = await review_once(self.j, str(self.run), reviewer)
        self.assertEqual(verdict["checks"][0]["diagnostic"], {"lines": 4, "stores": 2})
        self.assertNotIn("private", str(verdict))

    async def test_audit_retry_cannot_approve(self):
        await t._propose(proposal(), self.r)
        cmd = {"command": "pwd"}
        reviewer = Reviewer(cmd, cmd)
        with patch.object(
            t.workspace, "execute", return_value=({"exit_code": 0, "stdout": "ok"}, {})
        ) as cli:
            verdict = await review_once(self.j, str(self.run), reviewer)
            self.assertEqual(verdict["decision"], "needs_review")
            self.assertEqual(cli.call_count, 1)

    @skipUnless(os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "requires isolated AIO")
    async def test_real_cli_review_and_cross_grain(self):
        version = UUID(
            (await t._propose(proposal(), self.r))["data"]["plan_version_id"]
        )
        reviewer = Reviewer(
            {
                "command": 'python3 -c \'import json;d=json.load(open("/inputs/data.json"));print(len(d["rows"]),len(d["views"]["stores"]["rows"]))\''
            },
            {"decision": "pass", "issues": []},
        )
        verdict = await review_once(self.j, str(self.run), reviewer)
        self.assertEqual(verdict["decision"], "pass", verdict)
        self.assertIn("4 2", str(reviewer.inputs[1]["audit_checks"]))
        self.assertNotIn(self.s["rows"][0]["id"], str(reviewer.inputs))
        self.assertEqual(verdict, await review_once(self.j, str(self.run), reviewer))
        self.assertEqual(len(reviewer.inputs), 2)
        stage = await t._stage(version, CODE, self.r)
        done = await t._execute(version, UUID(stage["data"]["code_ref"]), self.r)
        aid = UUID(done["data"]["attempt_id"])
        result = await t._submit_request(
            version, self.r, aid, findings={"delta": "仅限总额对账"}
        )
        item = result["data"]["submissions"][0]["data"]["receipt"]
        self.assertEqual(item["status"], "submitted", item)
        self.assertEqual(
            result,
            await t._submit_request(
                version, self.r, aid, findings={"delta": "仅限总额对账"}
            ),
        )
        changed = await t._submit_request(
            version, self.r, aid, findings={"delta": "新判断"}
        )
        self.assertEqual(
            changed["data"]["submissions"][0]["status"],
            "analysis_claim_already_recorded",
        )
        out = self.j.export(str(self.run), successful=True)
        self.assertTrue(out["complete"])
        self.assertNotIn("audit_log", out)
        self.assertEqual(out["claims"][-1]["claim"]["value"], "0")
        if folder := os.getenv("TEST_INTENT_EVIDENCE"):
            file = Path(folder) / "intent.json"
            with file.open("x", encoding="utf-8") as fp:
                json.dump({"packet": self.s, "bundle": out}, fp)

    @skipUnless(
        os.getenv("REPLAY_SOURCE") and os.getenv("DATAAGENT_TEST_CLI_IMAGE"),
        "requires synthetic P7 snapshot",
    )
    async def test_chenghe_aggregate_then_reconcile(self):
        import sqlite3
        from contextlib import closing

        path = Path(os.environ["REPLAY_SOURCE"])
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as db:
            snap = json.loads(db.execute("SELECT snapshot FROM analysis").fetchone()[0])
        self.assertEqual(
            (len(snap["rows"]), len(snap["views"]["monthly"]["rows"])), (2885, 36)
        )
        self.assertTrue(available(snap))
        # A focused synthetic request. No evaluation files or previous answers in the agent input.
        snap["analysis_goal"] = (
            "按门店和月份分别核对账务汇总净收入与明细净收入，计算差额，并核对全期净收入。"
        )
        snap["review_context"].update(
            original_goal=snap["analysis_goal"], purpose="task"
        )
        snap.pop("report_requirements", None)
        journal = Journal(self.j.path.with_name("retail.sqlite3"))
        journal.prepare(snap)
        run = uuid4()
        journal.model_start(str(run), "first", 1)
        journal.model_finish(str(run), "first", 1)
        p = Intent.model_validate(
            {
                "intent": "独立分组求和后以门店及月份为键对账，核对键集合",
                "outputs": {
                    "delta": {
                        "inputs": ["month_net", "net"],
                        "group_by": ["store", "month"],
                        "definition": "各门店月收入减去同一门店同月明细净收入之和",
                        "unit": "分",
                    },
                    "total": {
                        "inputs": ["net"],
                        "definition": "明细收入全期求和",
                        "unit": "分",
                    },
                },
            }
        )
        cmd = """python3 - <<'PY'
import json
d=json.load(open('/inputs/data.json'))
print(len(d['rows']),len(d['views']['monthly']['rows']))
PY"""
        code = """import json
from collections import defaultdict
detail=defaultdict(int)
def key(v):return v['store'],v['month']
for r in INPUT['rows']:
    v=r['values']
    detail[key(v)]+=int(v['net'])
monthly={key(r['values']):int(r['values']['month_net']) for r in INPUT['views']['monthly']['rows']}
assert detail.keys()==monthly.keys()
groups=[{'groups':{'store':k[0],'month':k[1]},'period':None,'value':str(monthly[k]-v)} for k,v in detail.items()]
print(json.dumps({'results':{'total':str(sum(detail.values())),'delta':groups}}))
"""
        with patch.object(t, "_open_run", return_value=(journal, run)):
            proposed = await t._propose(p, self.r)
            version = UUID(proposed["data"]["plan_version_id"])
            model = Reviewer(
                {"command": cmd}, {"decision": "pass", "issues": []}
            )
            verdict = await review_once(journal, str(run), model)
            self.assertEqual(verdict["decision"], "pass")
            self.assertIn("2885 36", str(model.inputs[1]["audit_checks"]))
            self.assertNotIn("metric_definitions", model.inputs[0]["proposal"])
            stage = await t._stage(version, code, self.r)
            done = await t._execute(version, UUID(stage["data"]["code_ref"]), self.r)
            self.assertEqual(done["status"], "ok")
            result = await t._submit_request(
                version, self.r, UUID(done["data"]["attempt_id"])
            )
            self.assertEqual(
                result["data"]["pending_batches"], [], result["data"]["coverage"]
            )
        with journal.transaction(read_only=True) as (_, state):
            self.assertEqual(progress(state, verdict)["phase"], "outputs_submitted")
            self.assertTrue(
                all(op["finished_at"] for op in state["operations"].values())
            )
        out = journal.export(str(run), successful=True)
        self.assertTrue(out["complete"])
        values = done["data"]["candidate"]["results"]
        self.assertEqual(values["total"], "13570100")
        self.assertEqual(len(values["delta"]), 36)
        self.assertEqual({v["value"] for v in values["delta"]}, {"0"})
