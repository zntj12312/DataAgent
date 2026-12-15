"""Render from a constrained projection of the authorized Office template, in AIO only."""

from copy import copy
from decimal import Decimal, localcontext
from hashlib import sha256
from io import BytesIO
import math
import re
from zipfile import ZipFile

from docx import Document
from docx.shared import Inches
from docx.oxml import OxmlElement
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as SheetImage
from openpyxl.utils import get_column_letter
from openpyxl.formatting.rule import CellIsRule
from PIL import Image, ImageDraw, ImageFont

from documents.parser import ParseProblem, MAX_INPUT_BYTES, MAX_ROWS, MAX_CELLS
from .office_package import (
    open_package,
    package_diagnostics,
    word_body,
    word_diagnostics,
    WORD_NS,
)

SUM = re.compile(r"=SUM\(([A-Z]+)([1-9]\d*):\1([1-9]\d*)\)", re.I)
SAFE_FONT = re.compile(r"[\w .-]{1,60}")
STANDARD = ["对象", "指标", "数值", "单位", "期间"]


def reject(reason="unsupported_template_layout"):
    raise ParseProblem(reason)


def _open(source, fmt, report):
    if (
        report.get("delivery")
        and report["delivery"]["source_sha256"] != sha256(source).hexdigest()
    ):
        reject("report_template_mismatch")
    with open_package(source, fmt) as package:
        issues = package_diagnostics(package, fmt)
        if any(i["code"] == "external_link_skipped" for i in issues):
            reject("external_link_skipped")
        if any(
            re.search(
                r"(activex|externalLinks|embeddings|vbaProject|pivot|queryTables|customUI|oleObject)",
                n,
                re.I,
            )
            for n in package.namelist()
        ):
            reject("active_content_disallowed")
        if fmt == "docx":
            bad = word_diagnostics(word_body(package))
            if any(
                x["code"]
                in {
                    "unsupported_field",
                    "unsupported_hyperlink",
                    "unsupported_embedded_object",
                    "unsupported_revision",
                    "hidden_content",
                    "unsupported_content_control",
                }
                for x in bad
            ):
                reject()
            return Document(BytesIO(source))
    book = load_workbook(BytesIO(source), keep_links=False)
    if book.defined_names or len(book.worksheets) != len(book.sheetnames):
        reject()
    for ws in book:
        if (
            ws.sheet_state != "visible"
            or ws.max_row > MAX_ROWS
            or ws.max_row * ws.max_column > MAX_CELLS
            or any(
                d.hidden
                for d in (*ws.row_dimensions.values(), *ws.column_dimensions.values())
            )
        ):
            reject()
        for cell in ws._cells.values():
            if cell.hyperlink or (
                cell.data_type == "f" and not SUM.fullmatch(str(cell.value))
            ):
                reject("unsupported_formula_or_link")
    return book


def _columns(labels, section):
    """Project only recognized header labels. Never reuse historical cells as data."""
    names = []
    for label in labels:
        label = str(label or "").strip()
        if re.fullmatch(
            r"对象|门店|地区|产品|品类|类别|分组|渠道|名称|Store|Group|Item",
            label,
            re.I,
        ):
            field = "label"
        elif label.lower() in ("metric", "指标", "指标名称"):
            field = "metric"
        elif label.lower() in ("period", "期间", "月份", "日期"):
            field = "period"
        elif label.lower() in ("unit", "单位"):
            field = "unit"
        elif label.lower() in ("value", "金额", "数值", "值", "数量") or any(
            label == r["metric"]
            or label
            in {r["metric"] + sep.format(r["unit"]) for sep in ("（{}）", "({})")}
            for r in section["rows"]
        ):
            field = "value"
        else:
            break
        names.append(field)
    if (
        len(names) != len(labels)
        or "value" not in names
        or not {"metric", "label", "period"}.intersection(names)
        or len(set(names)) != len(names)
        or (
            "label" not in names
            and len({r["label"] for r in section["rows"]}) > 1
            and not (
                "period" in names
                and all(r["label"] == r["period"] for r in section["rows"])
            )
        )
        or ("metric" not in names and len({r["metric"] for r in section["rows"]}) > 1)
    ):
        return list(
            zip(STANDARD, ["label", "metric", "value", "unit", "period"], strict=True)
        )
    labels = list(labels)
    units = {r["unit"] for r in section["rows"] if r["unit"]}
    col = names.index("value")
    if "unit" not in names and units:
        if len(units) > 1:
            return list(
                zip(
                    STANDARD,
                    ["label", "metric", "value", "unit", "period"],
                    strict=True,
                )
            )
        u = next(iter(units))
        if u not in labels[col]:
            labels[col] += f"（{u}）"
    return list(zip(labels, names, strict=True))


