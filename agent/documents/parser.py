
"""Trusted, bounded format adapters. The Gateway invokes these only inside AIO."""

from collections.abc import Iterable
import csv
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
from zipfile import ZipFile

from sandbox_runtime.engine import AnalysisProblem, read_table

PARSER_VERSION = "p1-documents-1"
WIRE_PREFIX = "DATAAGENT_P1 "
MAX_INPUT_BYTES = 20 * 1024 * 1024
MAX_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2048
MAX_ARCHIVE_RATIO = 150
MAX_PDF_PAGES = 50
MAX_ROWS = 5000
MAX_COLUMNS = 100
MAX_SECTIONS = 180
MAX_TABLES = 36
MAX_CELLS = 12_000
MAX_TEXT_BYTES = 220_000
MAX_CELL_CHARS = 4096
MAX_IMAGE_PIXELS = 25_000_000
CELL_COORDINATE = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})\Z")
OOXML_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
DOC_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
ZIP_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


class ParseProblem(ValueError):
    def __init__(self, code: str, status: str = "invalid"):
        super().__init__(code)
        self.code = code
        self.status = status


def location(kind: str, **parts):
    return {"kind": kind, **parts}


class ParseResult:
    def __init__(self, document_id: str, document_type: str, size: int):
        self.sections = []
        self.tables = []
        self.source_locations = []
        self.warnings = []
        self.cells = 0
        self.text_bytes = 0
        self.document_id = document_id
        self.document_type = document_type
        self.metadata = {"byte_size": size}

    def add_section(self, section_id, text, place, *, heading=False):
        if not text.strip():
            return
        self.text_bytes += len(text.encode("utf-8"))
        if self.text_bytes > MAX_TEXT_BYTES or len(self.sections) >= MAX_SECTIONS:
            raise ParseProblem("text_limit", "limit")
        self.source_locations.append(place)
        self.sections.append({"section_id": section_id, "text": text, "location": place, "heading": heading})

    def add_table(self, table_id, place, source_rows: Iterable, *, header=True):
        if len(self.tables) >= MAX_TABLES:
            raise ParseProblem("table_limit", "limit")
        rows = []
        for row_number, values in source_rows:
            if row_number > MAX_ROWS:
                raise ParseProblem("row_limit", "limit")
            cells = []
            for column_number, (value, data_type) in enumerate(values, 1):
                self.cells += 1
                if self.cells > MAX_CELLS or column_number > MAX_COLUMNS:
                    raise ParseProblem("cell_limit", "limit")
                if isinstance(value, str) and len(value) > MAX_CELL_CHARS:
                    raise ParseProblem("cell_limit", "limit")
                cell_place = {**place, "row": row_number, "column": column_number}
                cells.append({"value": value, "data_type": data_type, "location": cell_place})
            rows.append({"row": row_number, "cells": cells})
        if rows:
            self.source_locations.append(place)
            self.tables.append({"table_id": table_id, "location": place, "rows": rows, "header": header})

    def as_dict(self, status):
        return {
            "document_id": self.document_id, "parser_version": PARSER_VERSION, "document_type": self.document_type,
            "document_metadata": self.metadata, "extracted_text": "\n".join(item["text"] for item in self.sections),
            "sections": self.sections, "tables": self.tables, "source_locations": self.source_locations,
            "parse_status": status, "warnings": sorted(set(self.warnings)), "artifact_refs": [],
        }


def read_input(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ParseProblem("invalid_input")
        if info.st_size > MAX_INPUT_BYTES:
            raise ParseProblem("input_limit", "limit")
        payload = stream.read(MAX_INPUT_BYTES + 1)
    if len(payload) > MAX_INPUT_BYTES:
        raise ParseProblem("input_limit", "limit")
    if not payload:
        raise ParseProblem("invalid_input")
    return payload


def finite_dec(text):
    try:
        if not Decimal(text).is_finite():
            raise InvalidOperation
    except InvalidOperation:
        raise ParseProblem("non_finite_number") from None
    return text


def csv_cell(value, dtype):
    if value == "":
        return None, "empty"
    if dtype in {"int64", "uint64", "Int64", "UInt64"}:
        return value, "integer"
    if dtype == "float64":
        return finite_dec(value), "decimal"
    if dtype in {"bool", "boolean"}:
        return value.strip().lower() == "true", "boolean"
    return value, "date" if dtype == "date" else "text"


def parse_csv(raw, result):
    try:
        columns = read_table(raw)
    except AnalysisProblem as error:
        status = "limit" if error.code == "input_limit" else "invalid"
        raise ParseProblem(error.code, status) from None
    reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)

    def rows():
        yield 1, [(header, "text") for header in next(reader)]
        for row_no, line in enumerate(reader, 2):
            yield row_no, (csv_cell(value, info.dtype) for value, info in zip(line, columns.values(), strict=True))

    result.add_table("csv-1", location("csv", table=1), rows())
    result.metadata["column_types"] = {name: column.dtype for name, column in columns.items()}


