from copy import deepcopy
from io import BytesIO
import unittest
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Inches, Pt
from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.drawing.image import Image as WorkbookImage
from PIL import Image

from documents.parser import ParseProblem


def office():
    from reporting import office as module

    return module


def as_bytes(document):
    out = BytesIO()
    document.save(out)
    return out.getvalue()


def png(color="orange"):
    out = BytesIO()
    Image.new("RGB", (24, 14), color).save(out, format="PNG")
    return out.getvalue()


def rewrite_member(raw, name, transform):
    out = BytesIO()
    with ZipFile(BytesIO(raw)) as original, ZipFile(out, "w", compression=ZIP_DEFLATED) as changed:
        for entry in original.infolist():
            content = original.read(entry)
            changed.writestr(entry.filename, transform(content) if entry.filename == name else content)
    return out.getvalue()


def add_member(raw, name, content):
    out = BytesIO(raw)
    with ZipFile(out, "a") as archive:
        archive.writestr(name, content)
    return out.getvalue()


def blank_or_historical_docx(historical):
    doc = Document()
    doc.add_heading("Annual Performance", level=0)
    intro = doc.add_heading("Summary", level=1)
    intro.runs[0].font.name = "Arial"
    intro.runs[0].font.size = Pt(14)
    doc.add_heading("Results", level=2)
    header = doc.add_table(rows=2, cols=3)
    header.style = "Table Grid"
    header.columns[0].width = Inches(1.5)
    for cell, text in zip(header.rows[0].cells, ("Metric", "Value", "Unit")):
        cell.text = text
    if historical:
        doc.add_heading("Revenue grew unexpectedly", level=2)
        doc.add_paragraph("Historical result was 991234.25 and should remain private.")
        for cell, text in zip(header.rows[1].cells, ("Revenue", "991234.25", "EUR")):
            cell.text = text
    doc.add_picture(BytesIO(png()))
    return as_bytes(doc)


def blank_or_historical_xlsx(historical):
    book = Workbook()
    sheet = book.active
    sheet.title = "Results"
    sheet.merge_cells("A1:C1")
    sheet["A1"] = "Results"
    for index, header in enumerate(("Metric", "Value", "Unit"), 1):
        sheet.cell(2, index, header)
    sheet.column_dimensions["B"].width = 22
    sheet.add_image(WorkbookImage(BytesIO(png())), "E3")
    if historical:
        sheet.append(["Revenue", 991234.25, "EUR"])
        sheet["B3"].number_format = '#,##0.00'
        book.create_sheet("Revenue improved unexpectedly")["A1"] = "Prior performance improved."
    return as_bytes(book)


def trusted_report():
    columns = ["Claim", "Verification", "Metric", "Value", "Unit", "Period", "Scope"]
    row = {
        "claim_id": "claim-1",
        "verification_id": "verify-1",
        "metric": "Revenue",
        "value": "12345678901234567.8900",
        "unit": "EUR",
        "period": "2025-01",
        "scope": "=example",
    }
    return {
        "title": "Report",
        "sections": [
            {
                "id": "section-1",
                "title": "Results",
                "level": 1,
                "headers": columns,
                "column_widths": [16, 18, 20, 26, 12, 14, 15],
                "rows": [row],
                "notes": ["Verified from one claim."],
                "chart_refs": ["chart-a"],
            },
            {
                "id": "section-2",
                "title": "Results",
                "level": 2,
                "headers": columns,
                "column_widths": [],
                "rows": [{**row, "claim_id": "claim-2", "verification_id": "verify-2", "value": "0.00"}],
                "notes": [],
                "chart_refs": [],
            },
        ],
    }


