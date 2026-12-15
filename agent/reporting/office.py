"""Office rendering and independent readback for trusted P4 report content."""

from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
import math
import re
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Inches
from docx.text.paragraph import Paragraph
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as SpreadsheetImage
from openpyxl.styles import Alignment, Font
from openpyxl.utils.cell import get_column_letter
from openpyxl.utils.units import pixels_to_EMU
from PIL import Image

from documents.parser import (
    MAX_CELLS, MAX_CELL_CHARS, MAX_IMAGE_PIXELS, MAX_INPUT_BYTES, MAX_ROWS, MAX_TABLES,
    OOXML_NS, ParseProblem, workbook_sheet_paths, worksheet_numerics,
)
from reporting.office_package import (
    WORD_NS, open_package, package_diagnostics, sheet_diagnostics, sheet_drawings,
    word_body, word_diagnostics, word_picture_paths, xml,
)
from reporting.office_template import inspect_template as inspect_template
from reporting.office_delivery import render_from_template as render_from_template, verify_template as verify_template

_FIELDS = ("claim_id", "verification_id", "metric", "value", "unit", "period", "scope")
_DEFAULT_HEADERS = ("Claim ID", "Verification ID", "Metric", "Value", "Unit", "Period", "Scope")
_DEFAULT_WIDTHS = (20, 22, 22, 26, 14, 17, 24)
_SHEET_TITLE = re.compile(r"[\[\]:*?/\\\x00-\x1f]")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
_XML_TEXT = re.compile(r"[\x00-\x08\x0b-\x0d\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_MAX_ERRORS = 180


def _headers(section):
    return tuple(section["headers"]) or _DEFAULT_HEADERS


def _widths(section):
    provided = tuple(section["column_widths"][:len(_FIELDS)])
    return provided + _DEFAULT_WIDTHS[len(provided):]


def _check_text(value, *, required=False):
    if not isinstance(value, str) or (required and not value.strip()):
        raise ParseProblem("invalid_report_text")
    if len(value) > MAX_CELL_CHARS or _XML_TEXT.search(value):
        raise ParseProblem("invalid_report_text")


def _chart_size(data):
    if not isinstance(data, bytes) or not data or len(data) > MAX_INPUT_BYTES:
        raise ParseProblem("invalid_chart")
    try:
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
            if image.format != "PNG" or width * height > MAX_IMAGE_PIXELS or getattr(image, "is_animated", False):
                raise ParseProblem("invalid_chart")
            image.verify()
    except Exception:
        raise ParseProblem("invalid_chart") from None
    return width, height


def _check_report(fmt, report, charts):
    if fmt not in {"docx", "xlsx"}:
        raise ParseProblem("unsupported_format")
    try:
        _check_text(report["title"], required=True)
        sections = report["sections"]
        if not 1 <= len(sections) <= MAX_TABLES:
            raise ParseProblem("section_limit", "limit")
        section_ids = set()
        chart_sizes = {}
        cell_count = 0
        for section in sections:
            _check_text(section["title"], required=True)
            _check_text(section["id"], required=True)
            if section["id"] in section_ids or type(section["level"]) is not int or section["level"] not in (1, 2, 3):
                raise ParseProblem("invalid_report_section")
            section_ids.add(section["id"])
            headers = _headers(section)
            if len(headers) != len(_FIELDS):
                raise ParseProblem("invalid_report_headers")
            for header in headers:
                _check_text(header, required=True)
            if any(type(width) not in (int, float) or not math.isfinite(width) or not 0 < width <= 255
                   for width in _widths(section)):
                raise ParseProblem("invalid_column_width")
            rows, notes = section["rows"], section["notes"]
            cell_count += (len(rows) + 1) * len(_FIELDS) + len(notes) + 2
            if cell_count > MAX_CELLS or len(rows) + len(notes) + 3 > MAX_ROWS:
                raise ParseProblem("report_cell_limit", "limit")
            for index, row in enumerate(rows, 1):
                for field in _FIELDS:
                    _check_text(row[field], required=field in {"claim_id", "verification_id", "metric", "value"})
                if row.get("rounding") == "verbatim":
                    point = report["delivery"]["points"][row["point"]]
                    if (point["kind"] != "document" or point["raw"] != row["value"]
                        or point["claim_id"] != row["claim_id"]
                        or point["verification_id"] != row["verification_id"]
                        or row["unit"] or section["chart_refs"] or section.get("total")):
                        raise ParseProblem("invalid_report_text")
                elif not _DECIMAL.fullmatch(row["value"]) or not Decimal(row["value"]).is_finite():
                    raise ParseProblem("invalid_report_number")
                if index > MAX_ROWS:
                    raise ParseProblem("report_cell_limit", "limit")
            for note in notes:
                _check_text(note, required=True)
            if len(section["chart_refs"]) != len(set(section["chart_refs"])):
                raise ParseProblem("invalid_chart")
            for ref in section["chart_refs"]:
                if ref not in charts:
                    raise ParseProblem("invalid_chart")
                if ref not in chart_sizes:
                    chart_sizes[ref] = _chart_size(charts[ref])
                if len(chart_sizes) > MAX_TABLES:
                    raise ParseProblem("chart_limit", "limit")
        return chart_sizes
    except ParseProblem:
        raise
    except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError):
        raise ParseProblem("invalid_report") from None