def archive_ok(raw, document_type):
    with ZipFile(io.BytesIO(raw)) as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES or sum(info.file_size for info in infos) > MAX_ARCHIVE_BYTES:
            raise ParseProblem("archive_limit", "limit")
        names = set()
        for info in infos:
            name = info.filename
            path = PurePosixPath(name)
            if (not name or name in names or path.is_absolute() or ".." in path.parts or "\\" in name
                    or ":" in name or stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1):
                raise ParseProblem("invalid_archive")
            names.add(name)
            if info.file_size > MAX_ARCHIVE_RATIO * max(1, info.compress_size):
                raise ParseProblem("archive_limit", "limit")
            if "vbaproject" in name.lower() or "macrosheets" in name.lower():
                raise ParseProblem("active_content_disallowed")
        expected = "xl/workbook.xml" if document_type == "xlsx" else "word/document.xml"
        if "[Content_Types].xml" not in names or expected not in names:
            raise ParseProblem("invalid_format")

        from defusedxml.ElementTree import iterparse

        # Inspect XML before the higher-level adapters open the same bounded archive.
        for info in infos:
            if info.filename.lower().endswith((".xml", ".rels")):
                with archive.open(info) as xml:
                    for _, element in iterparse(xml, events=("end",), forbid_dtd=True):
                        element.clear()


def workbook_sheet_paths(archive):
    from defusedxml.ElementTree import fromstring

    workbook = fromstring(archive.read("xl/workbook.xml"), forbid_dtd=True)
    relations = fromstring(archive.read("xl/_rels/workbook.xml.rels"), forbid_dtd=True)
    targets = {node.get("Id"): node for node in relations.findall(ZIP_REL_NS + "Relationship")}
    result = {}
    sheets = workbook.find(OOXML_NS + "sheets")
    if sheets is None:
        raise ParseProblem("invalid_format")
    for item in sheets:
        target = targets.get(item.get(DOC_REL_NS + "id"))
        if target is None or target.get("TargetMode", "") == "External":
            raise ParseProblem("invalid_format")
        relative = target.get("Target", "")
        if not relative or "\\" in relative or ":" in relative:
            raise ParseProblem("invalid_format")
        path = posixpath.normpath(relative.lstrip("/") if relative.startswith("/") else "xl/" + relative)
        if not path.startswith("xl/"):
            raise ParseProblem("invalid_format")
        result[item.get("name")] = path
    return result


def worksheet_numerics(archive, entry):
    from defusedxml.ElementTree import iterparse

    def validate_cell(coordinate):
        match = CELL_COORDINATE.fullmatch(coordinate)
        if match is None:
            raise ParseProblem("invalid_sheet")
        col = 0
        for char in match[1]:
            col = col * 26 + ord(char) - ord("A") + 1
        if int(match[2]) > MAX_ROWS or col > MAX_COLUMNS:
            raise ParseProblem("cell_limit", "limit")

    with archive.open(entry) as xml:
        numbers = {}
        counts = 0
        for _, item in iterparse(xml, events=("end",), forbid_dtd=True):
            if item.tag == OOXML_NS + "c":
                coordinate = item.get("r", "")
                validate_cell(coordinate)
                counts += 1
                if counts > MAX_CELLS:
                    raise ParseProblem("cell_limit", "limit")
                if item.get("t", "n") == "n" and (source := item.find(OOXML_NS + "v")) is not None and source.text:
                    numbers[coordinate] = source.text
                item.clear()
            elif item.tag == OOXML_NS + "row":
                item.clear()
    return numbers


def xlsx_cell(cell, lexemes, result):
    value = cell.value
    if cell.data_type == "f":
        result.warnings.append("formula_skipped")
        return None, "formula"
    if cell.data_type == "e":
        result.warnings.append("spreadsheet_error")
        return None, "empty"
    if value is None:
        return None, "empty"
    if isinstance(value, bool):
        return value, "boolean"
    if isinstance(value, datetime):
        return value.isoformat(), "date" if value.time() == time() else "datetime"
    if isinstance(value, (date, time)):
        return value.isoformat(), "date" if isinstance(value, date) else "time"
    if type(value) in (int, float):
        token = finite_dec(lexemes.get(cell.coordinate, str(value)))
        return token, "integer" if token.lstrip("+-").isdigit() else "decimal"
    return str(value), "text"


