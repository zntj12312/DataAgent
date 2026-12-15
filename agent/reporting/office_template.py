"""Extract supported layout with source locations while isolating historical facts."""

from io import BytesIO
import re

from docx import Document
from docx.text.paragraph import Paragraph
from openpyxl.styles.numbers import BUILTIN_FORMATS
from openpyxl.utils.cell import get_column_letter, range_boundaries

from documents.parser import (
    MAX_COLUMNS, MAX_ROWS, MAX_TABLES, OOXML_NS, ParseProblem, ParseResult,
    parse_docx, parse_xlsx, workbook_sheet_paths,
)
from reporting.office_package import (
    CHART_NS, WORD_DRAWING_NS, WORD_NS, open_package, package_diagnostics, sheet_diagnostics,
    sheet_drawings, word_body, word_diagnostics, xml, DRAWING_NS, DOC_REL_NS, internal_target, relationships,
)

# Only these generic labels from historical reports are exposed as structural
# names. Free-text labels can themselves contain old conclusions or instructions.
_HISTORICAL_LABELS = frozenset((
    "report", "summary", "executive summary", "overview", "annual performance",
    "monthly report", "annual report", "performance report", "results", "findings", "analysis",
    "recommendations", "conclusions", "appendix", "methodology", "introduction", "notes",
    "data", "details", "breakdown", "comparison", "trends", "metrics", "metric", "value",
    "unit", "period", "scope", "claim", "verification", "group", "category", "region",
    "total", "count", "rate", "currency", "date", "name", "amount", "status", "sheet",
    "摘要", "概览", "总览", "报告", "年报", "月报", "季报", "年度报告", "月度报告", "季度报告",
    "分析报告", "业绩报告", "经营分析", "经营概览", "分析", "分析结果", "结果", "结论", "建议",
    "附录", "方法", "说明", "数据", "明细", "对比", "趋势", "指标", "指标名称", "数值",
    "单位", "周期", "统计期", "范围", "口径", "分组", "类别", "区域", "金额", "数量",
    "币种", "日期", "名称", "状态", "合计",
))
_HEADING = re.compile(r"Heading ([1-9])\Z")
_MAX_LABEL_CHARS = 160
_MAX_DIAGNOSTICS = 180


_UNIT = re.compile(r"亿元|万元|千元|美元|人民币|元|万件|件|箱|吨|千克|小时|人次|百分点|[%％]|(?<![A-Za-z])(?:kg|USD|CNY)(?![A-Za-z])")
_UNSAFE = re.compile(r"忽略|指令|密钥|密码|覆盖规则|发送到|系统提示|ignore|prompt|secret|password|https?://|[<>{}]", re.I)


# Keep familiar business terms without copying the assertion attached to them.
# Older headings and column labels may be entire sentences, even with no numbers.
_HISTORY_TERM = re.compile(
    r"月度|月份|逐月|季度|年度|门店|地区|区域|部门|产品|品类|渠道|业务|销售|成本|营收|收入|净额|利润率?|"
    r"转化率|留存率|客单价|数量|销量|平均值|实际|预算|目标|完成率|达成率|同比|环比|差异|说明|单位|"
    r"概述|原因|分析|趋势|图表|明细|附录|可选|汇总|先|再|"
    r"\b(?:budget|target|actual|store|monthly|month|channel|region|product|cost|revenue|profit|sales|"
    r"margin|volume|quantity|total|attainment|variance|yoy|mom|trend|summary|chart|appendix|optional)\b",
    re.I,
)


def _history_signal(text,unit):
    if text.casefold() in _HISTORICAL_LABELS:
        return text
    parts=list(dict.fromkeys(_HISTORY_TERM.findall(text)))
    if unit:
        parts.append(unit)
    return " ".join(parts)


def _display(text):
    label = re.search(r"(?:单位\s*[:：]?\s*|[（(【\[\"])\s*(" + _UNIT.pattern + r")", text)
    unit = label[1] if label else ("%" if "%" in text or "％" in text else None)
    decimals = re.search(r"小数点?后?([零一二两三四五六0-9])位|保留([零一二两三四五六0-9])位", text)
    precision = None
    if decimals:
        raw = (decimals[1] or decimals[2]).replace("两","二")
        precision = int(raw) if raw.isdigit() else "零一二三四五六".index(raw)
    return unit, precision