class OfficeTests(unittest.TestCase):
    def test_docx_blank_and_historical_template_keep_layout_and_isolate_facts(self):
        for historical in (False, True):
            with self.subTest(historical=historical):
                result = office().inspect_template(
                    blank_or_historical_docx(historical), "docx",
                    "historical_report" if historical else "blank_template",
                )
                summary, results = result["sections"][:2]
                self.assertEqual((summary["title"], summary["level"], summary["position"]), ("Summary", 1, 1))
                self.assertEqual((results["title"], results["level"], results["position"]), ("Results", 2, 2))
                self.assertEqual(results["headers"], ["Metric", "Value", "Unit"])
                self.assertTrue(results["column_widths"])
                self.assertIn("Arial", repr(result["layout"]))
                self.assertTrue(result["sections"][-1]["chart_slots"])
                self.assertNotIn("991234", repr(result["sections"]))
                self.assertNotIn("grew unexpectedly", repr(result["sections"]))
                facts = repr(result["historical_facts"])
                self.assertEqual("991234.25" in facts, historical)
                self.assertEqual("grew unexpectedly" in facts, historical)

    def test_xlsx_blank_and_historical_template_keep_layout_and_isolate_facts(self):
        for historical in (False, True):
            with self.subTest(historical=historical):
                result = office().inspect_template(
                    blank_or_historical_xlsx(historical), "xlsx",
                    "historical_report" if historical else "blank_template",
                )
                section = result["sections"][0]
                self.assertEqual((section["title"], section["level"], section["position"]), ("Results", 1, 1))
                self.assertEqual(section["headers"], ["Metric", "Value", "Unit"])
                self.assertEqual(section["column_widths"][1], 22)
                self.assertIn("A1:C1", repr(result["layout"]))
                self.assertTrue(section["chart_slots"])
                self.assertNotIn("991234", repr(result["sections"]))
                self.assertNotIn("improved unexpectedly", repr(result["sections"]))
                facts = repr(result["historical_facts"])
                self.assertEqual("991234.25" in facts, historical)
                self.assertEqual("improved unexpectedly" in facts, historical)

    def test_unlabelled_blank_office_files_keep_reviewable_structure(self):
        for fmt, document in (("docx", Document()), ("xlsx", Workbook())):
            with self.subTest(fmt=fmt):
                result = office().inspect_template(as_bytes(document), fmt, "blank_template")
                self.assertEqual(len(result["sections"]), 1)
                self.assertEqual(result["sections"][0]["position"], 1)

    def test_unsupported_complex_template_objects_leave_diagnostics(self):
        doc = Document()
        doc.add_heading("Summary", level=1)
        doc.add_paragraph()._p.append(OxmlElement("w:fldSimple"))
        doc.sections[0].header.paragraphs[0].text = "Header"
        doc_table = doc.add_table(rows=1, cols=2)
        doc_table.cell(0, 0).merge(doc_table.cell(0, 1))
        result = office().inspect_template(as_bytes(doc), "docx", "blank_template")
        self.assertTrue({"unsupported_field", "unsupported_part", "unsupported_table_layout"}.issubset(
            {entry["code"] for entry in result["diagnostics"]}
        ))

        book = Workbook()
        book.active["A1"] = "Metric"
        book.active["A2"] = "=2+2"
        book.active["B3"].hyperlink = "https://example.invalid/"
        chart = BarChart()
        chart.add_data(Reference(book.active, min_col=1, min_row=1, max_row=2))
        book.active.add_chart(chart, "D4")
        result = office().inspect_template(as_bytes(book), "xlsx", "blank_template")
        self.assertTrue({"formula_skipped", "external_link_skipped", "unsupported_native_chart"}.issubset(
            {entry["code"] for entry in result["diagnostics"]}
        ))

    def test_invalid_and_active_templates_are_rejected_with_stable_codes(self):
        for raw, fmt, code in (
            (b"%PDF-none", "pdf", "unsupported_format"),
            (b"broken", "docx", "invalid_document"),
            (add_member(as_bytes(Workbook()), "xl/vbaProject.bin", b"macro"), "xlsx", "active_content_disallowed"),
        ):
            with self.subTest(fmt=fmt, code=code):
                with self.assertRaisesRegex(ParseProblem, f"^{code}$"):
                    office().inspect_template(raw, fmt, "blank_template")

    def test_candidate_round_trip_retains_exact_values_and_verified_image(self):
        report = trusted_report()
        charts = {"chart-a": png()}
        for fmt in ("docx", "xlsx"):
            with self.subTest(fmt=fmt):
                raw = office().render_report(fmt, report, charts)
                result = office().verify_report(fmt, raw, report, charts)
                self.assertTrue(result["passed"], result)
                self.assertEqual(result["checked_sections"], 2)
                self.assertEqual(result["checked_rows"], 2)
                self.assertEqual(result["checked_charts"], 1)
                if fmt == "docx":
                    self.assertEqual(Document(BytesIO(raw)).tables[0].cell(1, 3).text, "12345678901234567.8900")
                else:
                    book = load_workbook(BytesIO(raw))
                    self.assertEqual(len(book.sheetnames), 2)
                    self.assertEqual(book.worksheets[0]["D4"].value, "12345678901234567.8900")
                    self.assertEqual(book.worksheets[0]["G4"].data_type, "s")
                    self.assertIn("A1:G1", str(book.worksheets[0].merged_cells))

    def test_render_rejects_missing_or_non_png_chart(self):
        report = trusted_report()
        for fmt in ("docx", "xlsx"):
            with self.subTest(fmt=fmt):
                with self.assertRaisesRegex(ParseProblem, "^invalid_chart$"):
                    office().render_report(fmt, report, {})
                with self.assertRaisesRegex(ParseProblem, "^invalid_chart$"):
                    office().render_report(fmt, report, {"chart-a": b"not a png"})

    def test_each_visible_row_field_is_checked_by_independent_readback(self):
        report, charts = trusted_report(), {"chart-a": png()}
        for fmt in ("docx", "xlsx"):
            raw = office().render_report(fmt, report, charts)
            for idx, field in enumerate(report["sections"][0]["rows"][0]):
                with self.subTest(fmt=fmt, field=field):
                    if fmt == "docx":
                        doc = Document(BytesIO(raw))
                        doc.tables[0].cell(1, idx).text = "changed"
                        altered = as_bytes(doc)
                    else:
                        book = load_workbook(BytesIO(raw))
                        book.worksheets[0].cell(4, idx + 1, "changed")
                        altered = as_bytes(book)
                    result = office().verify_report(fmt, altered, report, charts)
                    self.assertFalse(result["passed"])
                    self.assertIn(field, repr(result["errors"]))

    def test_extra_data_missing_sections_and_corruption_are_rejected(self):
        report, charts = trusted_report(), {"chart-a": png()}
        for fmt in ("docx", "xlsx"):
            with self.subTest(fmt=fmt):
                raw = office().render_report(fmt, report, charts)
                if fmt == "docx":
                    doc = Document(BytesIO(raw))
                    heading = [p for p in doc.paragraphs if p.style.name == "Heading 2"][0]
                    parent = heading._p.getparent()
                    parent.remove(heading._p)
                    doc.add_paragraph("Unverified amount 12345")
                    altered = as_bytes(doc)
                else:
                    book = load_workbook(BytesIO(raw))
                    book.remove(book.worksheets[1])
                    book.worksheets[0]["H8"] = "Unverified amount 12345"
                    altered = as_bytes(book)
                self.assertFalse(office().verify_report(fmt, altered, report, charts)["passed"])
                self.assertFalse(office().verify_report(fmt, raw[:40], report, charts)["passed"])

    def test_formula_link_macros_hidden_values_and_changed_chart_are_rejected(self):
        report, charts = trusted_report(), {"chart-a": png()}
        for fmt in ("docx", "xlsx"):
            raw = office().render_report(fmt, report, charts)
            with ZipFile(BytesIO(raw)) as archive:
                path = next(name for name in archive.namelist() if "/media/" in name)
            variants = [
                rewrite_member(raw, path, lambda _: png("black")),
                add_member(raw, ("word" if fmt == "docx" else "xl") + "/vbaProject.bin", b"macro"),
            ]
            if fmt == "xlsx":
                book = load_workbook(BytesIO(raw))
                book.worksheets[0]["H8"] = "=SUM(1,2)"
                variants.append(as_bytes(book))
                book = load_workbook(BytesIO(raw))
                book.worksheets[0]["D4"].hyperlink = "https://example.invalid/"
                variants.append(as_bytes(book))
                book = load_workbook(BytesIO(raw))
                book.worksheets[0].row_dimensions[4].hidden = True
                variants.append(as_bytes(book))
                variants.append(rewrite_member(
                    raw, "xl/drawings/drawing1.xml",
                    lambda xml: xml.replace(b"<col>0</col>", b"<col>1</col>"),
                ))
                book = load_workbook(BytesIO(raw))
                book.worksheets[0]["D4"].number_format = ";;;"
                variants.append(as_bytes(book))
                variants.append(rewrite_member(
                    raw, "xl/drawings/drawing1.xml", lambda xml: xml.replace(b'cx="228600"', b'cx="0"'),
                ))
            else:
                variants.append(rewrite_member(
                    raw, "word/styles.xml", lambda xml: xml.replace(b"<w:rPrDefault><w:rPr>",
                                                                  b"<w:rPrDefault><w:rPr><w:vanish/>"),
                ))
                doc = Document(BytesIO(raw))
                doc.tables[0].cell(1, 3).paragraphs[0].runs[0].font.hidden = True
                variants.append(as_bytes(doc))
                doc = Document(BytesIO(raw))
                doc.sections[0].header.paragraphs[0].text = "Injected"
                variants.append(as_bytes(doc))
            for index, changed in enumerate(variants):
                with self.subTest(fmt=fmt, mutation=index):
                    self.assertNotEqual(changed, raw)
                    self.assertFalse(office().verify_report(fmt, changed, report, charts)["passed"])

    def test_reordered_sections_and_changed_verification_evidence_are_rejected(self):
        report, charts = trusted_report(), {"chart-a": png()}
        for fmt in ("docx", "xlsx"):
            raw = office().render_report(fmt, report, charts)
            bad = deepcopy(report)
            bad["sections"].reverse()
            self.assertFalse(office().verify_report(fmt, raw, bad, charts)["passed"])
            bad = deepcopy(report)
            bad["sections"][0]["rows"][0]["verification_id"] = "invalid"
            self.assertFalse(office().verify_report(fmt, raw, bad, charts)["passed"])