def _total(section):
    total = section.get("total")
    if total:
        with localcontext() as ctx:
            ctx.prec = 384
            if sum(Decimal(r["exact"]) for r in section["rows"]) != Decimal(
                total["exact"]
            ):
                reject("report_total_mismatch")
    return total


def _static_chart(section, ref, charts):
    # Only a bound, already verified artifact authorizes the corresponding series.
    if (
        ref not in charts
        or sha256(charts[ref]).hexdigest() != section["chart_digests"][ref]
    ):
        reject("invalid_chart")
    series = section["series"][ref]
    rows = {r["point"]: r for r in section["rows"]}
    points = [rows[k] for k in series]
    if (
        not 1 <= len(points) <= 30
        or len({(r["metric"], r["unit"]) for r in points}) != 1
    ):
        reject("invalid_chart")
    metric, unit = points[0]["metric"], points[0]["unit"]
    vals = [Decimal(r["value"]) for r in points]
    lo, hi = min(0, *vals), max(0, *vals)
    width = hi - lo or Decimal(1)

    def pos(v):
        return 86 + int(640 * (Decimal(v) - lo) / width)

    image = Image.new("RGB", (960, 66 + 34 * len(points)), "white")
    paint = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=17)
    base = pos(0)
    paint.line((base, 8, base, image.height - 30), fill="#49637D", width=2)
    legend = []
    for i, r in enumerate(points):
        y = 12 + 34 * i
        x = pos(vals[i])
        paint.rectangle((min(base, x), y, max(base, x), y + 21), fill="#087A80")
        paint.text((8, y), f"#{i + 1}", fill="#153C55", font=font)
        if paint.textlength(r["value"], font=font) > 205:
            reject("invalid_chart")
        paint.text((742, y), r["value"], fill="#153C55", font=font)
        legend.append(f"#{i + 1} {r['label']}")
    paint.text((base, image.height - 26), "0", fill="#153C55", font=font)
    data = BytesIO()
    image.save(data, format="PNG")
    caption = f"{metric}（{unit or '无量纲'}）  " + "  ".join(legend)
    if len(caption) > 1600:
        reject("invalid_chart")
    return (
        caption,
        data.getvalue(),
        dict(
            kind="static_bar",
            metric=metric,
            unit=unit,
            zero=base,
            points=series,
            values=[p["value"] for p in points],
            legend=legend,
            source_sha256=sha256(charts[ref]).hexdigest(),
            png_sha256=sha256(data.getvalue()).hexdigest(),
        ),
    )


def _style(source, cell):
    for attr in ("font", "alignment", "border", "fill"):
        setattr(cell, attr, copy(getattr(source, attr)))


def _text(cell, s):
    cell.value = s
    cell.data_type = "s"


def _number(cell, item, formula=None):
    val = Decimal(item["exact"])
    percent = item["unit"] == "%"
    if percent:
        val /= 100
    places = item["places"]
    if places is None:
        places = max(0, -Decimal(item["value"]).as_tuple().exponent)
    cell.number_format = (
        "0" + ("." + "0" * places if places else "") + ("%" if percent else "")
    )
    if (
        len(val.normalize().as_tuple().digits) > 15
        or places > 15
        or Decimal(str(float(val))) != val
    ):
        if formula:
            reject("inexact_total")
        _text(cell, item["value"] + ("%" if percent else ""))
        cell.number_format = "@"
    else:
        cell.value = formula or val


