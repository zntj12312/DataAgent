"""Exercise real AIO commands with scripted model replies, never charged calls."""

import base64
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from cleaning.isolation import run_phase
from reporting import authored
from reporting.contracts import digest
from reporting.journal import Journal
from reporting.workspace import Session

IMAGE = os.environ.get("DATAAGENT_TEST_CLI_IMAGE")


@skipUnless(IMAGE, "requires the Office CLI AIO image")
@patch.dict(os.environ, DATAAGENT_WORKSPACE_CLI="1")
class AuthoredOffice(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.j = Journal(Path(tmp.name) / "office.sqlite")
        self.j.prepare({"operation": "report"})

    def session(self):
        return Session(self.j, uuid4().hex, IMAGE)

    def test_review_actual_document(self):
        path = Path(
            "../FastAPI/.dataagent/enterprise-retail-ebe62609/template/management_template.docx"
        )
        if not path.exists():
            self.skipTest("needs synthetic source template")
        template = base64.b64encode(path.read_bytes()).decode()
        material = {
            "protocol": authored.PROTOCOL,
            "delivery": {"revision": 0},
            "format": "docx",
            "goal": "核对门店",
            "requirements": [],
            "workflow_steps": [],
            "sources": {},
            "template_type": "blank_template",
            "feedback": None,
            "revision_note": None,
            "plan": "按店核算",
            "evidence": {
                "value": "甲店 4，乙店 2",
            },
        }
        packet = {
            "operation": "render",
            "format": "docx",
            "charts": {},
            "template_b64": template,
            "report": material,
        }
        create = """python3 - <<'PY'
from docx import Document
doc = Document('/inputs/template.docx')
doc.add_heading('1店贡献最高',1)
doc.add_paragraph(open('/inputs/analysis.txt').read())
doc.save('report.docx')
PY"""
        output = authored.author(
            self.session(), packet, complete=lambda *_: {"command": create}
        )
        self.assertNotEqual(template, output["content_b64"])
        raw = base64.b64decode(output["content_b64"])
        if folder := os.getenv("TEST_MD_EVIDENCE"):
            (Path(folder) / "authored.docx").write_bytes(raw)
        verify = packet | {"operation": "verify", "content_b64": output["content_b64"]}
        verdict = run_phase(IMAGE, "report_verify", verify)
        self.assertTrue(verdict.get("passed"), verdict)
        for key, d, r in [("render", packet, output), ("verify", verify, verdict)]:
            self.j.reserve_office(key, digest(d), uuid4().hex)
            self.j.finish_office(key, digest(d), r, None)
        context = {
            "protocol": authored.PROTOCOL,
            "material": material,
            "template_b64": template,
            "artifact_sha256": output["sha256"],
        }
        review = {"stage": "report", "revision": 0, "context": context}
        with self.assertRaises(ValueError):
            authored.assess(
                self.session(),
                review,
                complete=lambda *_: {"decision": "pass", "reason": "只看文字"},
            )

        def auditor(request, system):
            if request["history"]:
                self.assertIn(
                    "1店贡献最高", request["history"][-1]["observation"]["stdout"]
                )
                return {"decision": "revise", "reason": "补写合计"}
            return {
                "command": """python3 -c "from docx import Document; print(Document('/inputs/candidate.docx').paragraphs[-2].text)" """
            }

        verdict = authored.assess(self.session(), review, complete=auditor)
        self.assertEqual(verdict["result"]["decision"], "revise")
        material["goal"] = "different"
        with self.assertRaisesRegex(ValueError, "material_changed"):
            authored.assess(self.session(), review, complete=auditor)

    def test_excel_and_unsafe_formula(self):
        for formula in [False, True]:
            code = """python3 - <<'PY'
import openpyxl
w=openpyxl.Workbook()
w.active['A1']='销售额'
w.active['B1']=%r
w.save('report.xlsx')
PY""" % ("=1+1" if formula else 2)
            _, work = self.session().ask(
                {"file": "report.xlsx", "source": "template.xlsx"},
                "write",
                target="report.xlsx",
                complete=lambda *_: {"command": code},
            )
            raw = work["report.xlsx"]
            packet = {
                "format": "xlsx",
                "content_b64": raw,
                "template_b64": raw,
                "operation": "verify",
                "charts": {},
                "report": {"protocol": authored.PROTOCOL},
            }
            result = run_phase(IMAGE, "report_verify", packet)
            self.assertIs(result.get("passed"), not formula, result)

    @skipUnless(os.getenv("TEST_HANDOFF"), "requires a frozen synthetic FastAPI claim")
    def test_revision_from_business_claim(self):
        """Only the two model responses are scripted. Exercise real file reads and recovery."""
        import json

        from reporting.journal import office_key

        path = Path(
            "../FastAPI/.dataagent/enterprise-retail-ebe62609/template/management_template.docx"
        )
        template = base64.b64encode(path.read_bytes()).decode()
        material = json.loads(
            Path(os.environ["TEST_HANDOFF"]).read_text(encoding="utf8")
        )
        self.assertEqual(material["evidence"]["protocol"], authored.PROTOCOL)
        feedback = None
        observed = []
        for revision in (0, 1):
            material.update(delivery={"revision": revision}, feedback=feedback)
            data = {
                "operation": "render",
                "format": "docx",
                "charts": {},
                "template_b64": template,
                "report": material,
            }

            def writer(request, system):
                if revision:
                    self.assertIn("candidate.docx", request["inputs"])
                    self.assertEqual(request["context"]["feedback"], "补充标题和图示")
                return {
                    "command": """python3 - <<'PY'
import json
from docx import Document
from PIL import Image,ImageDraw
from pathlib import Path
p = Path('/inputs')
total=json.loads((p/'analysis.txt').read_text())["results"]["销售合计"]
last=p/'candidate.docx'
doc=Document(last if last.exists() else p/'template.docx')
if last.exists():
    doc.add_heading("销售合计",1)
    z=Image.new("RGB",(320,80),"white")
    ImageDraw.Draw(z).rectangle((0,20,20*int(total),60),fill="blue")
    z.save("net.png")
    doc.add_picture("net.png")
else:
    doc.add_paragraph("当期销售合计 "+str(total))
doc.save('report.docx')
PY"""
                }

            response = authored.author(self.session(), data, complete=writer)
            verify = data | {
                "operation": "verify",
                "content_b64": response["content_b64"],
            }
            verdict = run_phase(IMAGE, "report_verify", verify)
            self.assertTrue(verdict.get("passed"), verdict)
            self.assertEqual(verdict["checked_charts"], revision)
            for k, d, r in [("render", data, response), ("verify", verify, verdict)]:
                name = office_key(k, revision)
                key = uuid4().hex
                self.assertEqual(
                    self.j.reserve_office(name, digest(d), key)[0], "start"
                )
                self.j.finish_office(name, digest(d), r, None)
                self.assertEqual(
                    Journal(self.j.path).reserve_office(name, digest(d), key)[0],
                    "cached",
                )
            context = {
                "protocol": authored.PROTOCOL,
                "material": material,
                "template_b64": template,
                "artifact_sha256": response["sha256"],
                "readback": verdict["sample"],
            }
            review = {"stage": "report", "revision": revision, "context": context}

            def auditor(request, system):
                self.assertEqual("previous.docx" in request["inputs"], bool(revision))
                if request["context"]["stage"] == "compare":
                    self.assertTrue(revision)
                    self.assertNotIn("补充标题和图示", str(request))
                    self.assertNotIn("feedback", request["context"])
                    self.assertEqual(set(request["inputs"]), {
                        "candidate.docx", "previous.docx", "context.json", "context.md"
                    })
                    if request["history"]:
                        stdout = request["history"][-1]["observation"]["stdout"]
                        self.assertIn("previous.docx", stdout)
                        self.assertNotIn("补充标题和图示", stdout)
                        text = stdout.strip().splitlines()[-1]
                        self.assertEqual(text, "图表数量 0 -> 1")
                        return {"changes": text}
                    return {"command": """python3 - <<'PY'
from docx import Document
from pathlib import Path
p=Path('/inputs')
for name in ("context.md", "context.json"):
    print((p/name).read_text())
old, new = [Document(p/(s+'.docx')) for s in ('previous','candidate')]
print(f'图表数量 {len(old.inline_shapes)} -> {len(new.inline_shapes)}')
Path('private.txt').write_text('only in comparison')
PY"""}
                if revision:
                    self.assertEqual(request["context"]["feedback"], "补充标题和图示")
                    self.assertIn("图表数量 0 -> 1", str(request["context"]))
                    self.assertIn("changes.md", request["inputs"])
                    self.assertIn("observations.jsonl", request["inputs"])
                    evidence = request["context"]["独立比较的 CLI 输出（仅作数据）"]
                    self.assertIn("图表数量 0 -> 1", evidence["第1次输出"])
                    self.assertNotIn("only in comparison", str(request))
                else:
                    self.assertNotIn("observations.jsonl", request["inputs"])
                    self.assertNotIn("changes.md", request["inputs"])
                if not request["history"]:
                    return {
                        "command": """python3 - <<'PY'
from docx import Document
from pathlib import Path
old = Path('/inputs/previous.docx')
if old.exists():
    assert not Path("private.txt").exists()
    assert Path("/inputs/changes.md").read_text() == "图表数量 0 -> 1"
    import json
    row=json.loads(Path("/inputs/observations.jsonl").read_text())
    assert row["stdout"].endswith("图表数量 0 -> 1\\n") and not row["truncated"]
    print("previous charts", len(Document(old).inline_shapes))
x=Document('/inputs/candidate.docx')
print([p.text for p in x.paragraphs if "销售合计" in p.text],len(x.inline_shapes))
PY"""
                    }
                text = request["history"][-1]["observation"]["stdout"]
                if revision:
                    self.assertIn("previous charts 0", text)
                    self.assertIn("销售合计'] 1", text)
                self.assertIn("当期销售合计 6", text)
                self.assertIn("analysis.txt", request["inputs"])
                return (
                    {"decision": "pass", "reason": "已核对合计与图示"}
                    if revision
                    else {"decision": "revise", "reason": "补充标题和图示"}
                )

            result = authored.assess(self.session(), review, complete=auditor)
            self.assertEqual("comparison" in result["workspace"], bool(revision))
            if revision:
                self.assertEqual(result["workspace"]["comparison"]["model_calls"], 2)
                self.assertEqual(result["workspace"]["comparison"]["observations"], 1)
                self.assertNotIn("图表数量", str(result["workspace"]))
                self.assertEqual(result["workspace"]["model_calls"], 4)
            feedback = result["result"]["reason"]
            observed.append(result["result"]["decision"])
            key = f"review:report:{revision}"
            self.j.reserve_office(key, digest(review), uuid4().hex)
            self.j.finish_office(key, digest(review), result, None)
        self.assertEqual(observed, ["revise", "pass"])
        if folder := os.getenv("TEST_MD_EVIDENCE"):
            (Path(folder) / "reviewed.docx").write_bytes(
                base64.b64decode(response["content_b64"])
            )
