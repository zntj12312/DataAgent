"""Offline P4 model protocol; no key, ledger or provider needed."""

import base64
import io
import os
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

from reporting.contracts import digest
from reporting.journal import Journal, office_key
from reporting.review import ReviewInput, assess, evaluate
from reporting.workspace import Session, candidate


def sample():
    return {
        "stage": "report",
        "revision": 0,
        "context": {
            "requirements": [{"id": "r1", "section": None, "text": "说明停业"}],
            "template": {"intro": {"required": True}},
            "questions": [{"id": "q1", "text": "停业日期"}],
            "style": {},
            "evidence": {
                "points": {"p1": {"sections": ["intro"], "value": "停业三天"}}
            },
            "pages": {"intro": {"paragraphs": [{"points": ["p0"]}]}},
        },
    }


def assessment(**changes):
    return {
        "items": [
            {
                "requirement": "r1",
                "location": "intro",
                "paragraph": 0,
                "points": ["p1"],
                "supported": False,
                "reason": "表格已列，正文没有写明",
                "advice": "补充停业说明",
            }
            | changes
        ]
    }


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.j = Journal(Path(tmp.name) / "a.sqlite3")
        self.j.reserve_office("render", "a", uuid4().hex)
        self.j.finish_office(
            "render",
            "a",
            {
                "format": "docx",
                "content_b64": "YQ==",
                "sha256": sha256(b"a").hexdigest(),
            },
            None,
        )
        self.j.reserve_office("verify", "b", uuid4().hex)
        self.j.finish_office(
            "verify", "b", {"passed": True, "sha256": sha256(b"a").hexdigest()}, None
        )
        self.session = Session(self.j, uuid4().hex, "sha256:" + "a" * 64)

    @patch.dict(os.environ, {"DATAAGENT_P4_REPORT_DEEPSEEK": "1"})
    def test_writer_needs_the_bound_review_receipt(self):
        report = sample()
        report["context"]["artifact_sha256"] = sha256(b"a").hexdigest()
        edit = report | {"stage": "revise"}
        passage = {
            "section_id": "intro",
            "kind": "document",
            "text": "本期{{p1}}。",
            "points": ["p1"],
            "questions": ["q1"],
        }
        with patch(
            "reporting.semantic._completion",
            side_effect=[assessment(), {"passages": [passage]}],
        ) as model:
            review = evaluate(report, session=self.session)
            self.assertTrue(review["result"]["can_revise"])
            self.assertNotIn("revision", review["result"])
            self.assertEqual(model.call_count, 1)
            with self.assertRaisesRegex(ValueError, "receipt_missing"):
                evaluate(edit, session=self.session)
            phase = "review:report:0"
            self.j.reserve_office(phase, digest(report), "r")
            self.j.finish_office(phase, digest(report), review, None)
            for change in ({"style": {"x": "changed"}}, {"artifact_sha256": "0" * 64}):
                with self.assertRaises(ValueError):
                    evaluate(
                        edit | {"context": edit["context"] | change},
                        session=self.session,
                    )
            self.assertEqual(model.call_count, 1)
            revised = evaluate(edit, session=self.session)
            self.assertEqual(revised["result"]["revision"], [passage])
            self.assertEqual(model.call_count, 2)
            self.assertNotIn("feedback", model.call_args_list[0].args[0]["context"])
            self.assertEqual(
                model.call_args_list[1].args[0]["context"]["feedback"],
                review["result"]["items"],
            )
            self.assertFalse(model.call_args_list[1].args[0]["history"])

    def test_office_rounds_cannot_skip_or_mix_files(self):
        self.assertEqual(self.j.reserve_office("render:2", "x", "y")[0], "out_of_order")
        self.assertEqual(self.j.reserve_office("verify:2", "x", "y")[0], "out_of_order")
        for n in [1, 2]:
            raw = str(n).encode()
            checksum = sha256(raw).hexdigest()
            file = {
                "format": "docx",
                "content_b64": base64.b64encode(raw).decode(),
                "sha256": checksum,
            }
            for name, result in (
                ("render", file),
                ("verify", {"passed": True, "sha256": checksum}),
                ("review:report", {}),
            ):
                op = office_key(name, n)
                self.assertEqual(self.j.reserve_office(op, checksum, op)[0], "start")
                self.j.finish_office(op, checksum, result, None)
            self.j.verified_artifact(n, checksum)
            with self.assertRaisesRegex(ValueError, "readback_mismatch"):
                self.j.verified_artifact(n, sha256(b"a").hexdigest())
        # The next Office turn must not see future reviews, even on replay.
        prior = {s["id"]: s["parent"] for s in self.j.writer_steps(2)}
        self.assertEqual(prior["AUDIT-02"], "WRITE-02")
        self.assertEqual(prior["OFFICE-02"], "WRITE-02")
        self.assertNotIn("WRITE-03", prior)
        self.assertNotIn("AUDIT-03", prior)
        for n, raw in enumerate([b"a", b"1", b"2"]):
            self.assertEqual(self.j.reviewed_file(n), {"candidate.docx": raw})
        packet = sample()
        packet["context"]["artifact_sha256"] = "f" * 64
        ReviewInput.model_validate(packet | {"revision": 20})
        with self.assertRaises(ValueError):
            ReviewInput.model_validate(packet | {"stage": "revise", "revision": 20})
        for value in (-1, True, "2", 21):
            with self.assertRaises(ValueError):
                office_key("render", value)
            with self.assertRaises(ValueError):
                ReviewInput.model_validate(packet | {"revision": value})

    def test_review_then_writer_and_new_review(self):
        new = [
            {
                "section_id": "intro",
                "kind": "document",
                "text": "本期{{p1}}。",
                "points": ["p1"],
                "questions": ["q1"],
            }
        ]
        with patch(
            "reporting.semantic._completion", side_effect=[assessment(), {"passages": new}]
        ) as model:
            result = assess(self.session, sample())
        self.assertEqual(result["revision"], new)
        self.assertNotIn("feedback", model.call_args_list[0].args[0]["context"])
        self.assertIn("retain", model.call_args_list[1].args[0]["context"])
        self.assertFalse(model.call_args_list[1].args[0]["history"])
        self.assertIn("feedback", model.call_args_list[1].args[0]["context"])
        with self.assertRaises(KeyError):
            self.j.reviewed_file(1)
        self.assertEqual(self.j.reviewed_file(0), {"candidate.docx": b"a"})

    def test_blocker_cannot_turn_into_rewrite_or_self_approval(self):
        for reason, action in (
            ("data", "supply"),
            ("unsafe", "reject"),
            ("calculation", "recalculate"),
            ("decision", "clarify"),
        ):
            with patch(
                "reporting.semantic._completion",
                return_value=assessment(dependency=reason, supported=True),
            ) as model:
                self.assertEqual(
                    assess(self.session, sample())["items"][0]["action"], action
                )
                model.assert_called_once()
        with (
            patch("reporting.semantic._completion", return_value={"publish": True}),
            self.assertRaises(ValueError),
        ):
            assess(self.session, sample())

    def test_bad_draft_keeps_diagnosis(self):
        with patch(
            "reporting.semantic._completion",
            side_effect=[assessment(), {"passages": [{"unknown": "bad"}]}],
        ):
            outcome = assess(self.session, sample())
        self.assertTrue(outcome["items"][0]["reason"])
        self.assertEqual(outcome["revision_error"], "no_valid_draft")

    @unittest.skipUnless(
        os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "requires Linux AIO digest"
    )
    @patch.dict(os.environ, DATAAGENT_WORKSPACE_CLI="1")
    def test_writer_and_reviewer_can_run_commands_without_sharing_files(self):
        from langchain_core.messages import HumanMessage

        from reporting.contracts import canonical, digest, preparation
        from reporting.semantic import TemplateDeepSeekModel, draft_sections
        from reporting.tests.test_writing import packet
        from reporting.workspace import WRITING

        self.session.image = os.environ["DATAAGENT_TEST_CLI_IMAGE"]
        snapshot = preparation(packet())
        token = WRITING.set((self.session, digest(snapshot)))
        try:
            with patch(
                "reporting.semantic._completion",
                side_effect=[
                    {
                        "command": "test -s /inputs/context.json && echo scoped > private.txt"
                    },
                    {"passages": draft_sections(snapshot["payload"])},
                ],
            ) as model:
                TemplateDeepSeekModel()._generate(
                    [HumanMessage(content=canonical(snapshot).decode())]
                )
            seen = model.call_args_list[1].args[0]
            self.assertEqual(
                seen["history"][0]["observation"]["files"], {"private.txt": 7}
            )
            self.assertNotIn("OLD_FACT", str(seen))
        finally:
            WRITING.reset(token)
        review = Session(self.j, uuid4().hex, self.session.image)
        with patch(
            "reporting.semantic._completion",
            side_effect=[
                {"command": "test ! -e private.txt && wc -c /inputs/candidate.docx"},
                assessment(dependency="data"),
            ],
        ) as model:
            self.assertEqual(assess(review, sample())["items"][0]["action"], "supply")
        self.assertIn(
            "1 /inputs/candidate.docx",
            model.call_args_list[1].args[0]["history"][0]["observation"]["stdout"],
        )

    def test_isolated_request_cap_precedes_transport(self):
        from model_client.transport import A4_SCOPE_ENV, RETAIL_SCOPE
        from reporting.semantic import _completion

        with (
            patch.dict(
                os.environ,
                {
                    A4_SCOPE_ENV: RETAIL_SCOPE,
                    "DATAAGENT_P4_REPORT_DEEPSEEK": "1",
                    "DATAAGENT_P4_EVAL_LAST_ID": "10",
                    "DATAAGENT_A31_LEDGER": "unused",
                },
            ),
            patch("model_client.transport.Ledger") as ledger,
            patch("httpx.Client") as http,
        ):
            ledger.return_value.records.return_value = [{"id": 10}]
            with self.assertRaisesRegex(ValueError, "evaluation_call_limit"):
                _completion({}, "unused", True)
            ledger.return_value.records.assert_called_once_with(after=9)
            http.assert_not_called()

    def test_bad_json_never_runs_or_retries_a_command(self):
        from reporting.semantic import InvalidModelJSON

        with (
            patch(
                "reporting.semantic._completion",
                side_effect=InvalidModelJSON("invalid_model_json"),
            ) as model,
            patch("cleaning.workspace.execute") as shell,
            self.assertRaises(InvalidModelJSON),
        ):
            self.session.ask({}, "test")
        model.assert_called_once()
        shell.assert_not_called()

    def test_reread_after_nine_steps_preserves_full_history(self):
        commands = ["echo " + "a" * 3200, *[f"cat part{i}" for i in range(8)]]
        expected = commands + [commands[0], "write-report"]

        def model(request, system):
            n = len(request["history"])
            self.assertEqual([row["command"] for row in request["history"]], expected[:n])
            if n == 10:
                self.assertIn("progress_warning", request["context"])
            return {"command": expected[n]}

        def shell(image, resource, command, inputs, files):
            output = {"report.docx": "YQ=="} if command == expected[-1] else {}
            return {"exit_code": 0, "stdout": command}, output

        with patch("cleaning.workspace.execute", side_effect=shell):
            _, work = self.session.ask({}, "test", complete=model, target="report.docx", rounds=24)
        self.assertIn("report.docx", work)
        self.assertEqual(self.session.calls, 11)

    def test_budget_archives_only_old_prefix_in_the_same_session(self):
        import json
        import model_window as window

        rows = [{"command": str(i), "observation": {"stdout": "x" * 3000, "exit_code": 0}}
                for i in range(4)]
        with patch.object(window, "INPUT_BUDGET", 2700):
            visible, archive = window.history_view(rows, window.estimate)
            self.assertEqual([json.loads(row) for row in archive.splitlines()], rows[:2])
            self.assertEqual(visible[1:], rows[2:])
            self.assertEqual(visible[0]["lines"], [1, 2])
            self.assertEqual(window.history_view([], window.estimate), ([], None))

    def test_stall_retire_and_invalid_binding(self):
        with (
            patch("cleaning.workspace.execute", return_value=({"exit_code": 0}, {})),
            self.assertRaisesRegex(ValueError, "no_progress"),
        ):
            self.session.ask({}, "test", complete=lambda *_: {"command": "ls"})
        with self.j.transaction() as db:
            db.execute(
                "UPDATE office_phase SET result=? WHERE operation='verify'",
                ('{"passed":true,"sha256":"other"}',),
            )
        with self.assertRaises(ValueError):
            self.j.reviewed_file(0)
        self.j.retire()
        complete = Mock()
        with self.assertRaisesRegex(ValueError, "retired"):
            self.session.ask({}, "test", complete=complete)
        complete.assert_not_called()

    @unittest.skipUnless(
        os.getenv("DATAAGENT_TEST_CLI_IMAGE"), "requires Linux AIO digest"
    )
    @patch.dict(os.environ, DATAAGENT_WORKSPACE_CLI="1")
    def test_cli_prose_and_candidate(self):
        self.session.image = os.environ["DATAAGENT_TEST_CLI_IMAGE"]

        def model(request, system):
            if not request["history"]:
                return {
                    "command": "python3 - <<'PY'\nimport json\nx=json.load(open('/inputs/context.json'))\njson.dump({'passages':x['example']},open('draft.json','w'))\nPY"
                }
            return {"result_file": "draft.json"}

        result, _ = self.session.ask({"example": ["p1"]}, "example", complete=model)
        self.assertEqual(result, {"passages": ["p1"]})
        buf = io.BytesIO()
        with ZipFile(buf, "w") as z:
            z.writestr("word/document.xml", b"<doc/>")
        raw = buf.getvalue()
        projection = {
            "sha256": sha256(raw).hexdigest(),
            "content_b64": base64.b64encode(raw).decode(),
        }

        def writer(request, system):
            self.assertFalse(
                request["history"], "handoff should not require another model call"
            )
            self.assertNotIn("draft.json", request["inputs"])
            return {
                "command": [
                    "set -e",
                    "test ! -f draft.json",
                    "cp /inputs/base.docx report.docx",
                    "python3 -m zipfile -t report.docx",
                ]
            }

        self.assertEqual(
            candidate(self.session, {"format": "docx"}, projection, writer)["sha256"],
            projection["sha256"],
        )
