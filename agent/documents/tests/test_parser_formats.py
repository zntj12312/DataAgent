"""Run generated P1 parser fixtures inside the built AIO image.

Mount this script read-only, use a tmpfs for /mnt/user-data/uploads, and
invoke it with the image's Python. The optional comparison takes a local
PyMuPDF wheel and leaves the deployed image and lockfile untouched.
"""

import argparse
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter
from uuid import UUID

VENDOR = "/opt/dataagent-p1/vendor"
RUNNER = "/opt/dataagent-p1/p1/runner.py"
UPLOADS = Path("/mnt/user-data/uploads")
sys.path.insert(0, VENDOR)
PREFIX = "DATAAGENT_P1 "


def xlsx_sample() -> bytes:
    from openpyxl import Workbook

    book = Workbook()
    sales = book.active
    sales.title = "门店"
    sales.append(["门店", "金额", "合计"])
    sales.append(["北京", 12.30, "=1+1"])
    costs = book.create_sheet("成本")
    costs.append(["类别", "金额"])
    costs.append(["仓储", 5])
    output = BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def docx_sample() -> bytes:
    from docx import Document

    document = Document()
    document.add_heading("月度报表", level=1)
    document.add_paragraph("销售：12.30元")
    table = document.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, [["门店", "金额"], ["北京", "12.30"]], strict=True):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def image_sample(kind: str) -> bytes:
    from PIL import Image, ImageDraw

    output = BytesIO()
    image = Image.new("RGB", (80, 48), "white")
    ImageDraw.Draw(image).rectangle((10, 12, 70, 34), outline="black", width=2)
    image.save(output, format=kind)
    return output.getvalue()


def pdf_stream(data: bytes) -> bytes:
    return b"<< /Length %d >>\nstream\n%s\nendstream" % (len(data), data)


def chinese_pdf() -> bytes:
    """Create a two-page PDF with a Unicode map and a ruled first-page table."""
    page_one = [
        (30, 720, "第一页报表"), (30, 662, "门店"), (145, 662, "金额"),
        (30, 632, "北京"), (145, 632, "12.30"),
    ]
    page_two = [(30, 720, "第二页附注"), (30, 690, "财务结果待复核")]
    vector = ["0.8 w"]
    for x in (20, 130, 240):
        vector.append(f"{x} 618 m {x} 678 l S")
    for y in (618, 648, 678):
        vector.append(f"20 {y} m 240 {y} l S")

    def text_blocks(entries):
        for x, y, value in entries:
            encoded = value.encode("utf-16-be").hex()
            yield f"BT /F0 13 Tf 1 0 0 1 {x} {y} Tm <{encoded}> Tj ET"

    codes = sorted({ch.encode("utf-16-be").hex() for _, _, text in page_one + page_two for ch in text})
    cmap = [
        "/CIDInit /ProcSet findresource begin",
        "12 dict begin begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /P1Unicode def /CMapType 2 def",
        "1 begincodespacerange <0000> <FFFF> endcodespacerange",
        f"{len(codes)} beginbfchar",
        *(f"<{code}> <{code}>" for code in codes),
        "endbfchar endcmap CMapName currentdict /CMap defineresource pop end end",
    ]
    page = b"/Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F0 5 0 R >> >>"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< " + page + b" /Contents 8 0 R >>",
        b"<< " + page + b" /Contents 9 0 R >>",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /Identity-H "
        b"/DescendantFonts [6 0 R] /ToUnicode 7 0 R >>",
        b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light /DW 1000 "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 0 >> >>",
        pdf_stream("\n".join(cmap).encode("ascii")),
        pdf_stream("\n".join([*vector, *text_blocks(page_one)]).encode("ascii")),
        pdf_stream("\n".join(text_blocks(page_two)).encode("ascii")),
    ]
    result = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(result))
        result.extend(b"%d 0 obj\n%s\nendobj\n" % (index, obj))
    xref = len(result)
    result.extend(b"xref\n0 %d\n0000000000 65535 f \n" % len(offsets))
    for offset in offsets[1:]:
        result.extend(b"%010d 00000 n \n" % offset)
    result.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(offsets), xref))
    return bytes(result)


def parse_fixture(index, kind, raw):
    digest = sha256(raw).hexdigest()
    document_id = UUID(int=index)
    name = f"p1-{document_id.hex}.{kind}"
    path = UPLOADS / name
    path.write_bytes(raw)
    path.chmod(0o444)
    output = subprocess.run(
        [sys.executable, "-I", "-B", RUNNER, name, digest],
        capture_output=True, check=True, encoding="utf-8", timeout=20,
    )
    [line] = [line[len(PREFIX):] for line in output.stdout.splitlines() if line.startswith(PREFIX)]
    result = json.loads(line)
    assert result["document_id"] == str(document_id), result["document_id"]
    assert result["document_type"] == kind, result["document_type"]
    assert sha256(path.read_bytes()).hexdigest() == digest
    return result, path


