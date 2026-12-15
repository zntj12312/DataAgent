"""An isolated writing request must never carry template files or internal history."""

import json
from unittest import TestCase
from reporting.contracts import preparation, checked_result
from reporting.tests.test_gateway import report_packet
from reporting.semantic import draft_sections, writing_input, _report


def packet():
    data = report_packet()
    p = data["payload"]
    p["presentation"] = {
        "style": "brief",
        "audience": "team",
        "samples": ["OLD_FACT 98765"],
    }
    p["writing"] = {
        "targets": [
            dict(
                id=s["id"],
                title=s["title"],
                objective="compare",
                required=s["required"],
            )
            for s in p["sections"]
        ],
        "questions": [
            dict(
                id="q0",
                origin="request",
                text="compare",
                span=[0, 7],
                required=True,
                sections=["summary"],
                condition="verified_evidence_or_specific_gap",
            )
        ],
        "points": {
            "p0": dict(
                claim="claim",
                index=0,
                label="A",
                metric="Revenue",
                value="5100",
                unit="元",
                scope="sum",
                period="",
                kind="statistic",
                sections=["summary", "data"],
            )
        },
    }
    return data


class Writing(TestCase):
    def test_isolation_and_offline(self):
        snap = preparation(packet())
        data = snap["payload"]
        text = json.dumps(writing_input(data))
        for v in (
            "98765",
            "OLD_FACT",
            "9007199254740993",
            "claim",
            "location",
            "template_b64",
        ):
            self.assertNotIn(v, text)
        result = _report(data) | {"passages": draft_sections(data)}
        approved = checked_result(snap, result)
        self.assertEqual(approved["passages"][0]["questions"], ["q0"])
        self.assertIn("{{p0}}", approved["passages"][0]["text"])

    def test_no_prose_without_evidence(self):
        snap = preparation(packet())
        draft = _report(snap["payload"])
        with self.assertRaises(ValueError):
            checked_result(snap, draft)
        samples = draft_sections(snap["payload"])
        for key, wrong in (
            ("points", ["unknown"]),
            ("questions", []),
            ("section_id", "data"),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                checked_result(snap, draft | {"passages": [samples[0] | {key: wrong}]})
        forged = packet()
        forged["payload"]["writing"]["points"]["p0"]["claim"] = "other-user"
        with self.assertRaises(ValueError):
            preparation(forged)