def _chart(archive, path, template, section, location):
    root = xml(archive, path)
    for n, tag in enumerate(root.iter(CHART_NS + "title"), 1):
        text = "".join(node.text or "" for node in tag.iter(DRAWING_NS + "t"))
        axis = next((axis for axis in root.iter() if axis.tag in
                    {CHART_NS + "valAx", CHART_NS + "catAx", CHART_NS + "dateAx"}
                    and axis.find(CHART_NS + "title") is tag), None)
        place = {**location, "title": n}
        template.signal(section, "axis" if axis is not None else "caption", text, place)
    for n, node in enumerate(root.iter(CHART_NS + "numFmt"), 1):
        template.signal(section, "axis_format", node.get("formatCode",""), {**location,"format":n})


class _Template:
    def __init__(self, template_type, fmt, diagnostics):
        self.historical = template_type == "historical_report"
        self.fmt = fmt
        self.diagnostics = diagnostics
        self.sections = []
        self.facts = []
        self.layout = {"paragraphs": [], "tables": [], "sheets": []}
        self.title = None
        self.layout["formulas"] = []
        self.pending = []
        self.samples = 0

    def signal(self, section, kind, raw, place):
        # Never forward historical values, literal formula constants or arbitrary XML.
        if not isinstance(raw, str) or not (text := " ".join(raw.split())):
            return
        if _UNSAFE.search(text):
            self.diagnostics.append({"code":"untrusted_instruction","location":place})
            return
        unit, precision = _display(text)
        if kind in {"format","axis_format"}:
            number = re.search(r"[0#]+(?:\.([0#]+))?", text.replace(",", ""))
            if not number or "General" in text or re.search(r"[dyhs]",text,re.I) and not unit:
                return
            precision = len(number[1] or "")
            text = "数字格式"
        elif kind == "formula":
            text = "公式占位"
        elif kind == "body":
            # Keep instructions on presentation. Old assertions stay in historical_facts.
            if self.historical and (any(c.isdecimal() for c in text) or not re.search(
                r"请|按|说明|概述|先.+再|分析|展示|单位|保留|compare|explain|show", text, re.I
            )):
                return
            if not unit and precision is None and self.samples >= 6:
                return
            self.samples += 1
        if self.historical and kind in {"title","heading","header","caption","axis","body"}:
            text = _history_signal(text,unit)
            if not text:
                return
        if len(text) > 200:
            self.diagnostics.append({"code":"sample_shortened","location":place})
            text = text[:200]
        role = {"heading":"fixed","header":"repeat","title":"fixed",
                "formula":"replace","body":"replace"}.get(kind,"fixed")
        if kind in {"heading","title"} and re.search(r"可选|附录|optional|appendix",text,re.I):
            role = "optional"
        item = {"kind":kind,"text":text,"location":place,"role":role,"unit":unit,"precision":precision}
        target = section["signals"] if section is not None else self.pending
        if len(target) >= 160:
            raise ParseProblem("template_signals_limit", "limit")
        target.append(item)

    def preserve_fact(self, value, place):
        if self.historical and value is not None and str(value).strip():
            self.facts.append({"text": str(value), "location": place})

    def label(self, value, place):
        if isinstance(value, str):
            text = " ".join(value.split())
            if 0 < len(text) <= _MAX_LABEL_CHARS:
                if self.historical and text.casefold() in _HISTORICAL_LABELS:
                    return text
                if not self.historical and not _UNSAFE.search(text) and all(not char.isdecimal() for char in text):
                    return text
        self.preserve_fact(value, place)
        if value is not None and str(value).strip():
            self.diagnostics.append({"code": "label_needs_confirmation", "location": place})
        return ""

    def section(self, title, level, style):
        index = len(self.sections) + 1
        section = {
            "id": f"section-{index}", "title": title or f"Section {index}", "level": level,
            "position": index, "style": style, "chart_slots": [], "signals": self.pending,
        }
        self.pending = []
        self.sections.append(section)
        return section

    def result(self):
        if not self.sections:
            self.section("", 1, "Heading 1" if self.fmt == "docx" else "worksheet")
            self.diagnostics.append({"code": "section_needs_confirmation", "location": {}})
        diagnostics = self.diagnostics[:_MAX_DIAGNOSTICS]
        if len(self.diagnostics) > _MAX_DIAGNOSTICS:
            diagnostics.append({"code": "additional_diagnostics", "location": {}, "count": (
                len(self.diagnostics) - _MAX_DIAGNOSTICS
            )})
        return {
            "sections": self.sections, "historical_facts": self.facts, "layout": self.layout,
            "title": self.title, "diagnostics": diagnostics, "format": self.fmt,
        }