def _excel_layout(ws, section):
    # Locate the old table by its header, never by historic data values.
    start = next(
        (
            i
            for i in range(1, min(ws.max_row, 40) + 1)
            if sum(
                ws.cell(i, c).value is not None
                for c in range(1, min(ws.max_column, 32) + 1)
            )
            >= 2
        ),
        1,
    )
    labels = [ws.cell(start, c).value for c in range(1, min(ws.max_column, 32) + 1)]
    while labels and labels[-1] is None:
        labels.pop()
    cols = _columns(labels, section)
    total = None
    for cell in ws._cells.values():
        if cell.data_type != "f":
            continue
        match = SUM.fullmatch(str(cell.value))
        if (
            total
            or not match
            or not section.get("total")
            or cell.column > len(cols)
            or cols[cell.column - 1][1] != "value"
            or get_column_letter(cell.column) != match[1].upper()
            or int(match[2]) != start + 1
            or int(match[3]) != cell.row - 1
            or cell.row <= start + 1
        ):
            reject("unsupported_formula_or_link")
        total = cell.row
    return start, cols, total


def _sheet(ws, out, section, charts):
    from .office import _xlsx_image_dimensions

    start, cols, old_total = _excel_layout(ws, section)
    rows = section["rows"]
    end = start + len(rows)
    for c in range(1, len(cols) + 1):
        col = get_column_letter(c)
        w = ws.column_dimensions.get(col)
        out.column_dimensions[col].width = w.width if w and 2 <= w.width <= 120 else 22
    for rg in ws.merged_cells.ranges:
        if rg.max_row >= start or rg.max_col > len(cols):
            reject()
        out.merge_cells(str(rg))
    if start > 1:
        _text(out["A1"], section["title"])
        _style(ws["A1"], out["A1"])
    for i in range(start, end + 1):
        style_row = start if i == start else start + 1
        dim = ws.row_dimensions.get(style_row)
        if dim and dim.height:
            out.row_dimensions[i].height = dim.height
        for c, (title, key) in enumerate(cols, 1):
            cell = out.cell(i, c)
            _style(ws.cell(style_row, c), cell)
            if i == start:
                _text(cell, title)
            elif key == "value" and rows[i - start - 1].get("rounding") != "verbatim":
                _number(cell, rows[i - start - 1])
            else:
                _text(cell, rows[i - start - 1][key])
    for condition in ws.conditional_formatting:
        for area in condition.sqref.ranges:
            for rule in ws.conditional_formatting[condition]:
                if (
                    not rows
                    or area.min_row != start + 1
                    or area.max_col > len(cols)
                    or rule.type != "cellIs"
                    or not rule.formula
                    or any(
                        not re.fullmatch(r"-?\d+(?:\.\d+)?", v) for v in rule.formula
                    )
                ):
                    reject("unsupported_conditional_rule")
                dx = rule.dxf
                rule2 = CellIsRule(
                    operator=rule.operator,
                    formula=rule.formula,
                    stopIfTrue=rule.stopIfTrue,
                    font=copy(dx.font) if dx else None,
                    fill=copy(dx.fill) if dx else None,
                    border=copy(dx.border) if dx else None,
                )
                out.conditional_formatting.add(
                    f"{get_column_letter(area.min_col)}{start + 1}:{get_column_letter(area.max_col)}{end}",
                    rule2,
                )
    total = _total(section)
    formula = None
    if old_total and total:
        c = next(i for i, (_, key) in enumerate(cols, 1) if key == "value")
        col = get_column_letter(c)
        for j in range(1, len(cols) + 1):
            _style(ws.cell(old_total, j), out.cell(end + 1, j))
        _text(out.cell(end + 1, 1 if c != 1 else 2), "合计")
        formula = f"=SUM({col}{start + 1}:{col}{end})"
        if any(out.cell(i, c).data_type == "s" for i in range(start + 1, end + 1)):
            reject("inexact_total")
        _number(out.cell(end + 1, c), total, formula)
    note_at = end + 2
    for i, text in enumerate(section["notes"], note_at):
        _text(out.cell(i, 1), text)
        out.merge_cells(start_row=i, end_row=i, start_column=1, end_column=len(cols))
        from openpyxl.styles import Alignment

        out.cell(i, 1).alignment = Alignment(wrap_text=True, vertical="center")
        out.row_dimensions[i].height = min(400, 22 * math.ceil(len(text) / 28))
    pos = note_at + len(section["notes"]) + 1
    marks = []
    for ref in section["chart_refs"]:
        caption, data, meta = _static_chart(section, ref, charts)
        _text(out.cell(pos, 1), caption)
        chart = SheetImage(BytesIO(data))
        chart.width, chart.height = _xlsx_image_dimensions(chart.width, chart.height)
        out.add_image(chart, "A" + str(pos + 1))
        marks.append(dict(meta, cell="A" + str(pos + 1)))
        pos += math.ceil(chart.height / 20) + 3
    return dict(
        header=start, columns=cols, formula=formula, notes=note_at, charts=marks
    )


