"""Replay the pinned harness loop detector and isolated author failure path without network access."""

import base64
import json
import os
from types import SimpleNamespace as Box
from unittest import TestCase, skipUnless
from uuid import UUID, uuid4

from deerflow.agents.middlewares.loop_detection_middleware import (
    LoopDetectionMiddleware,
)
from deerflow.config.loop_detection_config import LoopDetectionConfig
from langchain_core.messages import AIMessage, ToolMessage

from analysis import agent_boundary, agent_tools, execution_context, script_feedback
from analysis.agent_contracts import MAX_MODEL_CALLS, STAGE
from analysis.launch import configure_cli_loops
from analysis.tests import test_markdown as md

CLI = "workspace_shell"
BROKEN = """items = {}
items["alpha"] = (4, 8, 0)
print(sum(n for n, t, flag in items.items()))
"""
FIXED = BROKEN.replace("items.items()", "items.values()")


def request(name, args, files):
    msg = AIMessage(content="", tool_calls=[{"id": "one", "name": name, "args": args}])
    result = Box(result=[msg])
    agent_boundary._bind_submission(
        result, {"workspace": {"files": files}, "plans": [{}]}
    )
    return result.result[0]


def detector():
    config = {
        "loop_detection": {
            "tool_freq_overrides": {"other": {"warn": 6, "hard_limit": 8}}
        }
    }
    configure_cli_loops(config)
    middleware = LoopDetectionMiddleware.from_config(
        LoopDetectionConfig(**config["loop_detection"])
    )
    runtime = Box(context={"run_id": "run", "thread_id": "thread"})

    def check(message):
        return middleware._track_and_check({"messages": [message]}, runtime)

    return check


class LoopTests(TestCase):
    def test_active_cli_can_work_through_budget_but_duplicate_and_other_limits_remain(
        self,
    ):
        check = detector()
        for i in range(MAX_MODEL_CALLS):
            self.assertIsNone(check(request(CLI, {"command": f"head -n {i} x"}, {})))
        for name, warn, hard in [("other", 6, 8), ("analysis_context", 30, 50)]:
            check = detector()
            for i in range(1, hard + 1):
                event = check(request(name, {"offset": i}, {}))
                if i in (warn, hard):
                    self.assertEqual(event.action, "warn" if i == warn else "hard_stop")
                else:
                    self.assertIsNone(event)

    def test_same_filename_new_source_and_identical_retries(self):
        for name, args in [
            (CLI, {"command": "python3 a.py"}),
            (STAGE, {"script": "a.py"}),
        ]:
            check = detector()
            for i in range(7):
                files = {"a.py": base64.b64encode(f"print({i})".encode()).decode()}
                msg = request(name, args, files)
                self.assertIsNone(check(msg))
                projected = agent_boundary._compact_model_call(
                    msg, 0, {name: 0}, {}, set(), -1, {"one"}
                )
                self.assertEqual(projected.tool_calls[0]["args"], args)
            for i in range(2, 6):
                files["unrelated.py"] = str(i)
                msg = request(name, args | {"script_revision": str(i)}, files)
                event = check(msg)
                if i in (3, 5):
                    self.assertEqual(event.action, "warn" if i == 3 else "hard_stop")
                    self.assertEqual(event.detection_layer, "identical_call_set")
                else:
                    self.assertIsNone(event)

    def test_no_host_reads_or_fake_frame(self):
        files = {"a.py": base64.b64encode(BROKEN.encode()).decode()}
        for name in ("../a.py", "/host/a.py", "b.py", "/inputs/main.py"):
            self.assertIsNone(
                script_feedback.diagnose(
                    f'  File "{name}", line 3\nValueError: test', files
                )
            )

    def test_different_shell_noise_does_not_mask_identical_error(self):
        def outcome(n):
            packet = {
                "status": "ok",
                "data": {"stdout": str(n), "exit_code": n, "python_failure": "same"},
            }
            message = ToolMessage(
                name=CLI, tool_call_id=str(n), content=json.dumps(packet)
            )
            return agent_boundary._outcome_key([message])

        self.assertEqual(outcome(1), outcome(2))