def verify_formats():
    xlsx, _ = parse_fixture(1, "xlsx", xlsx_sample())
    assert xlsx["parse_status"] == "ok", xlsx
    assert xlsx["document_metadata"]["sheet_count"] == 2
    sheets = xlsx["tables"]
    assert [table["location"]["sheet"] for table in sheets] == ["门店", "成本"]
    first_sale = sheets[0]["rows"][1]["cells"]
    assert first_sale[1]["location"] == {"kind": "xlsx", "sheet": "门店", "table": 1, "row": 2, "column": 2}
    assert first_sale[2]["value"] is None and first_sale[2]["data_type"] == "formula"
    assert "formula_skipped" in xlsx["warnings"]

    docx, _ = parse_fixture(2, "docx", docx_sample())
    assert docx["parse_status"] == "ok", docx
    heading = docx["sections"][0]
    assert (heading["text"], heading["heading"], heading["location"]["paragraph"]) == ("月度报表", True, 1)
    docx_cell = docx["tables"][0]["rows"][1]["cells"][1]
    assert docx_cell["value"] == "12.30"
    assert docx_cell["location"] == {"kind": "docx", "table": 1, "row": 2, "column": 2}

    pdf, pdf_path = parse_fixture(3, "pdf", chinese_pdf())
    assert pdf["parse_status"] == "ok", pdf
    assert pdf["document_metadata"]["page_count"] == 2
    assert [(item["location"]["page"], item["text"].splitlines()[0]) for item in pdf["sections"]] == [
        (1, "第一页报表"), (2, "第二页附注")
    ], pdf["sections"]
    [pdf_table] = pdf["tables"]
    assert pdf_table["location"]["page"] == 1 and len(pdf_table["location"]["bbox"]) == 4
    assert [[cell["value"] for cell in row["cells"]] for row in pdf_table["rows"]] == [
        ["门店", "金额"], ["北京", "12.30"]
    ], pdf_table

    for index, kind in enumerate(("pdf", "png", "jpeg"), start=4):
        result, _ = parse_fixture(index, kind, image_sample(kind.upper()))
        assert result["parse_status"] == "needs_ocr" and not result["tables"] and not result["sections"], result

    invalid_inputs = (
        ("pdf", b"%PDF-broken", "invalid", None),
        ("xlsx", b"unexpected container", "invalid", None),
        ("csv", b"x" * (20 * 1024 * 1024 + 1), "limit", "input_limit"),
        ("csv", b"value\n" + (b"x" * 3500 + b"\n") * 590, "limit", "output_limit"),
    )
    failures = []
    for index, (kind, raw, status, warning) in enumerate(invalid_inputs, start=7):
        result, _ = parse_fixture(index, kind, raw)
        assert result["parse_status"] == status, result["warnings"]
        assert not result["tables"] and not result["sections"]
        if warning:
            assert warning in result["warnings"], result["warnings"]
        failures.extend(result["warnings"])

    print(json.dumps({
        "xlsx_sheets": 2, "docx_heading_and_table": True, "chinese_pdf_pages": 2,
        "pdf_located_table": True, "needs_ocr": ["pdf", "png", "jpeg"], "original_sha256_checks": 10,
        "invalid_or_bounded_cases": failures,
        "chinese_pdf_sha256": sha256(pdf_path.read_bytes()).hexdigest(),
    }), flush=True)
    return pdf_path


def comparison_child(engine, path):
    import resource

    if engine == "pdfplumber":
        import pdfplumber as library

        def consume():
            with library.open(path) as doc:
                return [
                    (page.extract_text(), [table.extract() for table in page.find_tables()])
                    for page in doc.pages
                ]
        version = library.__version__
    else:
        import pymupdf as library

        def consume():
            with library.open(path) as doc:
                return [
                    (page.get_text(), [table.extract() for table in page.find_tables().tables])
                    for page in doc
                ]
        version = library.VersionBind

    times = []
    cpu_times = []
    for _ in range(5):
        before = resource.getrusage(resource.RUSAGE_SELF)
        started = perf_counter()
        pages = consume()
        times.append((perf_counter() - started) * 1000)
        after = resource.getrusage(resource.RUSAGE_SELF)
        cpu_times.append((after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime) * 1000)
    first, second = pages
    result = {
        "engine": engine, "version": version, "pages": len(pages),
        "first_page_text": "第一页报表" in first[0], "second_page_text": "第二页附注" in second[0],
        "first_page_expected_table": [["门店", "金额"], ["北京", "12.30"]] in first[1],
        "tables_per_page": [len(tables) for _, tables in pages], "iterations": len(times),
        "median_wall_ms": round(median(times), 3), "median_cpu_ms": round(median(cpu_times), 3),
        "max_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
    }
    print("COMPARISON " + json.dumps(result))


def compare(path, wheel):
    with tempfile.TemporaryDirectory() as extra:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--no-index", "--no-deps", "--quiet",
             "--disable-pip-version-check", "--target", extra, str(wheel)],
            check=True, timeout=25,
        )
        environment = os.environ.copy() | {"PYTHONPATH": extra}
        for engine in ("pdfplumber", "pymupdf"):
            completed = subprocess.run(
                [sys.executable, "-B", __file__, "--compare-one", engine, str(path)],
                env=environment, text=True, encoding="utf-8", capture_output=True, check=True, timeout=20,
            )
            [line] = [line for line in completed.stdout.splitlines() if line.startswith("COMPARISON ")]
            print(line, flush=True)


def main():
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("--wheel", type=Path)
    options.add_argument("--compare-one", nargs=2)
    args = options.parse_args()
    if args.compare_one:
        comparison_child(*args.compare_one)
        return
    path = verify_formats()
    if args.wheel:
        compare(path, args.wheel)


if __name__ == "__main__":
    main()