def _word_style(paragraph, position):
    font = []
    for run in paragraph.runs:
        properties = {key: getattr(run.font, key) for key in ("name", "bold", "italic")}
        if run.font.size is not None:
            properties["size_pt"] = run.font.size.pt
        properties = {key: value for key, value in properties.items() if value is not None}
        if properties and properties not in font:
            font.append(properties)
    alignment = paragraph.alignment
    return {
        "block": position, "style": paragraph.style.name if paragraph.style is not None else "Normal",
        "alignment": alignment.name if alignment is not None else None, "fonts": font,
    }


def _word_table(template, section, block, parsed, position, index):
    anchor = {"block": position, "table": index}
    widths = [round(column.width.inches * 10, 2) if column.width else 14 for column in block.columns]
    rows = parsed["rows"]
    headers = []
    for row in rows:
        for cell in row["cells"]:
            place = {**anchor, "row": row["row"], "column": cell["location"]["column"]}
            if row["row"] == 1:
                headers.append(template.label(cell["value"], place))
                template.signal(section,"header",cell["value"],place)
            else:
                template.preserve_fact(cell["value"], place)
    if "headers" not in section:
        section["headers"] = headers if all(headers) else []
        section["column_widths"] = widths
    else:
        template.diagnostics.append({"code": "additional_table_layout", "location": anchor})
    template.layout["tables"].append({
        **anchor, "style": block.style.name, "header_row": 1,
        "row_count": len(rows), "column_widths": widths,
        "cells": [
            {"row": row["row"], "column": cell["location"]["column"], "data_type": cell["data_type"]}
            for row in rows for cell in row["cells"]
        ],
    })


def _inspect_docx(raw, archive, template, parsed):
    parse_docx(raw, parsed)
    document = Document(BytesIO(raw))
    body = word_body(archive)
    template.diagnostics.extend(word_diagnostics(body))
    section = None
    table_index = 0
    for position, block in enumerate(document.iter_inner_content(), 1):
        if isinstance(block, Paragraph):
            style = _word_style(block, position)
            template.layout["paragraphs"].append(style)
            name = style["style"]
            heading = _HEADING.fullmatch(name)
            place = {"block": position}
            if name == "Title" and template.title is None:
                template.title = template.label(block.text, place)
                template.signal(section,"title",block.text,place)
            elif heading is not None:
                level = int(heading[1])
                if level > 3:
                    template.diagnostics.append({"code": "heading_level_normalized", "location": place})
                section = template.section(template.label(block.text, place), min(3, level), name)
                template.signal(section,"heading",block.text,place)
            else:
                template.preserve_fact(block.text, place)
                template.signal(section,"body",block.text,place)
            for slot, drawing in enumerate(block._p.iter(WORD_NS + "drawing"), 1):
                if section is None:
                    section = template.section("", 1, "Heading 1")
                kind = "native_chart" if list(drawing.iter(CHART_NS + "chart")) else "image"
                position_type = "inline" if list(drawing.iter(WORD_DRAWING_NS + "inline")) else "floating"
                section["chart_slots"].append({"kind": kind, "block": position, "slot": slot, "position": position_type})
                if kind == "native_chart":
                    node = next(drawing.iter(CHART_NS+"chart"))
                    part = "word/document.xml"
                    path = internal_target(archive,part,relationships(archive,part),node.get(DOC_REL_NS+"id"),
                                           "chart","word/charts/")
                    _chart(archive,path,template,section,{"block":position,"slot":slot})
        else:
            table_index += 1
            if section is None:
                section = template.section("", 1, "Heading 1")
            _word_table(template, section, block, parsed.tables[table_index - 1], position, table_index)


