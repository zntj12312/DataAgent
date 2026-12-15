"""Compact source blocks for relational workflows. Cells are addressed by sheet, row and column."""
import csv
from hashlib import sha256
import io
import json
import os
import stat

from .parser import (MAX_INPUT_BYTES, MAX_OUTPUT_BYTES, MAX_COLUMNS, MAX_TABLES, MAX_CELL_CHARS,
                     ParseProblem, ParseResult, archive_ok, location, parse_document)

BLOCK_ROWS = 256
MAX_ROWS = 10_000
MAX_CELLS = 80_000


def wire(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def collect(result, rows, place, table_id):
    header = next(rows, None)
    if not header or not all(header) or len(header) != len(set(header)):
        raise ParseProblem("invalid_headers")
    width = len(header)
    if width > MAX_COLUMNS:
        raise ParseProblem("sheet_limit", "limit")
    result.add_table(table_id, place, [(1, [(v, "text") for v in header])])
    manifest = result.metadata
    blocks = []
    buffer = []
    count = 0

    def flush():
        raw = wire(buffer)
        manifest["block_bytes"] += len(raw)
        if manifest["block_bytes"] > MAX_OUTPUT_BYTES:
            raise ParseProblem("output_limit", "limit")
        blocks.append({"start": 2 + count - len(buffer), "sha256": sha256(raw).hexdigest(), "rows": buffer[:]})
        buffer.clear()

    for line in rows:
        count += 1
        if len(line) > width or (place["kind"] == "csv" and len(line) != width):
            raise ParseProblem("row_width")
        if (count > MAX_ROWS or result.cells + width > MAX_CELLS
                or any(len(value) > MAX_CELL_CHARS for value in line)):
            raise ParseProblem("sheet_limit", "limit")
        result.cells += width
        buffer.append(line + [""] * (width - len(line)))
        if len(buffer) == BLOCK_ROWS:
            flush()
    if buffer:
        flush()
    manifest["tables"][table_id] = {"width": width, "count": count, "blocks": blocks}


def excel_rows(sheet):
    sheet.reset_dimensions()
    for row in sheet.iter_rows():
        if len(row) > MAX_COLUMNS:
            raise ParseProblem("sheet_limit", "limit")
        values = []
        for cell in row:
            if cell.data_type in {"f", "e"}:
                raise ParseProblem("unsupported_cell")
            val = cell.value
            if isinstance(val, float) and (not val.is_integer() or abs(val) > 2**53):
                raise ParseProblem("unsafe_numeric_cell")
            values.append("" if val is None else str(int(val)) if isinstance(val, float) else str(val))
        yield values


def parse_blocks(path, document_id, kind, digest):
    if kind not in {"csv", "xlsx"}:
        output = parse_document(path, document_id, kind, digest)
        output["document_metadata"]["sha256"] = digest
        return output
    result = ParseResult(document_id, kind, 0)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_INPUT_BYTES:
                raise ParseProblem("input_limit", "limit")
            check = sha256()
            while chunk := stream.read(65536):
                check.update(chunk)
            if check.hexdigest() != digest:
                raise ParseProblem("input_digest_mismatch")
            stream.seek(0)
            result.metadata.update(byte_size=info.st_size, tables={}, block_bytes=0, sha256=digest)
            if kind == "csv":
                with io.TextIOWrapper(stream, encoding="utf-8-sig", newline="") as source:
                    collect(result, csv.reader(source, strict=True), location("csv", table=1), "csv-1")
            else:
                from openpyxl import load_workbook
                archive_ok(stream.read(MAX_INPUT_BYTES), "xlsx")
                stream.seek(0)
                book = load_workbook(stream, read_only=True, data_only=False, keep_links=False)
                try:
                    if not 1 <= len(book.worksheets) <= MAX_TABLES:
                        raise ParseProblem("sheet_limit", "limit")
                    for n, sheet in enumerate(book.worksheets, 1):
                        collect(result, excel_rows(sheet), location("xlsx", sheet=sheet.title, table=n), f"sheet-{n}")
                finally:
                    book.close()
        result.metadata["cells"] = result.cells
        output = result.as_dict("ok") | {"parser_version": "p1-documents-2"}
        if len(wire(output)) > MAX_OUTPUT_BYTES:
            raise ParseProblem("output_limit", "limit")
        return output
    except ParseProblem as error:
        code, status = error.code, error.status
    except Exception:
        code, status = "invalid_document", "invalid"
    failed = ParseResult(document_id, kind, 0)
    failed.metadata["sha256"] = digest
    failed.warnings.append(code)
    return failed.as_dict(status) | {"parser_version": "p1-documents-2"}