def _format_paragraph(out, src):
    if src is None:
        return
    out.alignment = src.alignment
    for attr in (
        "space_before",
        "space_after",
        "line_spacing",
        "page_break_before",
        "keep_with_next",
        "first_line_indent",
    ):
        setattr(out.paragraph_format, attr, getattr(src.paragraph_format, attr))
    if out.runs and src.runs:
        font = src.runs[0].font
        for attr in ("bold", "italic", "size", "underline"):
            setattr(out.runs[0].font, attr, getattr(font, attr))
        if font.name and SAFE_FONT.fullmatch(font.name):
            out.runs[0].font.name = font.name


def _word(src, report, charts):
    out = Document()
    if len(src.sections) != 1:
        reject()
    base = src.sections[0]
    dest = out.sections[0]
    for key in (
        "orientation",
        "page_height",
        "page_width",
        "left_margin",
        "right_margin",
        "top_margin",
        "bottom_margin",
        "header_distance",
        "footer_distance",
        "different_first_page_header_footer",
    ):
        setattr(dest, key, getattr(base, key))
    for name in ("Normal", "Title", "Heading 1", "Heading 2", "Heading 3"):
        if name in src.styles and name in out.styles:
            font = src.styles[name].font
            if font.name and SAFE_FONT.fullmatch(font.name):
                out.styles[name].font.name = font.name
            for attr in ("size", "bold", "italic"):
                setattr(out.styles[name].font, attr, getattr(font, attr))
    for key in ("header", "footer"):
        part = getattr(base, key)
        if not part.is_linked_to_previous and part.paragraphs:
            p = getattr(dest, key).paragraphs[0]
            p.add_run(report["title"] if key == "header" else "内部业务报告")
            _format_paragraph(p, part.paragraphs[0])
    # Only static header identification from an approved blank template can be carried forward.
    if (
        report.get("template_type") == "blank_template"
        and not base.header.is_linked_to_previous
    ):
        from documents.parser import DOC_REL_NS
        from .office_package import DRAWING_NS
        from .office import _chart_size

        for pic in base.header._element.iter(DRAWING_NS + "blip"):
            image = base.header.part.related_parts[pic.get(DOC_REL_NS + "embed")].blob
            _chart_size(image)
            dest.header.paragraphs[0].add_run().add_picture(
                BytesIO(image), width=Inches(0.75)
            )
            break
    cover = next((p for p in src.paragraphs if p.style.name == "Title"), None)
    _format_paragraph(out.add_heading(report["title"], 0), cover)
    headings = [p for p in src.paragraphs if p.style.name.startswith("Heading")]
    normal = next(
        (p for p in src.paragraphs if p.style.name == "Normal" and p.text.strip()), None
    )
    break_at = set()
    heading_index = 0
    for p in src.paragraphs:
        if p.style.name.startswith("Heading"):
            heading_index += 1
        if any(
            b.get(WORD_NS + "type") == "page" for b in p._element.iter(WORD_NS + "br")
        ):
            break_at.add(heading_index)
    layouts = []
    for idx, s in enumerate(report["sections"]):
        index = s.get("source_index")
        if index is None:
            index = idx
        if index in break_at:
            out.add_page_break()
        _format_paragraph(
            out.add_heading(s["title"], level=s["level"]),
            headings[index] if index < len(headings) else None,
        )
        first_note = len(out.paragraphs)
        for note in s["notes"]:
            _format_paragraph(out.add_paragraph(note), normal)
        ti = s.get("table_index", index)
        old = src.tables[ti] if ti is not None and ti < len(src.tables) else None
        labels = [c.text for c in old.rows[0].cells] if old and old.rows else []
        cols = _columns(labels, s)
        table = out.add_table(rows=1, cols=len(cols))
        style = old.style.name if old and old.style else "Table Grid"
        table.style = style if style in out.styles else "Table Grid"
        table.autofit = False
        table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
        for c, (label, key) in enumerate(cols):
            width = old.columns[c].width if old and c < len(old.columns) else None
            table.columns[c].width = width or Inches(6.2 / len(cols))
            cell = table.cell(0, c)
            cell.text = label
            if old and c < len(labels):
                _format_paragraph(cell.paragraphs[0], old.cell(0, c).paragraphs[0])
        for record in s["rows"]:
            for c, (cell, (_, key)) in enumerate(
                zip(table.add_row().cells, cols, strict=True)
            ):
                cell.text = record[key]
                if old and len(old.rows) > 1 and c < len(labels):
                    _format_paragraph(cell.paragraphs[0], old.cell(1, c).paragraphs[0])
        if _total(s):
            cells = table.add_row().cells
            col = next(i for i, (_, key) in enumerate(cols) if key == "value")
            cells[0 if col else 1].text = "合计"
            cells[col].text = s["total"]["value"]
            for i, (_, key) in enumerate(cols):
                if key == "unit":
                    cells[i].text = s["total"]["unit"]
        marks = []
        for ref in s["chart_refs"]:
            caption, data, meta = _static_chart(s, ref, charts)
            out.add_paragraph(caption)
            out.add_picture(BytesIO(data), width=Inches(6))
            marks.append(dict(meta, paragraph=len(out.paragraphs)))
        layouts.append(dict(columns=cols, charts=marks, note_offset=first_note))
    return out, layouts