def _sheet_titles(sections):
    used = set()
    for index, section in enumerate(sections, 1):
        base = _SHEET_TITLE.sub(" ", section["title"]).strip(" '") or f"Section {index}"
        # Excel uses a 31-character sheet-tab name. The full heading is still
        # displayed in the worksheet and verified separately.
        name = base[:31].rstrip(" '")
        serial = 2
        while name.casefold() in used:
            suffix = f" ({serial})"
            name = base[:31 - len(suffix)].rstrip(" '") + suffix
            serial += 1
        used.add(name.casefold())
        yield name


def _render_docx(report, charts, chart_sizes):
    document = Document()
    document.add_heading(report["title"], level=0)
    for section in report["sections"]:
        document.add_heading(section["title"], level=section["level"])
        table = document.add_table(rows=1, cols=len(_FIELDS))
        table.style = "Table Grid"
        table.autofit = False
        widths = _widths(section)
        column_widths = [Inches(6.45 * width / sum(widths)) for width in widths]
        for column, width in zip(table.columns, column_widths, strict=True):
            column.width = width
        table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
        for cell, width, label in zip(table.rows[0].cells, column_widths, _headers(section), strict=True):
            cell.width = width
            cell.paragraphs[0].add_run(label).bold = True
        for item in section["rows"]:
            for cell, width, field in zip(table.add_row().cells, column_widths, _FIELDS, strict=True):
                cell.width = width
                cell.text = item[field]
        for note in section["notes"]:
            document.add_paragraph(note)
        for ref in section["chart_refs"]:
            width, height = chart_sizes[ref]
            document.add_picture(BytesIO(charts[ref]), width=Inches(min(6.3, 5.5 * width / height)))
    return document


def _cell_text(sheet, row, col, value):
    if value != "":
        cell = sheet.cell(row, col, value=value)
        # Force strings, including text beginning with '=' and decimals Excel
        # cannot store as numbers without dropping digits.
        cell.data_type = "s"
        return cell
    return sheet.cell(row, col)


def _xlsx_image_dimensions(width, height):
    scale = min(1, 680 / width, 440 / height)
    return max(1, math.floor(width * scale)), max(1, math.floor(height * scale))


def _sheet_chart_positions(section, chart_sizes):
    row = 5 + len(section["rows"]) + len(section["notes"])
    for ref in section["chart_refs"]:
        _, height = _xlsx_image_dimensions(*chart_sizes[ref])
        yield ref, row
        row += math.ceil(height / 20) + 2