def parse_xlsx(raw, result):
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_vba=False, keep_links=False)
    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            paths = workbook_sheet_paths(archive)
            for index, sheet in enumerate(workbook.worksheets, 1):
                if index > MAX_TABLES or (sheet.max_row or 0) > MAX_ROWS or (sheet.max_column or 0) > MAX_COLUMNS:
                    raise ParseProblem("sheet_limit", "limit")
                precisions = worksheet_numerics(archive, paths[sheet.title])
                sheet.reset_dimensions()
                rows = (
                    (row_no, (xlsx_cell(cell, precisions, result) for cell in row))
                    for row_no, row in enumerate(sheet.iter_rows(), 1)
                )
                result.add_table(f"sheet-{index}", location("xlsx", sheet=sheet.title, table=index), rows)
        result.metadata["sheet_count"] = len(workbook.worksheets)
    finally:
        workbook.close()


def parse_docx(raw, result):
    from docx import Document
    from docx.text.paragraph import Paragraph

    document = Document(io.BytesIO(raw))
    paragraphs = tables = 0
    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            paragraphs += 1
            tag = f"paragraph-{paragraphs}"
            heading = (block.style.name if block.style is not None else "").startswith(("Title", "Heading"))
            result.add_section(tag, block.text, location("docx", section=tag, paragraph=paragraphs), heading=heading)
        else:
            tables += 1
            rows = (
                (index, ((cell.text, "text") if cell.text else (None, "empty") for cell in row.cells))
                for index, row in enumerate(block.rows, 1)
            )
            result.add_table(f"table-{tables}", location("docx", table=tables), rows)
    result.metadata.update(paragraph_count=paragraphs, table_count=tables)


def bounded_bbox(value):
    bbox = [round(float(coordinate), 3) for coordinate in value]
    if len(bbox) != 4 or not all(math.isfinite(item) for item in bbox):
        raise ParseProblem("invalid_pdf")
    return bbox


def parse_pdf(raw, result):
    import pdfplumber

    if not raw.startswith(b"%PDF-"):
        raise ParseProblem("invalid_format")
    scanned = 0
    tables = 0
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        pages = pdf.pages
        if not pages or len(pages) > MAX_PDF_PAGES:
            raise ParseProblem("page_limit", "limit")
        result.metadata["page_count"] = len(pages)
        for index, page in enumerate(pages, 1):
            try:
                if len(page.chars) > MAX_TEXT_BYTES or len(page.edges) > 6000:
                    raise ParseProblem("page_complexity_limit", "limit")
                text = page.extract_text() or ""
                if not text.strip() and page.images:
                    scanned += 1
                tag = f"page-{index}"
                result.add_section(tag, text, location("pdf", section=tag, page=index, bbox=bounded_bbox(page.bbox)))
                for table in page.find_tables():
                    tables += 1
                    rows = (
                        (row_index, ((cell, "text") if cell else (None, "empty") for cell in row))
                        for row_index, row in enumerate(table.extract(), 1)
                    )
                    result.add_table(f"table-{tables}", location("pdf", page=index, table=tables, bbox=bounded_bbox(table.bbox)), rows)
            finally:
                page.close()
    if scanned and not (result.sections or result.tables):
        raise ParseProblem("needs_ocr", "needs_ocr")
    if scanned:
        result.warnings.append("some_pages_need_ocr")


def parse_image(raw, result):
    from PIL import Image

    expected = {"png": "PNG", "jpeg": "JPEG"}[result.document_type]
    with Image.open(io.BytesIO(raw)) as image:
        if image.format != expected:
            raise ParseProblem("invalid_format")
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise ParseProblem("image_limit", "limit")
        image.verify()
    raise ParseProblem("needs_ocr", "needs_ocr")


PARSERS = {
    "csv": parse_csv, "xlsx": parse_xlsx, "docx": parse_docx, "pdf": parse_pdf,
    "png": parse_image, "jpeg": parse_image,
}


def parse_document(path: Path, document_id: str, document_type: str, expected_sha256: str):
    size = 0
    try:
        raw = read_input(path)
        size = len(raw)
        if sha256(raw).hexdigest() != expected_sha256:
            raise ParseProblem("input_digest_mismatch")
        if document_type in {"xlsx", "docx"}:
            archive_ok(raw, document_type)
        result = ParseResult(document_id, document_type, size)
        PARSERS[document_type](raw, result)
        if not (result.sections or result.tables):
            raise ParseProblem("empty_document")
        output = result.as_dict("ok")
        encoded = json.dumps(output, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_OUTPUT_BYTES:
            raise ParseProblem("output_limit", "limit")
        return output
    except ParseProblem as error:
        code, status = error.code, error.status
    except Exception:
        # Library exceptions may include raw text, filenames or malformed bytes.
        # The caller receives a stable code only.
        code, status = "invalid_document", "invalid"
    result = ParseResult(document_id, document_type, size)
    result.warnings.append(code)
    return result.as_dict(status)