class TemplateDelivery(unittest.TestCase):
    def sample(self):
        from openpyxl.styles import Font
        from openpyxl.comments import Comment
        from openpyxl.formatting.rule import CellIsRule
        book = Workbook()
        ws=book.active
        ws.merge_cells("A1:B1")
        ws["A1"]="旧合计94820671"
        ws["A1"].comment=Comment("旧店94820671", "old")
        ws.append(["门店","实收额（万元）"])
        ws.column_dimensions["B"].width=23
        ws.row_dimensions[3].height=25
        for index in range(6):
            ws.append(["旧店94820671",94820671])
        ws["B3"].font=Font(b=True)
        ws["B3"].number_format='0.00'
        ws.conditional_formatting.add("B3:B8", CellIsRule(operator="lessThan",formula=["0"]))
        ws.append(["合计","=SUM(B3:B8)"])
        report=trusted_report()
        section=report["sections"][0]
        section["title"]="门店"
        section["chart_refs"]=[]
        section["headers"]=[]
        section["rows"]=[dict(section["rows"][0],scope=f"S{i}",label=f"S{i}",metric="实收额",
                                unit="万元",value=f"{i}.00",exact=str(i),places=2,point=f"p{i}")
                         for i in range(1,9)]
        section["columns"]=["门店","实收额（万元）"]
        section["total"]={"exact":"36","value":"36.00","unit":"万元","places":2}
        report["sections"]=[section]
        return as_bytes(book), report

    def test_six_to_eight_stores(self):
        src,report=self.sample()
        raw=office().render_from_template("xlsx",src,report,{})
        ws=load_workbook(BytesIO(raw)).active
        self.assertEqual(ws["B11"].value,"=SUM(B3:B10)")
        self.assertEqual(ws["B10"].value,8)
        self.assertEqual(load_workbook(BytesIO(raw),data_only=True).active["B11"].value,36)
        self.assertEqual(ws["B3"].style_id,ws["B10"].style_id)
        self.assertTrue(ws["B10"].font.bold)
        self.assertEqual(ws.row_dimensions[10].height,25)
        self.assertEqual(ws.column_dimensions["B"].width,23)
        self.assertIn("A1:B1",str(ws.merged_cells))
        self.assertIn("B3:B10",str(list(ws.conditional_formatting)))
        self.assertIsNone(ws["A1"].comment)
        self.assertTrue(office().verify_template("xlsx",raw,src,report,{})["passed"])

    def test_formula_requires_unambiguous_metric(self):
        src,report=self.sample()
        for row in report["sections"][0]["rows"]:
            row["metric"]="实收"
        with self.assertRaises(ParseProblem):
            office().render_from_template("xlsx",src,report,{})

    def test_document_evidence_is_literal_text(self):
        _,report=self.sample()
        s=report["sections"][0]
        del s["total"]
        row=s["rows"][0]
        s["rows"]=[row]
        row.update(value="=SUM(1,2)",rounding="verbatim",unit="",metric="经营记录")
        report["delivery"]={"points":{row["point"]:dict(kind="document",raw=row["value"],
                  claim_id=row["claim_id"],verification_id=row["verification_id"])}}
        src=as_bytes(Workbook())
        from hashlib import sha256
        report["delivery"]["source_sha256"]=sha256(src).hexdigest()
        raw=office().render_from_template("xlsx",src,report,{})
        cell=load_workbook(BytesIO(raw)).active["C2"]
        self.assertEqual((cell.value,cell.data_type),("=SUM(1,2)","s"))
        self.assertTrue(office().verify_template("xlsx",raw,src,report,{})["passed"])
        row["value"]="不同来源"
        with self.assertRaises(ParseProblem):
            office().render_from_template("xlsx",src,report,{})

    def test_wrong_cell_same_total(self):
        src,report=self.sample()
        raw=office().render_from_template("xlsx",src,report,{})
        book=load_workbook(BytesIO(raw))
        ws=book.active
        ws["B3"].value,ws["B4"].value=ws["B4"].value,ws["B3"].value
        self.assertFalse(office().verify_template("xlsx",as_bytes(book),src,report,{})["passed"])
        altered=rewrite_member(raw,"xl/worksheets/sheet1.xml",lambda b:b.replace(b"B3:B10",b"B3:B9"))
        self.assertFalse(office().verify_template("xlsx",altered,src,report,{})["passed"])

    def test_history_residue(self):
        _,report=self.sample()
        doc=Document()
        doc.sections[0].left_margin=Inches(1.6)
        doc.sections[0].header.paragraphs[0].text="旧店94820671"
        doc.sections[0].footer.paragraphs[0].text="旧结论94820671"
        doc.add_heading("旧封面94820671",0)
        doc.add_page_break()
        doc.add_heading("旧小结94820671",1)
        table=doc.add_table(rows=7,cols=2)
        table.style="Table Grid"
        table.cell(2,1).text="旧结论94820671"
        src=as_bytes(doc)
        raw=office().render_from_template("docx",src,report,{})
        new=Document(BytesIO(raw))
        self.assertEqual(new.sections[0].left_margin,Inches(1.6))
        self.assertEqual(new.tables[0].style.name,"Table Grid")
        self.assertEqual(len(new.tables[0].rows),10)
        with ZipFile(BytesIO(raw)) as z:
            self.assertFalse(any(b"94820671" in z.read(p) for p in z.namelist() if p.endswith(".xml")))
        self.assertTrue(office().verify_template("docx",raw,src,report,{})["passed"])
        dirty=add_member(raw,"word/charts/chart1.xml",b"<cache>94820671</cache>")
        self.assertFalse(office().verify_template("docx",dirty,src,report,{})["passed"])


    def test_refuse_hidden_formula_and_external_link(self):
        for change in ("hidden","foreign","link","range"):
            src,report=self.sample()
            book=load_workbook(BytesIO(src))
            ws=book.active
            if change=="hidden":
                book.create_sheet("old").sheet_state="hidden"
            if change=="foreign":ws["A6"]="=HYPERLINK(\"https://invalid.example\")"
            if change=="link":ws["B4"].hyperlink="https://invalid.example"
            if change=="range":ws["B9"]="=SUM(B4:B8)"
            with self.subTest(change=change),self.assertRaises(ParseProblem):
                office().render_from_template("xlsx",as_bytes(book),report,{})

    def test_percent_and_static_chart(self):
        _,report=self.sample()
        s=report["sections"][0]
        s.pop("total")
        s["chart_refs"]=["c"]
        from hashlib import sha256
        s["series"]={"c":["p1","p2"]}
        s["chart_digests"]={"c":sha256(png()).hexdigest()}
        s["rows"]=s["rows"][:2]
        for item,value in zip(s["rows"],("13.57","20.00"),strict=True):
            item.update(metric="达成率",exact=value,value=value,unit="%")
        book=Workbook()
        book.active.append(["门店","达成率"])
        book.active["B2"].number_format="0.00%"
        word=Document()
        t=word.add_table(rows=1,cols=2)
        t.cell(0,0).text="门店"
        t.cell(0,1).text="达成率"
        for fmt,src in (("xlsx",as_bytes(book)),("docx",as_bytes(word))):
            images={"c":png()}
            raw=office().render_from_template(fmt,src,report,images)
            out=office().verify_template(fmt,raw,src,report,images)
            self.assertTrue(out["passed"],out)
            self.assertEqual(out["layout"][0]["charts"][0]["values"],["13.57","20.00"])
            self.assertFalse(office().verify_template(fmt,raw,src,report,{"c":png("blue")})["passed"])
            if fmt=="xlsx":
                sheet=load_workbook(BytesIO(raw)).active
                self.assertEqual(sheet["B2"].value,.1357)
                self.assertEqual(sheet["B2"].number_format,"0.00%")
            else:
                self.assertEqual(Document(BytesIO(raw)).tables[0].cell(1,1).text,"13.57")

    def test_template_binding_and_value_precision(self):
        from hashlib import sha256
        src,report=self.sample()
        report["delivery"]={"source_sha256":sha256(src).hexdigest()}
        with self.assertRaises(ParseProblem):
            office().render_from_template("xlsx",as_bytes(Workbook()),report,{})
        section=report["sections"][0]
        for row in section["rows"]:
            row["value"]="0.01"
            row["exact"]="0.005"
        section["total"].update(exact="0.04",value="0.04")
        raw=office().render_from_template("xlsx",src,report,{})
        ws=load_workbook(BytesIO(raw)).active
        self.assertEqual(ws["B3"].value,.005)
        self.assertEqual(load_workbook(BytesIO(raw),data_only=True).active["B11"].value,.04)
        self.assertTrue(office().verify_template("xlsx",raw,src,report,{})["passed"])


if __name__ == "__main__":
    unittest.main()
