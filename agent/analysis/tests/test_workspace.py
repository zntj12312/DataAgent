"""Real CLI -> immutable script -> fresh candidate container -> submission."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from analysis.agent_contracts import Preparation, Plan, digest, available_tools
from analysis.agent_journal import Journal
from analysis.tests.test_gateway import packet


class ShellTest(unittest.IsolatedAsyncioTestCase):
    def test_allow_list(self):
        self.assertEqual(
            set(available_tools(True)) - set(available_tools(False)),
            {"workspace_shell"},
        )
        from analysis import agent_tools as tools

        self.assertEqual(
            set(tools.ShellArgs.model_fields), {"command", "runtime"}
        )
        # The server-only revision stamp is hidden from the provider by agent_boundary.
        self.assertEqual(
            set(tools.workspace_shell.tool_call_schema.model_fields), {"command", "script_revision"}
        )

    @unittest.skipUnless(os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "requires Linux AIO")
    async def test_execute_frozen_script(self):
        from analysis import agent_tools as tools

        run = uuid4()
        runtime = SimpleNamespace(context={}, state={}, tool_call_id="probe")
        snap = Preparation.model_validate(packet()).model_dump(
            mode="json", by_alias=True
        )
        snap["scope"]["expected_outputs"].append("chart")
        with (
            TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                DATAAGENT_WORKSPACE_CLI="1",
                DATAAGENT_P3_EXECUTOR_ENABLED="1",
                DATAAGENT_P3_EXECUTOR_IMAGE=os.environ["DATAAGENT_TEST_CLI_IMAGE"],
            ),
        ):
            journal = Journal(Path(tmp) / "run.sqlite")
            journal.prepare(snap)
            journal.model_start(str(run), digest("turn"), 20)
            with patch.object(tools, "_open_run", return_value=(journal, run)):
                plan = Plan(metric_definitions=snap["scope"]["metric_definitions"])
                receipt = await tools._propose(plan, runtime)
                version = UUID(receipt["data"]["plan_version_id"])
                cmd = """cat > analysis.py <<'PY'
from decimal import Decimal
import json
data=json.load(open('/inputs/data.json'))
total=sum(Decimal(r['values']['amount']) for r in data['rows'])
print(json.dumps({'results':{'total':str(total)}}))
PY
python3 analysis.py"""
                result = await tools._shell(cmd, runtime)
                self.assertEqual(result["status"], "ok", result)
                self.assertIn("9007199254740993.12", result["data"]["stdout"])
                self.assertEqual(result, await tools._shell(cmd, runtime))
                self.assertEqual(
                    (await tools._shell("ls", runtime))["status"],
                    "workspace_replay_mismatch",
                )
                staged = await tools._stage_script(
                    version, runtime, script="analysis.py"
                )
                runtime.tool_call_id = "overwrite"
                self.assertEqual(
                    (
                        await tools._shell(
                            "echo 'raise Exception' > analysis.py", runtime
                        )
                    )["status"],
                    "ok",
                )
                execution = await tools._execute(
                    version, UUID(staged["data"]["code_ref"]), runtime
                )
                self.assertEqual(execution["status"], "ok", execution)
                attempt = UUID(execution["data"]["attempt_id"])
                reply = await tools._submit_request(
                    version, runtime, attempt_id=attempt
                )
                outcome = journal.export(str(run), successful=True)
                self.assertTrue(outcome["complete"], reply)
                self.assertNotIn("workspace", outcome)
                self.assertEqual(len(outcome["attempts"]), 1)
                self.assertTrue(outcome["claims"][0]["receipt"]["chart_png"].startswith("iVBOR"))
