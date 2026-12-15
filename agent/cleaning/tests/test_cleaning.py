import copy
import unittest

from cleaning.cleaning import execute


def fixture(rows, operations, rules=None):
    return {
        "rows": [
            {"id": str(index), "values": dict(zip(["key", "amount", "label"], values))}
            for index, values in enumerate(rows, 1)
        ],
        "schema": {"fields": [{"field_id": name, "data_type": "text"} for name in ("key", "amount", "label")]},
        "operations": operations,
        "rules": rules or {"fields": {}, "primary_key": [], "strict": False},
    }


class CleaningTests(unittest.TestCase):
    def test_order_and_exact_amounts(self):
        payload = fixture(
            [("0012", " 12.10000000000000000001 ", None), ("0000", "0", "")],
            [
                {"op": "normalize", "field": "amount", "mode": "strip"},
                {"op": "convert_type", "field": "amount", "to": "decimal"},
                {"op": "handle_missing", "field": "label", "strategy": "fill", "value": "x"},
            ],
        )
        original = copy.deepcopy(payload)
        result = execute(payload)
        self.assertEqual(payload, original)
        self.assertEqual(result["rows"], [
            {"id": "1", "values": {"key": "0012", "amount": "12.10000000000000000001", "label": "x"}},
            {"id": "2", "values": {"key": "0000", "amount": "0", "label": "x"}},
        ])
        self.assertEqual(result["summary"]["missing_before"], {"key": 0, "amount": 0, "label": 2})
        self.assertEqual(result["summary"]["missing_after"], {"key": 0, "amount": 0, "label": 0})
        self.assertEqual(result["lineage"], {"1": ["1"], "2": ["2"]})

    def test_records_only_approved_deletions(self):
        result = execute(fixture(
            [("a", "1", None), ("a", "2", "x"), (None, "3", "x"), (None, "4", "x"), ("b", "5", None)],
            [
                {"op": "deduplicate", "keys": ["key"], "keep": "last"},
                {"op": "handle_missing", "field": "label", "strategy": "drop"},
            ],
        ))
        self.assertEqual([row["id"] for row in result["rows"]], ["2", "3", "4"])
        self.assertEqual(result["deleted"], {"1": "deduplicate", "5": "handle_missing"})
        self.assertEqual(result["summary"]["duplicate_rows"], 1)

    def test_merges_complementary_values_and_keeps_lineage(self):
        result = execute(fixture(
            [("a", None, "x"), ("a", "1", None), ("b", "0", None)],
            [{"op": "merge_sources", "keys": ["key"]}],
        ))
        self.assertEqual(result["rows"][0], {"id": "1", "values": {"key": "a", "amount": "1", "label": "x"}})
        self.assertEqual(result["lineage"], {"1": ["1", "2"], "3": ["3"]})
        self.assertEqual(result["deleted"], {"2": "merge_sources"})

    def test_merge_conflict_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "^merge_conflict$"):
            execute(fixture(
                [("a", "1", None), ("a", "2", None)],
                [{"op": "merge_sources", "keys": ["key"]}],
            ))

    def test_marks_outliers_without_rounding_huge_decimals(self):
        amounts = [f"123456789012345678901234567890.0000000000000000000{end}" for end in (0, 1, 2, 3, 8)]
        result = execute(fixture(
            [(str(index), amount, None) for index, amount in enumerate(amounts)],
            [{"op": "mark_outliers", "field": "amount", "target": "outlier"}],
        ))
        self.assertEqual([row["values"]["outlier"] for row in result["rows"]], ["false"] * 4 + ["true"])
        self.assertFalse(result["deleted"])

    def test_refuses_unknown_operation_parameters(self):
        with self.assertRaises(ValueError):
            execute(fixture([("a", "1", None)], [
                {"op": "normalize", "field": "label", "mode": "strip", "function": "arbitrary"},
            ]))