def _create(fmt, source, report, charts):
    from .office import _check_report, _sheet_titles, _stable_package

    _check_report(fmt, report, charts)
    original = _open(source, fmt, report)
    if fmt == "docx":
        document, layout = _word(original, report, charts)
    else:
        document = Workbook()
        document.remove(document.active)
        layout = []
        for i, (title, s) in enumerate(
            zip(_sheet_titles(report["sections"]), report["sections"], strict=True)
        ):
            index = s.get("source_index")
            index = i if index is None else index
            ws = (
                original.worksheets[index]
                if index < len(original.worksheets)
                else Workbook().active
            )
            layout.append(_sheet(ws, document.create_sheet(title), s, charts))
    out = BytesIO()
    document.save(out)
    totals = {}
    if fmt == "xlsx":
        for i, meta in enumerate(layout, 1):
            if meta["formula"]:
                total = report["sections"][i - 1]["total"]
                val = Decimal(total["exact"])
                if total["unit"] == "%":
                    val /= 100
                totals[f"xl/worksheets/sheet{i}.xml"] = format(val, "f")
    data = _stable_package(out.getvalue(), totals=totals)
    if len(data) > MAX_INPUT_BYTES:
        reject("output_limit")
    return data, layout


def render_from_template(fmt, source, report, charts):
    try:
        return _create(fmt, source, report, charts)[0]
    except ParseProblem:
        raise
    except Exception:
        raise ParseProblem("report_render_failed") from None