def _render_xlsx(report, charts, chart_sizes):
    workbook = Workbook()
    workbook.remove(workbook.worksheets[0])
    for section, title in zip(report["sections"], _sheet_titles(report["sections"]), strict=True):
        sheet = workbook.create_sheet(title)
        sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(_FIELDS))
        sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(_FIELDS))
        _cell_text(sheet, 1, 1, report["title"]).font = Font(bold=True, size=18)
        _cell_text(sheet, 2, 1, section["title"]).font = Font(bold=True, size=16 - 2 * section["level"])
        for index, (header, width) in enumerate(zip(_headers(section), _widths(section), strict=True), 1):
            cell = _cell_text(sheet, 3, index, header)
            cell.font = Font(bold=True)
            cell.alignment = Alignment(wrap_text=True)
            sheet.column_dimensions[get_column_letter(index)].width = width
        for row, record in enumerate(section["rows"], 4):
            for column, field in enumerate(_FIELDS, 1):
                cell = _cell_text(sheet, row, column, record[field])
                if field == "value":
                    cell.number_format = "@"
        for row, note in enumerate(section["notes"], 4 + len(section["rows"])):
            sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=len(_FIELDS))
            _cell_text(sheet, row, 1, note).alignment = Alignment(wrap_text=True)
        for ref, row in _sheet_chart_positions(section, chart_sizes):
            if row > MAX_ROWS:
                raise ParseProblem("report_cell_limit", "limit")
            image = SpreadsheetImage(BytesIO(charts[ref]))
            image.width, image.height = _xlsx_image_dimensions(*chart_sizes[ref])
            sheet.add_image(image, f"A{row}")
        sheet.freeze_panes = "A4"
    return workbook


def _stable_package(raw: bytes, *, totals: dict[str,str] | None = None) -> bytes:
    result = BytesIO()
    with ZipFile(BytesIO(raw)) as source, ZipFile(result, "w") as output:
        for name in sorted(source.namelist()):
            data = source.read(name)
            if totals and name in totals:
                # Exactly one newly generated vertical SUM per supported sheet.
                value = totals[name].encode("ascii")
                if not re.fullmatch(rb"-?[0-9]+(?:\.[0-9]+)?", value):
                    raise ValueError("invalid_sum_cache")
                data, count = re.subn(
                    rb"(<f>SUM\([A-Z]+[0-9]+:[A-Z]+[0-9]+\)</f>)<v></v>",
                    lambda m: m[1] + b"<v>" + value + b"</v>", data,
                )
                if count != 1:
                    raise ValueError("invalid_sum_formula")
            if name == "docProps/core.xml":
                data = re.sub(
                    rb"(<dcterms:(?:created|modified)\b[^>]*>)[^<]*(</dcterms:(?:created|modified)>)",
                    rb"\g<1>2000-01-01T00:00:00Z\g<2>", data,
                )
            info = ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0))
            output.writestr(info, data, compress_type=ZIP_DEFLATED)
    return result.getvalue()


def render_report(fmt: str, report: dict, charts: dict[str, bytes]) -> bytes:
    """Create a fresh Office candidate from trusted fields and PNG assets."""
    chart_sizes = _check_report(fmt, report, charts)
    try:
        document = _render_docx(report, charts, chart_sizes) if fmt == "docx" else _render_xlsx(
            report, charts, chart_sizes,
        )
        out = BytesIO()
        document.save(out)
        raw = _stable_package(out.getvalue())
        if len(raw) > MAX_INPUT_BYTES:
            raise ParseProblem("output_limit", "limit")
        return raw
    except ParseProblem:
        raise
    except Exception:
        raise ParseProblem("report_render_failed") from None


class _Verification:
    def __init__(self, fmt, raw):
        self.raw = raw
        self.fmt = fmt
        self.errors = []
        self.sections = 0
        self.rows = 0
        self.charts = 0
        self.media_parts = set()

    def error(self, code, place=None, **fields):
        if len(self.errors) < _MAX_ERRORS:
            self.errors.append({"code": code, "location": place or {}, **fields})

    def chart(self, archive, path, payload, place):
        self.media_parts.add(path)
        expected = sha256(payload).digest()
        if not path.endswith(".png") or sha256(archive.read(path)).digest() != expected:
            self.error("chart_digest_mismatch", place)
        else:
            self.charts += 1

    def finish(self):
        return {
            "passed": not self.errors, "errors": self.errors, "format": self.fmt,
            "byte_size": len(self.raw), "sha256": sha256(self.raw).hexdigest(),
            "checked_sections": self.sections, "checked_rows": self.rows, "checked_charts": self.charts,
        }


