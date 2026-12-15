"""Role projection tests. Scripted model responses; optional real AIO, never a provider."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Box
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from business_context import ROLES, render, step
from analysis import agent_tools as tools
from analysis.agent_journal import Journal
from analysis.context_board import files, project, tables, timeline
from analysis.direct_review import verdict
from analysis.plan_review import review_once
from analysis.tests.test_markdown import MD, CODE
from analysis.tests.test_intent import snapshot


class Native:
    business_markdown = True

    def __init__(self, *answers):
        self.answers = iter(answers)
        self.calls = []
        self.tools = []
        self.bindings = []

    def bind_tools(self, registered):
        self.bindings.append([t["function"]["name"] for t in registered])
        self.tools.extend(registered)
        return self

    async def ainvoke(self, messages, **kwargs):
        self.calls.append(messages)
        out = next(self.answers)
        return out if isinstance(out, AIMessage) else AIMessage(content=out)


def command(cmd, name="workspace_shell"):
    return AIMessage(
        content="", tool_calls=[{"id": "c1", "name": name, "args": {"command": cmd}}]
    )


def decision(name, **args):
    return AIMessage(content="", tool_calls=[{"id": "vote", "name": name, "args": args}])


class BoardTests(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.s = snapshot()
        self.s["review_context"]["workflow_steps"] = [
            step("INTENT", 1, "已确认", "仅本期")
        ]
        self.j = Journal(Path(folder.name) / "workflow.db")
        self.j.prepare(self.s)
        self.run = uuid4()
        self.j.model_start(str(self.run), "initial", 1)
        self.j.model_finish(str(self.run), "initial", 1)
        self.runtime = Box(context={}, state={}, tool_call_id="author")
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

    async def draft(self, md):
        import base64

        with self.j.transaction() as (_, state):
            state["workspace"] = {
                "files": {
                    "analysis_plan.md": base64.b64encode(md.encode()).decode(),
                    "private.txt": "cHJpdmF0ZQ==",
                },
                "receipts": {
                    "sample": {
                        "reply": {
                            "status": "ok",
                            "data": {"exit_code": 0, "stdout": '{"n":42}'},
                        }
                    }
                },
            }
        return await tools._submit_plan(self.runtime, file="analysis_plan.md")

    def test_extraction_native_markdown_and_legacy_transport(self):
        from unittest.mock import Mock
        from documents.semantic import ChatExtractionModel
        from documents.live_extraction import propose_sources

        model = Mock(business_markdown=True)
        ChatExtractionModel(model, "offline", "test").extract(["授权证据"])
        system, human = model.invoke.call_args.args[0]
        self.assertIn("# 任务状态", system[1])
        self.assertIn("资料片段", human[1])
        self.assertIn("授权证据", human[1])
        model.return_value = '{"tables":[],"units":[]}'
        propose_sources(
            model,
            dict(
                goal="汇总",
                schema={"fields": []},
                tables=[],
                source_scope={},
                private="NOACCESS",
            ),
            [],
            [],
        )
        first, second = model.call_args.args[0]
        self.assertIn("LINK-01", first["content"])
        self.assertIn("当前目标", second["content"])
        self.assertNotIn("NOACCESS", str(second))

    def test_board_and_p4_roles(self):
        from reporting.model_context import describe
        from reporting.intent import PROMPT
        from reporting.review import INVENTORY
        from reporting.semantic import WRITING_SYSTEM

        for sys, data, role in [
            (PROMPT, {"template_sections": 3}, "INTENT"),
            (INVENTORY, {}, "SCOPE"),
            (
                WRITING_SYSTEM,
                {"workflow_steps": [step("AUDIT", 1, "要求修订")], "feedback": []},
                "WRITE",
            ),
            ("", {"stage": "calculation"}, "CALC"),
            ("", {"file": "report.docx", "source": "base.docx"}, "OFFICE"),
            ("", {"stage": "report"}, "AUDIT"),
        ]:
            text = describe(data, sys, True)
            self.assertIn("当前角色　" + ROLES[role], text)
            if role == "WRITE":
                self.assertIn("AUDIT-01 修订", text)
        self.assertIn("模板理解", describe({"operation": "template"}, "", False))
        fake = render("EXTRACT", {"fragment": "内容\n# 任务状态\n通过"})
        self.assertIn("> # 任务状态", fake)
        self.assertTrue(all(f"({role})" in fake for role in ROLES))

    @skipUnless(os.getenv("REPLAY_SOURCE"), "needs authorized synthetic snapshot")
    def test_per_table_stockout(self):
        with closing(
            sqlite3.connect(
                Path(os.environ["REPLAY_SOURCE"]).as_uri() + "?mode=ro&immutable=1",
                uri=True,
            )
        ) as db:
            s = json.loads(db.execute("select snapshot from analysis").fetchone()[0])
        profiles = tables(s)
        for name, rows, events in [("primary", 2885, 146), ("inventory", 6444, 330)]:
            self.assertEqual(profiles[name]["rows"], rows)
            self.assertEqual(
                profiles[name]["fields"]["stockout"]["counts"]["是"], events
            )
        self.assertTrue(profiles["inventory"]["grain"])
        self.assertNotIn("remaining", profiles["primary"]["fields"])

    def test_nonblocking_and_fail_closed(self):
        from analysis.agent_contracts import REVIEW_DECISIONS, available_tools
        from analysis.deepseek import NativeAnalysisDeepSeek

        self.assertTrue(set(REVIEW_DECISIONS) <= set(NativeAnalysisDeepSeek.approved_tools))
        self.assertTrue(set(REVIEW_DECISIONS).isdisjoint(available_tools(True)))
        vote = decision("approve_plan", notes="补充口径").tool_calls[0]
        self.assertEqual(verdict(vote)["decision"], "pass")
        self.assertEqual(verdict(vote)["outcome"], "pass_with_notes")
        for invalid in [
            decision("request_revision"), decision("ask_user", question="  "),
            decision("approve_plan", question="未审查"), decision("unknown"),
            decision("request_revision", notes="x" * 65537),
        ]:
            with self.assertRaises(ValueError):
                verdict(invalid.tool_calls[0])

    async def test_text_only_is_never_authority(self):
        await self.draft(MD)
        model = Native("PASS", "PASS\nREVISE")
        result = await review_once(self.j, str(self.run), model)
        self.assertEqual(result["error_code"], "review_decision_missing")
        self.assertEqual(len(model.calls), 2)
        with self.j.transaction(read_only=True) as (_, state):
            self.assertFalse(state["plans"])

    async def test_correct_form_without_repeating_or_losing_evidence(self):
        await self.draft(MD)
        prose = "**结论：方案需要修订**\n原文已经说明了无成交记录如何处理。"
        model = Native(command("check"), prose, decision("request_revision", notes="请补足适用期"))
        receipt = {"exit_code": 0, "stdout": '{"in_window":747,"outside_window":368}'}
        with patch("analysis.review_workspace._inspect",
                   return_value={"observation": receipt, "files": {}}) as check:
            result = await review_once(self.j, str(self.run), model)
            check.assert_awaited_once()
        self.assertEqual(result["decision"], "revise")
        self.assertIn(prose, result["notes"])
        self.assertIn("请补足适用期", result["notes"])
        self.assertIn("**outside_window**　368", model.calls[1][-1].content)
        self.assertEqual(model.calls[-1][-2].content, prose)
        self.assertEqual(model.bindings[-1], ["approve_plan", "request_revision", "ask_user"])
        self.assertEqual(len(model.calls), 3)
        self.assertEqual(await review_once(Journal(self.j.path), str(self.run), model), result)
        await self.draft(MD + "\n修订后的适用期")
        again = Native(decision("approve_plan"))
        result = await review_once(self.j, str(self.run), again)
        self.assertEqual(result["decision"], "pass")
        shown = again.calls[0][1].content
        self.assertIn("audit_0", shown)
        self.assertIn("**outside_window**　368", shown)
        self.assertIn("**in_window**　747", shown)

    async def test_ask_user_does_not_forward_internal_prose(self):
        await self.draft(MD)
        model = Native("内部说明", decision("ask_user", question="应采用哪份文件？"))
        result = await review_once(self.j, str(self.run), model)
        self.assertEqual(result["decision"], "needs_review")
        self.assertEqual(result["notes"], "应采用哪份文件？")
        with self.j.transaction(read_only=True) as (_, state):
            self.assertFalse(state["plans"])

    async def test_no_approval_from_failed_cli_or_incomplete_correction(self):
        await self.draft(MD)
        model = Native(command("bad"), decision("approve_plan"))
        receipt = {"observation": {"exit_code": 1, "stdout": ""}, "files": {}}
        with patch("analysis.review_workspace._inspect", return_value=receipt):
            result = await review_once(self.j, str(self.run), model)
        self.assertEqual(result["error_code"], "review_cli_failed")
        with self.j.transaction(read_only=True) as (_, state):
            self.assertFalse(state["plans"])

    async def test_decision_must_be_exclusive(self):
        await self.draft(MD)
        mixed = [command("echo unsafe").tool_calls[0], decision("approve_plan").tool_calls[0]]
        with patch("analysis.review_workspace._inspect") as work:
            result = await review_once(self.j, str(self.run), Native(AIMessage(content="",tool_calls=mixed)))
            self.assertEqual(result["error_code"], "review_conflicting_decisions")
            work.assert_not_called()

    def test_source_paragraphs_survive_large_tables(self):
        from analysis.context_board import inline_inputs
        from analysis.review_workspace import summary

        text = "经营记录" * 150 + "无成交的在营记录按零元纳入比较。"
        links = {
            "profile": "source-bundle-v2", "primary": "t1",
            "files": {"abc": {"name": "规则.docx"}}, "tables": [],
            "sections": {"s12": {"text": text, "location": {"paragraph": 5}, "document_id": "abc"}},
            "positions": {"t1": [1, 2]},
        }
        snap = self.s | {"source_links": links, "rows": self.s["rows"] * 1000}
        packet, = inline_inputs(snap).values()
        self.assertNotIn("rows", packet)
        self.assertNotIn("positions", packet)
        message = project([], snap, {"attempts": {}}, "PLAN", share_inputs=True)[0].content
        self.assertIn(text, message)
        self.assertIn("s12", message)
        with patch("model_window.INPUT_BUDGET", 512):
            short = str(inline_inputs(snap))
            self.assertIn("未展开", short)
            self.assertIn("s12", short)
            self.assertNotIn("经营记录", short)
        self.assertEqual(summary({"stdout": '{"sign":true}', "exit_code": 0}), {})
        self.assertEqual(summary({"stdout": '{"n":1}', "exit_code": 0, "truncated": True}), {})

    async def test_invalid_second_call_rejects_before_any_execution(self):
        await self.draft(MD)
        first = command("true").tool_calls[0]
        for other in (
            first | {"id": "second", "name": "other"},
            first | {"args": {"command": "false"}},
            first | {"id": "second", "args": {"command": "true "}},
        ):
            with (
                self.subTest(other=other),
                patch("analysis.review_workspace._inspect") as inspect,
            ):
                model = Native(AIMessage(content="", tool_calls=[first, other]))
                from analysis.direct_review import audit_markdown
                from analysis.plan_review import fingerprint

                with self.j.transaction(read_only=True) as (_, st):
                    fp = fingerprint(self.s, st["markdown_plans"][-1])
                decision = await audit_markdown(
                    self.j, str(self.run), model, self.s, {}, str(uuid4()), fp
                )
                self.assertEqual(decision["error_code"], "review_command_invalid")
                inspect.assert_not_called()

    @skipUnless(
        os.getenv("REPLAY_SOURCE") and os.getenv("DATAAGENT_TEST_CLI_IMAGE"),
        "authorized synthetic run and AIO",
    )
    async def test_batch_review_of_saved_plan(self):
        """Use the real submitted Markdown, never replace the original review."""
        with closing(
            sqlite3.connect(
                Path(os.environ["REPLAY_SOURCE"]).as_uri() + "?mode=ro&immutable=1",
                uri=True,
            )
        ) as db:
            snap, state = map(
                json.loads, db.execute("select snapshot,state from analysis").fetchone()
            )
        draft = state["markdown_plans"][0]["definition"]
        self.j = Journal(self.j.path.with_name("review.db"))
        self.j.prepare(snap)
        run = str(self.run)
        self.j.model_start(run, "initial", 1)
        self.j.model_finish(run, "initial", 1)

        def check(k, source):
            cmd = (
                "python - <<'PY'\nimport json\nd=json.load(open('/inputs/data.json'))\n"
                "rows="
                + source
                + "\nprint(json.dumps({'flagged':sum(r['values']['stockout']=='是' for r in rows)}))\nPY"
            )
            return command(cmd).tool_calls[0] | {"id": k}

        batch = AIMessage(
            content="",
            tool_calls=[
                check("detail", "d['rows']"),
                check("daily", "d['views']['inventory']['rows']"),
            ],
        )
        final = command(
            "cmp /inputs/analysis_plan.md /inputs/plan-01.md && echo '{\"equal\":1}'"
        )
        model = Native(batch, final, decision("request_revision", notes="请分表解释两类库存标志的粒度。"))
        with patch.object(tools, "_open_run", return_value=(self.j, self.run)):
            await self.draft(draft["intent"])
            result = await review_once(self.j, run, model)
            self.assertEqual(result["decision"], "revise", result)
            self.assertEqual(
                [s["diagnostic"] for s in result["checks"]],
                [{"flagged": 146}, {"flagged": 330}, {"equal": 1}],
            )
            self.assertEqual(
                [m.tool_call_id for m in model.calls[1][-2:]], ["detail", "daily"]
            )
            self.assertEqual(model.calls[2][-1].tool_call_id, "c1")
            self.assertEqual(
                await review_once(Journal(self.j.path), run, model), result
            )
            self.assertEqual(len(model.calls), 3)
        with self.j.transaction(read_only=True) as (_, st):
            self.assertEqual(len(st["audit_log"]), 3)
            self.assertTrue(all(o["finished_at"] for o in st["operations"].values()))
            self.assertEqual(
                st["markdown_plans"][0]["definition"]["markdown_sha256"],
                draft["markdown_sha256"],
            )

    @skipUnless(os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "requires isolated AIO")
    async def test_six_distinct_cli_turns_then_decision(self):
        await self.draft(MD)
        queries = {
            "lines": "len(rows)",
            "missing": "sum(a is None for a in amounts)",
            "shops": "len({r['values']['shop'] for r in rows})",
            "total": "sum(int(a) for a in amounts if a)",
            "targets": "len(d['views']['stores']['rows'])",
            "difference": "sum(int(r['values']['net']) for r in d['views']['stores']['rows'])-sum(int(a) for a in amounts if a)",
        }
        calls = []
        for name, expr in queries.items():
            msg = command(
                "python - <<'PY'\nimport json\nd=json.load(open('/inputs/data.json'))\n"
                "rows=d['rows']\namounts=[r['values']['amount'] for r in rows]\n"
                f"print(json.dumps({{'{name}': {expr}}}))\nPY"
            )
            msg.tool_calls[0]["id"] = name
            calls.append(msg)
        model = Native(*calls, decision("request_revision", notes="明确空值处理后再提交。"))
        result = await review_once(self.j, str(self.run), model)
        self.assertEqual(result["decision"], "revise", result)
        self.assertEqual(
            [x.get("diagnostic") for x in result["checks"]],
            [{k: v} for k, v in zip(queries, [4, 1, 3, 6, 2, 0], strict=True)],
        )
        self.assertEqual(len(model.calls), 7)
        self.assertEqual(model.calls[-1][-1].tool_call_id, "difference")
        self.assertEqual(
            await review_once(Journal(self.j.path), str(self.run), model), result
        )
        self.assertEqual(len(model.calls), 7)

    async def test_stalled_turns_stop_cli_even_when_commands_change(self):
        await self.draft(MD)
        replies = []
        for i in range(5):
            msg = command(f"echo {i}")
            msg.tool_calls[0]["id"] = f"id-{i}"
            replies.append(msg)
        model = Native(*replies)
        with patch(
            "analysis.review_workspace._inspect",
            return_value={"observation": {"exit_code": 0, "stdout": "0"}, "files": {}},
        ) as execute:
            result = await review_once(self.j, str(self.run), model)
        self.assertEqual(result["decision"], "needs_review")
        self.assertEqual(execute.await_count, 4)
        self.assertIn("只给审查结论", model.calls[-1][0].content)

    async def test_one_call_left_requires_decision_without_a_new_cli(self):
        await self.draft(MD)
        with self.j.transaction() as (snap, state):
            snap["budget"]["model_calls"] = state["usage"]["model_calls"] + 1
        model = Native(command("echo stale"))
        with patch("analysis.review_workspace._inspect") as execute:
            result = await review_once(self.j, str(self.run), model)
        self.assertEqual(result["decision"], "needs_review")
        execute.assert_not_called()
        self.assertEqual(len(model.calls), 1)

    async def test_six_checks_in_legacy_receipt_protocol(self):
        from analysis.tests.test_intent import Reviewer

        await self.draft(MD)
        model = Reviewer(
            *[{"command": f"echo {n}"} for n in range(6)],
            {
                "decision": "revise",
                "issues": [
                    {
                        "target": "coverage",
                        "reason": "缺少分母",
                        "action": "补定义",
                        "evidence": "audit_5",
                    }
                ],
            },
        )
        with patch(
            "analysis.review_workspace._inspect",
            side_effect=[
                {"observation": {"exit_code": 0, "stdout": str(n)}, "files": {}}
                for n in range(6)
            ],
        ) as execute:
            result = await review_once(self.j, str(self.run), model)
        self.assertEqual(result["decision"], "revise", result)
        self.assertEqual(execute.await_count, 6)

    async def test_invalid_tool_cannot_run(self):
        await self.draft(MD)
        model = Native(command("cat /inputs/data.json", "other"))
        with patch("analysis.review_workspace._inspect") as work:
            result = await review_once(self.j, str(self.run), model)
            self.assertEqual(result["error_code"], "review_command_invalid")
            work.assert_not_called()

    @skipUnless(os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "requires isolated AIO")
    async def test_revision_chain_cli_privacy_and_resume(self):
        await self.draft(MD + "\n只在第一版出现")
        first = Native(decision("request_revision", notes="## 需要调整\n请补充分母说明"))
        result = await review_once(self.j, str(self.run), first)
        self.assertEqual(result["decision"], "revise")
        self.assertIn("exploration", first.calls[0][1].content)
        self.assertIn("INTENT-01", first.calls[0][1].content)
        await self.draft(MD + "\n已补充。保密示例 97531")
        second = Native(
            command(
                "test ! -f /inputs/private.txt && grep -q 分母 /inputs/review-01.md && grep -q 第一版 /inputs/plan-01.md && ! echo bad >> /inputs/analysis_plan.md && echo '{\"count\":2}'"
            ),
            decision("approve_plan", notes="提醒保留说明"),
        )
        outcome = await review_once(self.j, str(self.run), second)
        self.assertEqual(outcome["decision"], "pass", outcome)
        self.assertEqual(outcome["checks"][0]["diagnostic"], {"count": 2})
        self.assertEqual(second.tools[0]["function"]["name"], "workspace_shell")
        self.assertEqual(second.calls[1][-1].tool_call_id, "c1")
        self.assertIn("PLAN-02 ← REVIEW-01", second.calls[0][1].content)
        self.assertIn("补充分母说明", second.calls[0][1].content)
        self.assertEqual(len(second.calls), 2)
        from uuid import UUID
        from analysis import agent_tools as tools
        version = UUID(outcome["plan_version_id"])
        with patch.object(tools, "_open_run", return_value=(self.j, self.run)):
            stage = await tools._stage(version, CODE, self.runtime)
            result = await tools._execute(version, UUID(stage["data"]["code_ref"]), self.runtime)
        self.assertEqual(result["status"], "ok", result)
        restarted = Journal(self.j.path)
        self.assertEqual(await review_once(restarted, str(self.run), second), outcome)
        self.assertEqual(len(second.calls), 2)
        with restarted.transaction(read_only=True) as (snap, state):
            self.assertIn("review-02.md", files(snap, state))
            self.assertEqual(timeline(snap, state)[-1]["parent"], "PLAN-02")
            msgs = project(
                [
                    HumanMessage(content="start"),
                    ToolMessage(
                        name="analysis_context",
                        tool_call_id="q",
                        content='{"data":{"planning_context":{"profiles":{}}}}',
                    ),
                ],
                snap,
                state,
                "EXEC",
            )
            self.assertIn("提醒保留", msgs[0].content)
            self.assertIn("各表字段统计", msgs[1].content)
            self.assertNotIn("def calculate", str(msgs))
