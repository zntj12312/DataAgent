from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from reporting.contracts import AnalysisNotes, EvidencePoint
from reporting.review import assess
from reporting.semantic import writing_input
from reporting.tests.test_workspace import assessment, sample


class Handoff(TestCase):
    def test_bound_points_and_private_writer(self):
        guide = {
            "intent": "分别对账",
            "limitations": ["仅可描述"],
            "outputs": [
                {
                    "definition": "两边求和",
                    "inputs": ["amount"],
                    "points": ["p1"],
                    "observation": "检查差额",
                }
            ],
        }
        points = {
            "p1": EvidencePoint(
                claim="private-id",
                index=0,
                label="门店",
                metric="净收入",
                value="3",
                unit="元",
                scope="全部",
                period="",
                kind="statistic",
                sections=["intro"],
            )
        }
        note = AnalysisNotes.model_validate(guide)
        note.bound(points)
        with self.assertRaises(ValueError):
            note.bound({})
        draft = writing_input(
            {
                "writing": {
                    "analysis": guide,
                    "questions": [],
                    "targets": [],
                    "points": {"p1": points["p1"].model_dump()},
                },
                "presentation": {},
            }
        )
        self.assertEqual(draft["analysis"], guide)
        self.assertNotIn("private-id", str(draft))

    def test_compound_evidence_binding(self):
        guide = {"intent": "# 计划" + "a"*8200, "limitations":[],
                 "outputs":[{"table":"s","column":"amount","by":["shop"],"unit":"元",
                             "inputs":["net"],"points":["p1"],"definition":"分店总额"}]}
        note = AnalysisNotes.model_validate(guide)
        note.bound({"p1":SimpleNamespace(claim="x",metric="s.amount")})
        with self.assertRaises(ValueError):
            note.bound({"p1":SimpleNamespace(claim="x",metric="s.share")})

    def test_revision_gets_focused_notes_not_audit_history(self):
        from reporting.workspace import Session

        journal = SimpleNamespace(
            retired=lambda: False, reviewed_file=lambda r: {"candidate.docx": b"doc"}
        )
        session = Session(journal, "x", "test")
        with patch(
            "reporting.semantic._completion",
            side_effect=[assessment(paragraph=1), {"passages": []}],
        ) as llm:
            assess(session, sample())
        request = llm.call_args_list[1].args[0]
        self.assertIn("reason", request["context"]["feedback"][0])
        finding = request["context"]["feedback_context"][0]
        self.assertEqual(finding["asked"], "说明停业")
        self.assertEqual(finding["excerpt"], {"points": ["p0"]})
        self.assertEqual(finding["points"], ["p1"])
        self.assertFalse(request["history"])