def _read_cells(fmt, raw, report, layout, result):
    doc = (
        Document(BytesIO(raw))
        if fmt == "docx"
        else load_workbook(BytesIO(raw), keep_links=False)
    )
    pages = doc.tables if fmt == "docx" else doc.worksheets
    cached = None
    if fmt == "xlsx" and any(m["formula"] for m in layout):
        cached = load_workbook(BytesIO(raw), data_only=True, keep_links=False)
    for i, (s, meta, page) in enumerate(
        zip(report["sections"], layout, pages, strict=True)
    ):
        cols = meta["columns"]
        for j, record in enumerate(s["rows"], 1):
            for col, (_, field) in enumerate(cols, 1):
                if fmt == "docx":
                    good = page.rows[j].cells[col - 1].text == record[field]
                else:
                    cell = page.cell(meta["header"] + j, col)
                    if field == "value":
                        scale = 100 if record["unit"] == "%" else 1
                        if cell.data_type == "n":
                            good = Decimal(str(cell.value)) * scale == Decimal(
                                record["exact"]
                            ) and (("%" in cell.number_format) == (scale == 100))
                        else:
                            good = cell.data_type == "s" and cell.value == record[
                                field
                            ] + ("%" if scale == 100 else "")
                    else:
                        good = (cell.value or "") == record[
                            field
                        ] and cell.data_type != "f"
                if not good:
                    result.error(
                        "claim_field_mismatch", dict(section=i, row=j, column=col)
                    )
            result.rows += 1
        if fmt == "xlsx":
            if meta["formula"]:
                c = next(i for i, (_, field) in enumerate(cols, 1) if field == "value")
                first = meta["header"] + 1
                last = first + len(s["rows"]) - 1
                letter = get_column_letter(c)
                if (
                    page.cell(last + 1, c).value
                    != f"=SUM({letter}{first}:{letter}{last})"
                ):
                    result.error("incorrect_sum_range")
                with localcontext() as ctx:
                    ctx.prec = 384
                    total = sum(
                        Decimal(str(page.cell(r, c).value))
                        for r in range(first, last + 1)
                    )
                    saved = cached.worksheets[i].cell(last + 1, c).value
                    if saved is None or Decimal(str(saved)) != total:
                        result.error("incorrect_sum_cache")
                    if s["total"]["unit"] == "%":
                        total *= 100
                    if total != Decimal(s["total"]["exact"]):
                        result.error("incorrect_sum")
            notes = [page.cell(meta["notes"]+j,1).value for j in range(len(s["notes"]))]
        else:
            offset=meta["note_offset"]
            notes=[p.text for p in doc.paragraphs[offset:offset+len(s["notes"])]]
            if s.get("total"):
                c = next(i for i, (_, field) in enumerate(cols) if field == "value")
                if page.rows[-1].cells[c].text != s["total"]["value"]:
                    result.error("incorrect_sum")
        if notes != s["notes"]:
            result.error("note_mismatch")
        else:
            meta["paragraphs"]=notes
        result.charts += len(meta["charts"])
        result.sections += 1