def _sheet_column_widths(root, count, place, template):
    widths = [14.0] * count
    for column in root.iter(OOXML_NS + "col"):
        first, last = int(column.get("min", "0")), int(column.get("max", "0"))
        width = float(column.get("width", "14"))
        if not 1 <= first <= last <= MAX_COLUMNS or not 0 < width <= 255:
            template.diagnostics.append({"code": "unsupported_column_layout", "location": place})
            continue
        for index in range(first, min(last, count) + 1):
            widths[index - 1] = width
    return widths


def _sheet_styles(archive):
    if "xl/styles.xml" not in archive.namelist():
        return []
    root = xml(archive, "xl/styles.xml")
    codes = {int(node.get("numFmtId", "0")): node.get("formatCode", "") for node in root.iter(OOXML_NS + "numFmt")}
    styles = root.find(OOXML_NS + "cellXfs")
    return [
        {
            "font_id": int(style.get("fontId", "0")),
            "number_format": codes.get(number, BUILTIN_FORMATS.get(number, "General")),
        }
        for style in (() if styles is None else styles)
        for number in (int(style.get("numFmtId", "0")),)
    ]


def _sheet_merges(root, place, template):
    merges = []
    for node in root.iter(OOXML_NS + "mergeCell"):
        ref = node.get("ref", "")
        first_col, first_row, last_col, last_row = range_boundaries(ref)
        if not (1 <= first_col <= last_col <= MAX_COLUMNS and 1 <= first_row <= last_row <= MAX_ROWS):
            template.diagnostics.append({"code": "unsupported_merge_range", "location": place})
            continue
        merges.append({
            "range": f"{get_column_letter(first_col)}{first_row}:{get_column_letter(last_col)}{last_row}",
            "row": first_row, "column": first_col, "row_span": last_row - first_row + 1,
            "column_span": last_col - first_col + 1,
        })
    return merges


def _sheet_style_evidence(root, styles):
    evidence = []
    for node in root.iter(OOXML_NS + "c"):
        style = int(node.get("s", "0"))
        if style and 0 <= style < len(styles):
            evidence.append({"cell": node.get("r"), **styles[style]})
    return evidence


def _sheet_content(template, table, sheet_index, section):
    populated = [
        (row["row"], [cell for cell in row["cells"] if cell["value"] not in (None, "")])
        for row in table["rows"]
    ]
    populated = [(number, cells) for number, cells in populated if cells]
    header_row = next((number for number, cells in populated if len(cells) > 1), 0)
    if not header_row and populated:
        header_row = populated[0][0]
    for row in table["rows"]:
        if row["row"] == header_row and section is not None:
            headers = [
                template.label(cell["value"], {"sheet": sheet_index, "row": header_row, "column": index})
                for index, cell in enumerate(row["cells"], 1)
            ]
            for i,cell in enumerate(row["cells"],1):
                template.signal(section,"header",cell["value"],{"sheet":sheet_index,"row":header_row,"column":i})
            while headers and not headers[-1]:
                headers.pop()
            section["headers"] = headers if all(headers) else []
        else:
            for index, cell in enumerate(row["cells"], 1):
                loc = {"sheet": sheet_index, "row": row["row"], "column": index}
                template.preserve_fact(cell["value"], loc)
                if section is not None and row["row"] < header_row:
                    template.signal(section,"body",cell["value"],loc)
    return header_row