def _verify_word_table(table, section, result, place):
    if isinstance(table, Paragraph):
        result.error("missing_table", place)
        return
    rows = table.rows
    if not rows or tuple(cell.text for cell in rows[0].cells) != _headers(section):
        result.error("table_header_mismatch", place)
    if len(rows) != len(section["rows"]) + 1:
        result.error("table_row_count_mismatch", place)
    for index, (row, expected) in enumerate(zip(list(rows)[1:], section["rows"]), 1):
        location = {**place, "row": index}
        if len(row.cells) != len(_FIELDS):
            result.error("table_width_mismatch", location)
            continue
        matched = True
        for cell, field in zip(row.cells, _FIELDS, strict=True):
            if cell.text != expected[field]:
                result.error("claim_field_mismatch", location, field=field)
                matched = False
        if matched:
            result.rows += 1


def _word_blocks(report):
    yield "title", "Title", report["title"], {}
    for index, section in enumerate(report["sections"], 1):
        place = {"section": index}
        yield "heading", f"Heading {section['level']}", section["title"], place
        yield "table", "", section, place
        for note, text in enumerate(section["notes"], 1):
            yield "note", "Normal", text, {**place, "note": note}
        for chart, ref in enumerate(section["chart_refs"], 1):
            yield "chart", "Normal", ref, {**place, "chart": chart}


def _verify_word(archive, raw, report, charts, result):
    body = word_body(archive)
    for item in word_diagnostics(body, candidate=True):
        result.error(item["code"], item["location"])
    if len(body.findall(WORD_NS + "sectPr")) != 1 or list(body)[-1].tag != WORD_NS + "sectPr":
        result.error("section_layout_mismatch")
    default_styles = xml(archive, "word/styles.xml").find(WORD_NS + "docDefaults")
    if default_styles is not None and any(
        next(default_styles.iter(WORD_NS + name), None) is not None
        for name in ("vanish", "webHidden", "specVanish")
    ):
        result.error("hidden_content")
    document = Document(BytesIO(raw))
    blocks = list(document.iter_inner_content())
    expected_blocks = list(_word_blocks(report))
    if len(blocks) != len(expected_blocks):
        result.error("document_block_count_mismatch")
    for block, (kind, style, expected, place) in zip(blocks, expected_blocks):
        if kind == "table":
            _verify_word_table(block, expected, result, place)
            continue
        if not isinstance(block, Paragraph):
            result.error(f"{kind}_mismatch", place)
            continue
        images = word_picture_paths(archive, block._p) if next(block._p.iter(WORD_NS + "drawing"), None) is not None else []
        paragraph_style = block.style.name if block.style is not None else ""
        if kind == "chart":
            if len(images) != 1 or block.text or paragraph_style != style:
                result.error("chart_placement_mismatch", place)
            else:
                result.chart(archive, images[0], charts[expected], place)
        elif block.text != expected or paragraph_style != style or images:
            result.error(f"{kind}_mismatch", place)
        elif kind == "heading":
            result.sections += 1


def _sheet_expected_cells(report_title, section):
    yield (1, 1), report_title, "title", {}
    yield (2, 1), section["title"], "heading", {}
    for col, text in enumerate(_headers(section), 1):
        yield (3, col), text, "header", {"column": col}
    for number, row in enumerate(section["rows"], 4):
        for col, field in enumerate(_FIELDS, 1):
            yield (number, col), row[field], "claim_field", {"row": number - 3, "field": field}
    for row, text in enumerate(section["notes"], 4 + len(section["rows"])):
        yield (row, 1), text, "note", {"row": row}


def _verify_sheet_cells(sheet, report_title, section, result, place):
    actual = {}
    sheet.reset_dimensions()
    for row_index, row in enumerate(sheet.iter_rows(), 1):
        for column, cell in enumerate(row, 1):
            if cell.value is not None:
                actual[row_index, column] = (cell.value, cell.data_type, cell.number_format)
    failed_rows = set()
    for coordinate, value, kind, fields in _sheet_expected_cells(report_title, section):
        expected = (value, "s") if value else ("", "s")
        val, dtype, number_format = actual.pop(coordinate, ("", "s", None))
        valid_format = fields.get("field") != "value" or not value or number_format == "@"
        if (val, dtype) != expected or not valid_format:
            result.error(f"{kind}_mismatch", place, **fields)
            if kind == "claim_field":
                failed_rows.add(fields["row"])
        elif kind == "heading":
            result.sections += 1
    for row, column in actual:
        result.error("unexpected_sheet_cell", {**place, "row": row, "column": column})
    result.rows += len(section["rows"]) - len(failed_rows)