class DebugTest(md.IsolatedAsyncioTestCase):
    setUp = md.MarkdownTest.setUp
    put = md.MarkdownTest.put
    submit = md.MarkdownTest.submit
    review = md.MarkdownTest.review

    @skipUnless(os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "requires AIO")
    async def test_masked_shell_failure_formal_repair_and_receipt(self):
        self.s["review_context"]["result_protocol"] = "model-cli.v2"
        self.j = md.Journal(self.j.path.with_name("cli-repair.db"))
        self.j.prepare(self.s)
        self.j.model_start(str(self.run), "start", 1)
        self.j.model_finish(str(self.run), "start", 1)
        self.enterContext(
            md.patch.object(agent_tools, "_open_run", return_value=(self.j, self.run))
        )
        self.put(md.MD.encode())
        await self.submit()
        verdict, _ = await self.review(md.PASS)
        version = UUID(verdict["plan_version_id"])

        async def shell(command, **kw):
            self.r.tool_call_id = str(uuid4())
            return await agent_tools._shell(command, self.r, **kw)

        def brief():
            with self.j.transaction(read_only=True) as (snapshot, state):
                return execution_context.brief(snapshot, state, {"pending": []})

        result = await shell(
            "cat > a.py <<'PY'\n" + BROKEN + "PY\npython3 a.py; echo OK"
        )
        self.assertEqual(result["data"]["exit_code"], 0)
        self.assertIn("python_failure", result["data"])
        with self.j.transaction(read_only=True) as (_, state):
            files = state["workspace"]["files"]
            rev = script_feedback.revision(files, script="a.py")
            error = state["workspace"]["last_script_error"]
            self.assertEqual(error["frame"], "<genexpr>")
            self.assertEqual(error["line"], 3)
            self.assertIn("ValueError", error["error"])
            self.assertIn("items.items()", error["statement"])
            self.assertIn('items["alpha"]', str(error["related_assignments"]))
        stage = await agent_tools._stage_script(
            version, self.r, script="a.py", script_revision=rev
        )
        failed = await agent_tools._execute(
            version, UUID(stage["data"]["code_ref"]), self.r
        )
        self.assertEqual(failed, {"status": "analysis_script_failed"})
        self.assertIn("not enough values", str(brief()))
        self.assertIn("execute_analysis", str(brief()))
        await shell("cat > a.py <<'PY'\n" + FIXED + "PY\npython3 -m py_compile a.py")
        self.assertIn("ValueError", str(brief()))
        self.assertIn("工作区源码是否已改动", str(brief()))
        self.assertTrue(
            next(v for k, v in brief().items() if "上次脚本异常" in k)[
                "工作区源码是否已改动"
            ]
        )
        stale = await agent_tools._stage_script(
            version, self.r, script="a.py", script_revision=rev
        )
        self.assertEqual(stale["status"], "workspace_script_changed")
        stale = await shell("python3 a.py", script_revision=rev)
        self.assertEqual(stale["status"], "workspace_script_changed")
        with self.j.transaction(read_only=True) as (_, state):
            updated = script_feedback.revision(
                state["workspace"]["files"], script="a.py"
            )
        stage = await agent_tools._stage_script(
            version, self.r, script="a.py", script_revision=updated
        )
        ref = UUID(stage["data"]["code_ref"])
        done = await agent_tools._execute(version, ref, self.r)
        self.assertEqual(done["data"]["candidate"]["results"]["analysis"].strip(), "4")
        self.assertNotIn("ValueError", str(brief()))
        self.assertEqual(await agent_tools._execute(version, ref, self.r), done)
        bundle = self.j.export(str(self.run), successful=True)
        self.assertEqual(
            [r["status"] for r in bundle["attempts"]], ["failed", "succeeded"]
        )
        self.assertNotIn("last_script_error", str(bundle))
        self.assertFalse(bundle["complete"])  # the attempt has not been submitted
