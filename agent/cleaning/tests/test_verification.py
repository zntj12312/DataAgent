import copy
import unittest

from cleaning.quality import DatasetValidationService
from cleaning.verification import verify


def payload():
    return {
        "schema": {"fields": [{"field_id": "key", "data_type": "text"}, {"field_id": "amount", "data_type": "decimal"}]},
        "rows": [
            {"id": "r1", "values": {"key": " A ", "amount": "1.00"}},
            {"id": "r2", "values": {"key": "A", "amount": "1.00"}},
            {"id": "r3", "values": {"key": "B", "amount": "0"}},
        ],
        "operations": [
            {"op": "normalize", "field": "key", "mode": "strip"},
            {"op": "deduplicate", "keys": ["key"], "keep": "first"},
        ],
        "rules": {
            "fields": {
                "key": {"type": "text", "nullable": False, "unique": True, "coerce": False},
                "amount": {"type": "decimal", "min": "0", "coerce": False},
            },
            "primary_key": ["key"],
            "strict": True,
        },
        "candidate": {
            "rows": [
                {"id": "r1", "values": {"key": "A", "amount": "1.00"}},
                {"id": "r3", "values": {"key": "B", "amount": "0"}},
            ],
            "lineage": {"r1": ["r1"], "r3": ["r3"]},
            "deleted": {"r2": "deduplicate"},
            "summary": {},
        },
    }


class VerificationTests(unittest.TestCase):
    def test_verifies_independently_authored_output(self):
        result = verify(payload())
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["comparison"]["before_rows"], 3)
        self.assertEqual(result["comparison"]["removed_rows"], 1)
        self.assertTrue(result["quality"]["passed"])

    def test_rejects_value_lineage_key_and_deletion_tampering(self):
        edits = {
            "value": lambda candidate: candidate["rows"][0]["values"].update(amount="2.00"),
            "key": lambda candidate: candidate["rows"][0]["values"].update(key="C"),
            "row": lambda candidate: candidate["rows"][0].update(id="r2"),
            "lineage": lambda candidate: candidate["lineage"].update(r1=["r1", "r2"]),
            "deletion": lambda candidate: candidate["deleted"].update(r2="merge_sources"),
            "column": lambda candidate: candidate["rows"][0]["values"].update(extra="no"),
        }
        for case, edit in edits.items():
            with self.subTest(case=case):
                data = payload()
                edit(data["candidate"])
                self.assertFalse(verify(data)["passed"])

    def test_strict_quality_failure_has_no_raw_values(self):
        data = payload()
        data["operations"] = []
        data["rows"][0]["values"].update(key="A", amount="some-sensitive-value")
        data["candidate"] = {
            "rows": copy.deepcopy(data["rows"]),
            "lineage": {row["id"]: [row["id"]] for row in data["rows"]},
            "deleted": {},
            "summary": {},
        }
        result = verify(data)
        self.assertFalse(result["passed"])
        self.assertNotIn("some-sensitive-value", str(result))
        self.assertIn({"field": "amount", "row_id": "r1", "code": "type"}, result["quality"]["errors"])
        self.assertIn({"field": "key", "row_id": "r1", "code": "primary_key"}, result["quality"]["errors"])

    def test_explicit_coercion_does_not_mutate_wire_rows(self):
        rows = [{"id": "r1", "values": {"amount": "+001.50"}}]
        rules = {"fields": {"amount": {"type": "decimal", "min": "1.5", "enum": ["1.5"], "coerce": True}}, "strict": True}
        result = DatasetValidationService(rules).validate(rows)
        self.assertTrue(result["passed"], result)
        self.assertEqual(rows[0]["values"]["amount"], "+001.50")
        rules["fields"]["amount"]["coerce"] = False
        strict_result = DatasetValidationService(rules).validate(rows)
        self.assertFalse(strict_result["passed"])
        self.assertNotEqual(result["rules_digest"], strict_result["rules_digest"])

    def test_composite_key_and_nullable_range_rules(self):
        rows = [
            {"id": "r1", "values": {"region": "x", "key": "a", "amount": "1"}},
            {"id": "r2", "values": {"region": "y", "key": "a", "amount": "5"}},
            {"id": "r3", "values": {"region": "x", "key": None, "amount": "2"}},
        ]
        rules = {
            "fields": {
                "region": {"type": "text"},
                "key": {"type": "text", "nullable": False},
                "amount": {"type": "integer", "min": "1", "max": "3"},
            },
            "primary_key": ["region", "key"],
            "strict": True,
        }
        quality = DatasetValidationService(rules).validate(rows)
        self.assertIn({"field": "amount", "row_id": "r2", "code": "max"}, quality["errors"])
        self.assertIn({"field": "key", "row_id": "r3", "code": "nullable"}, quality["errors"])
        self.assertFalse(any(error["code"] == "primary_key" and error["row_id"] == "r1" for error in quality["errors"]))

    def test_independent_merge_outlier_and_missing_projections(self):
        data = {
            "rows": [
                {"id": "r1", "values": {"key": "a", "amount": None, "label": "label"}},
                {"id": "r2", "values": {"key": "a", "amount": "0", "label": ""}},
                {"id": "r3", "values": {"key": "b", "amount": "1", "label": None}},
                {"id": "r4", "values": {"key": "c", "amount": "2", "label": None}},
                {"id": "r5", "values": {"key": "d", "amount": "3", "label": None}},
                {"id": "r6", "values": {"key": "e", "amount": "30", "label": ""}},
                {"id": "r7", "values": {"key": "f", "amount": None, "label": ""}},
            ],
            "schema": {"fields": [{"field_id": name} for name in ("key", "amount", "label")]},
            "operations": [
                {"op": "merge_sources", "keys": ["key"]},
                {"op": "handle_missing", "field": "amount", "strategy": "drop"},
                {"op": "handle_missing", "field": "label", "strategy": "fill", "value": "fallback"},
                {"op": "mark_outliers", "field": "amount", "target": "is-outlier"},
            ],
            "rules": {"fields": {}, "strict": False},
            "candidate": {
                "rows": [
                    {"id": "r1", "values": {"key": "a", "amount": "0", "label": "label", "is-outlier": "false"}},
                    {"id": "r3", "values": {"key": "b", "amount": "1", "label": "fallback", "is-outlier": "false"}},
                    {"id": "r4", "values": {"key": "c", "amount": "2", "label": "fallback", "is-outlier": "false"}},
                    {"id": "r5", "values": {"key": "d", "amount": "3", "label": "fallback", "is-outlier": "false"}},
                    {"id": "r6", "values": {"key": "e", "amount": "30", "label": "fallback", "is-outlier": "true"}},
                ],
                "lineage": {"r1": ["r1", "r2"], "r3": ["r3"], "r4": ["r4"], "r5": ["r5"], "r6": ["r6"]},
                "deleted": {"r2": "merge_sources", "r7": "handle_missing"},
            },
        }
        result = verify(data)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["comparison"]["removed_rows"], 2)
        self.assertEqual(result["comparison"]["groups"], [{
            "fields": ["key"], "before_groups": 6, "after_groups": 5,
            "group_count_mismatches": 0, "changed_keys": 0,
        }])
        data["candidate"]["rows"][-1]["values"]["is-outlier"] = "false"
        self.assertEqual(verify(data)["comparison"]["value_mismatches"], 1)

    def test_verifies_empty_dataset_with_declared_columns(self):
        data = payload()
        data["rows"] = []
        data["candidate"] = {"rows": [], "lineage": {}, "deleted": {}}
        result = verify(data)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["comparison"]["after_rows"], 0)