def _verify_sheet_layout(root, section, result, place):
    expected_merges = {"A1:G1", "A2:G2"} | {
        f"A{row}:G{row}" for row in range(4 + len(section["rows"]), 4 + len(section["rows"]) + len(section["notes"]))
    }
    actual_merges = [node.get("ref") for node in root.iter(OOXML_NS + "mergeCell")]
    if sorted(str(item) for item in actual_merges) != sorted(expected_merges):
        result.error("merge_layout_mismatch", place)
    for item in root.iter(OOXML_NS + "row"):
        if not 1 <= int(item.get("r", "0")) <= MAX_ROWS:
            raise ParseProblem("invalid_sheet")
    columns = [(node.get("min"), node.get("max"), float(node.get("width", "0")))
               for node in root.iter(OOXML_NS + "col")]
    if columns != [(str(index), str(index), width) for index, width in enumerate(_widths(section), 1)]:
        result.error("column_layout_mismatch", place)


def _verify_sheet_charts(archive, path, root, section, charts, chart_sizes, result, place):
    drawing = sheet_drawings(archive, path, root, candidate=True)
    expected = list(_sheet_chart_positions(section, chart_sizes))
    if len(drawing) != len(expected):
        result.error("chart_count_mismatch", place)
    for index, (item, (ref, row)) in enumerate(zip(drawing, expected), 1):
        location = {**place, "chart": index}
        width, height = _xlsx_image_dimensions(*chart_sizes[ref])
        expected_extent = {"cx": pixels_to_EMU(width), "cy": pixels_to_EMU(height)}
        if item["position"] != {"row": row - 1, "col": 0, "rowOff": 0, "colOff": 0} or item["extent"] != expected_extent:
            result.error("chart_placement_mismatch", location)
        else:
            result.chart(archive, item["path"], charts[ref], location)


def _verify_xlsx(archive, raw, report, charts, chart_sizes, result):
    paths = workbook_sheet_paths(archive)
    expected_names = list(_sheet_titles(report["sections"]))
    package = xml(archive, "xl/workbook.xml")
    if list(paths) != expected_names:
        result.error("sheet_order_mismatch")
    if any(item.get("state", "visible") != "visible" for item in package.iter(OOXML_NS + "sheet")):
        result.error("hidden_content")
    if next(package.iter(OOXML_NS + "definedName"), None) is not None:
        result.error("unexpected_defined_name")
    if len(paths) > MAX_TABLES:
        raise ParseProblem("sheet_limit", "limit")
    workbook = load_workbook(BytesIO(raw), read_only=True, data_only=False, keep_vba=False, keep_links=False)
    try:
        for index, (sheet, section) in enumerate(zip(workbook.worksheets, report["sections"]), 1):
            place = {"section": index}
            path = paths[sheet.title]
            root = xml(archive, path)
            worksheet_numerics(archive, path)
            _verify_sheet_layout(root, section, result, place)
            for issue in sheet_diagnostics(root, index):
                result.error(issue["code"], issue["location"])
            _verify_sheet_cells(sheet, report["title"], section, result, place)
            _verify_sheet_charts(archive, path, root, section, charts, chart_sizes, result, place)
    finally:
        workbook.close()


def verify_report(fmt: str, raw: bytes, report: dict, charts: dict[str, bytes]) -> dict:
    """Check candidate bytes against the immutable content and verified images."""
    result = _Verification(fmt, raw)
    try:
        chart_sizes = _check_report(fmt, report, charts)
        with open_package(raw, fmt) as archive:
            for item in package_diagnostics(archive, fmt, candidate=True):
                result.error(item["code"], item["location"])
            if not result.errors:
                if fmt == "docx":
                    _verify_word(archive, raw, report, charts, result)
                else:
                    _verify_xlsx(archive, raw, report, charts, chart_sizes, result)
                media = {name for name in archive.namelist() if name.startswith(("word/media/", "xl/media/"))}
                if result.media_parts != media:
                    result.error("unreferenced_chart_media")
    except ParseProblem as error:
        result.error(error.code)
    except Exception:
        # Provide stable diagnostics without echoing candidate content.
        result.error("invalid_document")
    return result.finish()
