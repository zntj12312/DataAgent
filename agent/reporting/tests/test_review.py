"""Review calls use fresh, bounded context and a per-thread SQLite receipt."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from reporting.journal import Journal
from reporting.review import evaluate, ReviewInput


def packet(stage, **data):
    return {"stage": stage, "revision": 0, "context": data}


class ReviewTests(TestCase):
    @patch.dict(os.environ, {"DATAAGENT_P4_REPORT_DEEPSEEK": "0"})
    def test_independent_omission_check(self):
        original = dict(goals=["实收额以及停业"], template={"main": {}})
        case = evaluate(packet("requirements", **original))
        self.assertEqual(case["result"]["quotes"], ["实收额", "停业"])
        data = dict(
            original,
            requirements=[dict(id="r1", text="停业", section=None)],
            evidence={
                "points": {
                    "p1": dict(
                        metric="停业",
                        value="门店停业检修",
                        kind="document",
                        sections=["main"],
                    )
                }
            },
        )
        self.assertEqual(
            evaluate(packet("calculation", **data))["result"]["items"][0]["action"],
            "pass",
        )
        pages = {"main": {"paragraphs": [dict(text="本月实收达标", points=["p0"])]}}
        item = evaluate(packet("report", pages=pages, **data))["result"]["items"][0]
        self.assertEqual(item["action"], "rewrite")
        self.assertEqual(item["fix"]["points"], ["p1"])
        self.assertIn("{{p1}}", item["fix"]["text"])

    def test_interrupted_or_failed_review_never_starts_twice(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "review.db"
            j = Journal(file)
            key = "review:report:0"
            self.assertEqual(j.reserve_office(key, "sha", "worker")[0], "start")
            self.assertEqual(
                Journal(file).reserve_office(key, "sha", "worker")[0], "active"
            )
            j.finish_office(key, "sha", None, "review_failed")
            self.assertEqual(
                Journal(file).reserve_office(key, "sha", "worker")[0], "failed"
            )
            self.assertEqual(j.reserve_office(key, "other", "worker")[0], "changed")
            key = "review:report:1"
            self.assertEqual(j.reserve_office(key, "sha2", "worker")[0], "start")
            j.finish_office(key, "sha2", {"result": 42}, None)
            self.assertEqual(
                Journal(file).reserve_office(key, "sha2", "worker"),
                ("cached", {"result": 42}),
            )
            j.retire()
            self.assertEqual(
                j.reserve_office("review:calculation:0", "x", "worker")[0], "retired"
            )

    @patch.dict(os.environ, {"DATAAGENT_P4_REPORT_DEEPSEEK": "1"})
    def test_rejects_self_approval_without_network(self):
        with patch("reporting.semantic._completion", return_value={"publish": True}) as mocked:
            with self.assertRaises(ValueError):
                evaluate(packet("report", requirements=[]))
            mocked.assert_called_once()
        with self.assertRaises(ValueError):
            ReviewInput.model_validate(packet("report") | {"revision": 2})
