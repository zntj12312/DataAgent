
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from documents.parser import parse_document


class ParserTests(unittest.TestCase):
    def parse(self, document_type, content, digest=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ("input." + document_type)
            path.write_bytes(content)
            result = parse_document(path, str(uuid4()), document_type, digest or hashlib.sha256(content).hexdigest())
            self.assertEqual(path.read_bytes(), content)
        return result

    def test_csv_preserves_precision_and_locates_fields(self):
        result = self.parse("csv", "门店,金额,日期,备注\n北京,9007199254740993.10,2026-01-31,\n".encode())
        self.assertEqual(result["parse_status"], "ok")
        header, row = result["tables"][0]["rows"]
        self.assertEqual([cell["value"] for cell in header["cells"]], ["门店", "金额", "日期", "备注"])
        self.assertEqual(2, row["row"])
        amount, day, remark = row["cells"][1:]
        self.assertEqual(("9007199254740993.10", "decimal"), (amount["value"], amount["data_type"]))
        self.assertEqual({"kind": "csv", "table": 1, "row": 2, "column": 2}, amount["location"])
        self.assertEqual("date", day["data_type"])
        self.assertEqual(("empty", None), (remark["data_type"], remark["value"]))
        json.dumps(result, allow_nan=False)

    def test_duplicate_header_and_bad_shape(self):
        for payload in (b"name,name\nx,y\n", b"name,value\nx\n"):
            with self.subTest(payload=payload):
                self.assertEqual("invalid", self.parse("csv", payload)["parse_status"])

    def test_rejects_bad_digest_and_disguised_format(self):
        self.assertEqual("invalid", self.parse("csv", b"x\n1\n", digest="0" * 64)["parse_status"])
        self.assertEqual("invalid", self.parse("pdf", b"x\n1\n")["parse_status"])
        self.assertEqual("invalid", self.parse("xlsx", b"%PDF-1.7\n")["parse_status"])

    def test_image_has_explicit_ocr_state(self):
        sample = bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108000000003a7e9b55"
            "0000000a49444154789c636000000002000148afa4710000000049454e44ae426082"
        )
        result = self.parse("png", sample)
        self.assertEqual("needs_ocr", result["parse_status"])
        self.assertEqual([], result["tables"])

    def test_output_limit_is_whole_result_failure(self):
        with patch("documents.parser.MAX_OUTPUT_BYTES", 200):
            result = self.parse("csv", b"x\n" + b"y" * 500 + b"\n")
        self.assertEqual("limit", result["parse_status"])
        self.assertIn("output_limit", result["warnings"])
        self.assertEqual([], result["tables"])

    def test_ooxml_archives_reject_path_indirection_and_expansion(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "archive.zip"
            for name, payload, status in (
                ("../outside.xml", b"<x/>", "invalid"),
                ("xl/worksheet.xml", b"x" * 2_000_000, "limit"),
            ):
                with self.subTest(name=name):
                    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
                        archive.writestr(name, payload)
                    self.assertEqual(status, self.parse("xlsx", path.read_bytes())["parse_status"])


if __name__ == "__main__":
    unittest.main()
