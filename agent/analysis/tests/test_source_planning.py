"""Exercise the same read-only snapshot used by the planner, reviewer and execution."""

import base64
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from time import time

from cleaning import workspace
from analysis.agent_journal import Journal
from analysis.context_board import index
from analysis.runner import workspace_input


def prepared():
    return dict(
        scope={"fact_refs": []},
        facts={"private": {}},
        rows=[{"values": {"device": "D-7", "day": "2026-01-02"}}],
        views={
            "t2": {
                "rows": [
                    {"values": {"code": "D7", "valid": day}}
                    for day in ("2026-01-01", "2026-01-20")
                ]
            }
        },
        source_links={
            "profile": "source-bundle-v2",
            "primary": "t1",
            "files": {"a": {"name": "lab.xlsx"}, "b": {"name": "policy.docx"}},
            "tables": [{"view": t, "document_id": "a"} for t in ("t1", "t2")],
            "sections": {
                "s1": {
                    "document_id": "b",
                    "text": "按检测前最后一次校准记录归属。",
                    "location": {"paragraph": 3},
                }
            },
            "positions": {"t1": [2], "t2": [2, 3]},
        },
    )


class SourcePlanning(unittest.TestCase):
    def test_index_is_not_the_full_document(self):
        data = prepared()
        board = " ".join(index(data, {}))
        self.assertIn("policy.docx", board)
        self.assertIn("s1", board)
        self.assertNotIn("最后一次", board)
        packet = workspace_input(data)
        self.assertNotIn("source_links", packet)
        self.assertNotIn("private", packet["facts"])
        self.assertEqual(
            packet["catalog"]["sections"]["s1"]["location"], {"paragraph": 3}
        )
        data["source_links"] = {"primary": "t1", "links": [{"pairs": [[0, 0]]}]}
        self.assertEqual(workspace_input(data)["source_links"], data["source_links"])

    @unittest.skipUnless(
        os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "Requires pinned local CLI image"
    )
    def test_cli_reads_and_joins_during_planning(self):
        command = """python3 - <<'PY'
import json,os
assert not os.getenv("DEEPSEEK_API_KEY")
data=json.load(open('/inputs/data.json'))
catalog=data['catalog']
assert 'links' not in catalog and 'rules' not in catalog
assert catalog['storage_table']=='t1'
assert '最后一次' in catalog['sections']['s1']['text']
row=data['rows'][0]['values']
i=max((r['values']['valid'],i) for i,r in enumerate(data['views']['t2']['rows'])
      if r['values']['code']==row['device'].replace('-','') and r['values']['valid']<=row['day'])[1]
assert catalog['positions']['t2'][i]==2
open('analysis_plan.md','w').write('# 检测计划\\n按 s1 使用检测前最近一次记录。')
PY"""
        with patch.dict(os.environ, DATAAGENT_WORKSPACE_CLI="1"):
            result, files = workspace.execute(
                os.environ["DATAAGENT_TEST_CLI_IMAGE"],
                uuid4().hex,
                command,
                {"data.json": workspace.encode(workspace_input(prepared()))},
                {},
            )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(set(files), {"analysis_plan.md"})
        self.assertIn("最近", base64.b64decode(files["analysis_plan.md"]).decode())

    def test_only_current_review_can_request_clarification(self):
        with TemporaryDirectory() as d:
            journal = Journal(Path(d).resolve() / "planning.db")
            journal.prepare(
                dict(
                    workflow_id="wf",
                    job_id="job",
                    source_data_version_id="version",
                    input_sha256="x",
                    budget={},
                )
            )
            with journal.transaction() as (_, state):
                state.update(
                    run_id="r",
                    started_at=time(),
                    stopped_reason="review_needs_clarification",
                    markdown_plans=[
                        {
                            "plan_version_id": "a",
                            "review": {
                                "decision": "needs_review",
                                "plan_version_id": "a",
                                "notes": "请确认哪一版合同生效？",
                            },
                        }
                    ],
                )

            def check():
                receipt = journal.export("r", successful=False)
                self.assertFalse(receipt["complete"])
                return receipt["usage"].get("clarification")

            self.assertEqual(check(), "请确认哪一版合同生效？")
            with journal.transaction() as (_, state):
                state["markdown_plans"][-1]["plan_version_id"] = "b"
            self.assertIsNone(check())
            with journal.transaction() as (_, state):
                state["markdown_plans"][-1]["review"].update(
                    plan_version_id="b", error_code="provider_error"
                )
            self.assertIsNone(check())
