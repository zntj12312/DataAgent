"""Exercise the bounded P1 response file and its cleanup on transport failure."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException
from documents.plugin import MAX_OUTPUT_BYTES, WIRE_PREFIX, decode_output, run_parser


class ParserTransportTests(unittest.TestCase):
    def test_large_result_preserves_identity_and_does_not_leave_a_workspace_file(self):
        document = uuid4()
        content = {
            "document_id": str(document), "document_type": "pdf",
            "document_metadata": {}, "parser_version": "p1-documents-1",
            "extracted_text": "文" * 60_000, "parse_status": "ok",
            "sections": [{"section_id": "page-1", "text": "文" * 60_000, "location": {"kind": "pdf", "page": 1}}],
            "tables": [], "source_locations": [], "warnings": [], "artifact_refs": [],
        }
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            sandbox = Mock()
            sandbox.execute_command.return_value = "P1_READY\n"

            def transfer(name, *, max_bytes):
                self.assertEqual(max_bytes, MAX_OUTPUT_BYTES + len(WIRE_PREFIX) + 2)
                self.assertRegex(name, r"^/mnt/user-data/workspace/\.p1-result-[0-9a-f]{32}$")
                raw = (WIRE_PREFIX + json.dumps(content, ensure_ascii=False) + "\n").encode()
                (workspace / Path(name).name).write_bytes(raw)
                return raw

            sandbox.download_file.side_effect = transfer
            with patch("documents.plugin.get_paths", return_value=SimpleNamespace(base_dir=workspace)):
                wire = run_parser(sandbox, workspace, f"p1-{document.hex}.pdf", "0" * 64)
            self.assertEqual(decode_output(wire, document, "pdf").extracted_text, content["extracted_text"])
            with self.assertRaises(HTTPException) as rejected:
                decode_output(wire, uuid4(), "pdf")
            self.assertEqual(rejected.exception.detail, "parser_output_identity_mismatch")
            self.assertEqual(list(workspace.iterdir()), [])

    def test_failed_transfer_removes_partial_output(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            sandbox = Mock()
            sandbox.execute_command.return_value = "P1_READY"

            def interrupted(name, *, max_bytes):
                (workspace / Path(name).name).write_bytes(b"partial")
                raise OSError("connection closed")

            sandbox.download_file.side_effect = interrupted
            with patch("documents.plugin.get_paths", return_value=SimpleNamespace(base_dir=workspace)):
                with self.assertRaises(OSError):
                    run_parser(sandbox, workspace, f"p1-{uuid4().hex}.csv", "1" * 64)
            self.assertEqual(list(workspace.iterdir()), [])