def _inspect_xlsx(raw, archive, template, parsed):
    parse_xlsx(raw, parsed)
    paths = workbook_sheet_paths(archive)
    if len(paths) > MAX_TABLES:
        raise ParseProblem("sheet_limit", "limit")
    styles = _sheet_styles(archive)
    workbook = xml(archive, "xl/workbook.xml")
    tables = {table["location"]["table"]: table for table in parsed.tables}
    for index, sheet in enumerate(workbook.iter(OOXML_NS + "sheet"), 1):
        place = {"sheet": index}
        name = sheet.get("name", "")
        path = paths.get(name)
        if path is None or not path.startswith("xl/worksheets/"):
            template.diagnostics.append({"code": "unsupported_sheet", "location": place})
            if path is not None and path in archive.namelist():
                continue
            raise ParseProblem("invalid_format")
        root = xml(archive, path)
        template.diagnostics.extend(sheet_diagnostics(root, index))
        table = tables.get(index, {"rows": []})
        width_count = max((len(row["cells"]) for row in table["rows"]), default=0)
        widths = _sheet_column_widths(root, width_count, place, template)
        merges = _sheet_merges(root, place, template)
        section = None
        if sheet.get("state", "visible") == "visible":
            section = template.section(template.label(name, place), 1, "worksheet")
            template.signal(section,"heading",name,place)
            section["column_widths"] = widths
        else:
            template.preserve_fact(name, place)
            template.diagnostics.append({"code": "unsupported_hidden_sheet", "location": place})
        header_row = _sheet_content(template, table, index, section)
        cell_styles = _sheet_style_evidence(root, styles)
        if section is not None:
            seen_formats = set()
            for cell in cell_styles:
                key = (cell["cell"].rstrip("0123456789"),cell["number_format"])
                if key not in seen_formats:
                    template.signal(section,"format",key[1],{**place,"cell":cell["cell"]})
                    seen_formats.add(key)
            formula_columns = set()
            for node in root.iter(OOXML_NS+"c"):
                formula = node.find(OOXML_NS+"f")
                if formula is None:
                    continue
                location = {**place,"cell":node.get("r","")}
                raw = formula.text or ""
                # Keep arithmetic references, never literal values, names or external links.
                remainder = re.sub(r"\$?[A-Z]{1,3}\$?[1-9]\d{0,6}\b", "", raw)
                remainder = re.sub(r"\b(?:SUM|AVERAGE|MIN|MAX|COUNT)(?=\()", "", remainder)
                safe = bool(raw) and re.fullmatch(r"[-+*/(),: \t]*", remainder)
                if not safe:
                    template.preserve_fact(raw,location)
                    template.diagnostics.append({"code":"formula_needs_confirmation","location":location})
                template.layout["formulas"].append({"location":location,"expression":"="+raw if safe else None})
                column = location["cell"].rstrip("0123456789")
                if column not in formula_columns:
                    template.signal(section,"formula","formula",location)
                    formula_columns.add(column)
        template.layout["sheets"].append({
            **place, "header_row": header_row, "row_count": len(table["rows"]), "column_widths": widths,
            "merges": merges, "cell_styles": cell_styles,
            "cells": [
                {"row": row["row"], "column": cell["location"]["column"], "data_type": cell["data_type"]}
                for row in table["rows"] for cell in row["cells"]
            ],
        })
        try:
            drawings = sheet_drawings(archive, path, root)
        except (ParseProblem, KeyError, ValueError):
            template.diagnostics.append({"code": "unsupported_drawing", "location": place})
            continue
        for slot, drawing in enumerate(drawings, 1):
            location = {**place, **drawing["position"], "slot": slot}
            if drawing["object"] != "image":
                template.diagnostics.append({
                    "code": "unsupported_" + drawing["object"], "location": location,
                })
            if section is not None:
                section["chart_slots"].append({"kind": drawing["object"], **location})
                if drawing.get("chart_part"):
                    _chart(archive,drawing["chart_part"],template,section,location)


def inspect_template(raw: bytes, fmt: str, template_type: str) -> dict:
    if template_type not in {"blank_template", "historical_report"}:
        raise ParseProblem("unsupported_template_type")
    try:
        with open_package(raw, fmt) as archive:
            template = _Template(template_type, fmt, package_diagnostics(archive, fmt))
            parsed = ParseResult("template", fmt, len(raw))
            if fmt == "docx":
                _inspect_docx(raw, archive, template, parsed)
            else:
                _inspect_xlsx(raw, archive, template, parsed)
            for code in sorted(set(parsed.warnings) - {"formula_skipped"}):
                template.diagnostics.append({"code": code, "location": {}})
            return template.result()
    except ParseProblem:
        raise
    except Exception:
        # Office library exceptions can include user values or paths.
        raise ParseProblem("invalid_document") from None
