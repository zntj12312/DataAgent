"""Offline only: validate source binding, input limits and the no-Run cleanup protocol."""

import json
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError

from documents.blocks import parse_blocks
from documents.plugin import AioSandboxProvider, check_open, retire_parser
from documents.semantic import ChatExtractionModel, anchor


class TestSemantic(unittest.TestCase):
    def test_json_only_and_source_binding(self):
        doc = str(uuid4())
        evidence = "4 月 6 日闭店"
        source = dict(
            document_id=doc,
            logical_record_id=str(uuid4()),
            source_location={"kind": "pdf", "page": 7},
            text=evidence,
        )
        api = Mock()
        model = ChatExtractionModel(api, "offline-transport", "one")
        proposal = dict(
            kind="fact",
            domain="operations",
            name="closure",
            subject="shop",
            evidence=evidence,
            content="4月6日闭店",
            fragment=0,
            confidence=0.8,
            approval="observed",
        )

        def call(fields):
            api.invoke.return_value.content = json.dumps({"items": [proposal | fields]})
            return anchor(model, [source])

        (item,) = call({})
        self.assertEqual(
            (item["source_location"]["page"], item["document_id"]), (7, doc)
        )
        self.assertEqual(json.loads(api.invoke.call_args.args[0][1][1]), [evidence])
        for fields in (
            {"source_location": {"page": 1}},
            {"confidence": 2},
            {"fragment": 1},
            {"evidence": "不存在"},
            {"content": "另一种解释"},
            {"document_id": str(uuid4())},
        ):
            with (
                self.subTest(fields=fields),
                self.assertRaises((ValueError, ValidationError)),
            ):
                call(fields)
        api.invoke.return_value.content = "null"
        with self.assertRaises(ValidationError):
            anchor(model, [source])

    def test_blocks_are_contiguous_bounded_and_all_or_nothing(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.csv"
            doc = str(uuid4())

            def read(raw):
                path.write_bytes(raw)
                return parse_blocks(path, doc, "csv", sha256(raw).hexdigest())

            result = read(b"id,units\n" + b"x,12\n" * 513)
            self.assertEqual(result["document_id"], doc)
            meta = result["document_metadata"]
            table = meta["tables"]["csv-1"]
            self.assertEqual([b["start"] for b in table["blocks"]], [2, 258, 514])
            self.assertEqual(sum(len(b["rows"]) for b in table["blocks"]), 513)
            self.assertEqual(meta["cells"], 1028)
            for raw in (b"id,id\n1,2\n", b"id\n1,2\n", b"id\n" + b"x\n" * 10001):
                failed = read(raw)
                self.assertNotEqual(failed["parse_status"], "ok")
                self.assertNotIn("tables", failed["document_metadata"])
            self.assertEqual(
                parse_blocks(path, doc, "csv", "0" * 64)["warnings"],
                ["input_digest_mismatch"],
            )

    def test_retire_fences_late_requests_and_never_destroys_an_ambiguous_resource(self):
        thread = uuid4()
        provider = Mock(spec=AioSandboxProvider)
        provider._sandbox_id_for_thread.return_value = "owner-scoped-sandbox"
        backend = provider._backend = Mock()
        with (
            TemporaryDirectory() as tmp,
            patch("documents.plugin.prepare_directory", return_value=Path(tmp)),
            patch("documents.plugin.get_sandbox_provider", return_value=provider),
        ):
            provider.destroy.return_value = False
            self.assertFalse(retire_parser("user", thread))
            with self.assertRaises(HTTPException):
                check_open("user", thread)
            provider.destroy.return_value = True
            backend._restricted_resources_status.return_value = "mismatch"
            self.assertFalse(retire_parser("user", thread))
            backend.destroy.assert_not_called()
            backend._restricted_resources_status.side_effect = [
                "compatible",
                "missing",
                "missing",
            ]
            self.assertTrue(retire_parser("user", thread))
            self.assertTrue(retire_parser("user", thread))
            backend.destroy.assert_called_once_with(
                backend.inspect_runtime.return_value
            )
            provider._sandbox_id_for_thread.assert_called_with(str(thread), "user")
            provider.destroy.assert_called_with("owner-scoped-sandbox")