def verify_template(fmt, raw, source, report, charts):
    """New process. Compare every populated cell to evidence, then all OOXML parts to a clean projection."""
    from .office import _Verification

    result = _Verification(fmt, raw)
    layout = []
    try:
        with open_package(raw, fmt) as actual:
            if any(
                i["code"] == "external_link_skipped"
                for i in package_diagnostics(actual, fmt)
            ):
                reject("external_link_skipped")
            expected, layout = _create(fmt, source, report, charts)
            with ZipFile(BytesIO(expected)) as clean:
                if set(actual.namelist()) != set(clean.namelist()):
                    result.error("unexpected_part")
                else:
                    for path in clean.namelist():
                        if actual.read(path) != clean.read(path):
                            result.error("template_content_mismatch")
            if not result.errors or all(
                e["code"] == "template_content_mismatch" for e in result.errors
            ):
                _read_cells(fmt, raw, report, layout, result)
    except Exception:
        result.error("invalid_document")
    return result.finish() | {
        "layout": layout,
        "template_sha256": sha256(source).hexdigest(),
        "visual_check": "not_run",
        "render_mode": "safe_style_projection",
    }


def verify_authored(fmt, raw, source):
    """Read the actual package in AIO. Business and layout judgments belong to the reviewer."""
    from .office import _chart_size
    from .office_package import xml, sheet_diagnostics, sheet_drawings, word_picture_paths, OOXML_NS

    try:
        with open_package(raw, fmt) as package:
            if package_diagnostics(package, fmt, candidate=True):
                reject("unsafe_package")
            images = set()
            for name in package.namelist():
                if name.endswith(".png"):
                    _chart_size(package.read(name))
                    images.add(name)
                if not name.endswith((".xml", ".rels")):
                    continue
                root = xml(package, name)
                for node in root.iter():
                    local = node.tag.rpartition("}")[2].lower()
                    if local in {"instrtext", "fldsimple", "fldchar", "altchunk", "oleobject", "object",
                                 "hyperlink", "hyperlinks", "externalreferences", "externalreference",
                                 "ddelink", "externalbook", "f", "formula", "definedname", "connection",
                                 "attachedtemplate", "webpublishobjects", "olelink"}:
                        reject("unsafe_element")
                    if local == "relationship":
                        target = node.get("Target", "")
                        if (node.get("TargetMode", "Internal") != "Internal"
                                or re.search(r"[:\\%\x00-\x20]|^//", target)
                                or node.get("Type", "").rsplit("/",1)[-1].lower() in
                                {"externallink", "oleobject", "hyperlink", "attachedtemplate", "package"}):
                            reject("unsafe_relationship")
            count = 0
            samples = []  # Bounded readback for the independent reviewer.
            seen = set()

            def record(text):
                nonlocal count
                if text.strip():
                    count += 1
                    if len(samples) < 8:
                        samples.append(text[:200])

            if fmt == "docx":
                body = word_body(package)
                if word_diagnostics(body, candidate=True):
                    reject("unsupported_word_content")
                for block in body:
                    seen.update(word_picture_paths(package, block))
                for p in body.iter(WORD_NS + "p"):
                    record("".join(n.text or "" for n in p.iter(WORD_NS + "t")))
                Document(BytesIO(raw))
            else:
                book = load_workbook(BytesIO(raw), read_only=True, keep_links=False)
                if any(sheet.sheet_state != "visible" for sheet in book.worksheets):
                    book.close()
                    reject("hidden_sheet")
                try:
                    for index, ws in enumerate(book.worksheets, 1):
                        path = ws._worksheet_path.lstrip("/")
                        table = xml(package, path)
                        if sheet_diagnostics(table, index):
                            reject("unsupported_sheet_content")
                        seen.update(d["path"] for d in sheet_drawings(package, path, table, candidate=True))
                        # Walk physical XML cells, not a possibly enormous declared rectangular range.
                        for cell in table.iter(OOXML_NS + "c"):
                            record("".join(cell.itertext()))
                finally:
                    book.close()
            if not count or seen != images:
                reject("empty_or_unbound")
        return {"passed": True, "render_mode": "model-cli.v2", "sha256": sha256(raw).hexdigest(),
                "template_sha256": sha256(source).hexdigest(), "byte_size": len(raw),
                "readback_items": count, "checked_charts": len(images), "sample": samples}
    except Exception:
        return {"passed": False, "errors": ["unsafe_or_invalid_office"]}
