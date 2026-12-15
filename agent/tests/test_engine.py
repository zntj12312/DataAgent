import json
from pathlib import Path
import unittest

from sandbox_runtime.engine import AnalysisProblem, MAX_BYTES, MAX_OUTPUT, MAX_ROWS, analyze, encode_result
from sandbox_runtime.params import GroupParams, Where
from pydantic import ValidationError


SALES = (Path(__file__).parent / "fixtures" / "sales.csv").read_bytes()


class EngineTest(unittest.TestCase):
    def result(self, operation, **args):
        return analyze(SALES, operation, args)

    def test_schema_and_description(self):
        schema = self.result("schema")
        self.assertEqual(schema["row_count"], 9)
        self.assertEqual([column["dtype"] for column in schema["columns"]], ["date", "str", "float64"])
        col = self.result("describe", columns=["amount"])["columns"][0]
        self.assertEqual((col["missing_count"], col["nonfinite_count"]), (1, 1))
        self.assertAlmostEqual(col["missing_ratio"], 1 / 9)
        stats = col["statistics"]
        self.assertEqual((stats["valid_count"], stats["minimum"], stats["maximum"]), (7, 10, 1000))
        self.assertEqual((stats["q1"], stats["median"], stats["q3"]), (25, 40, 55))
        self.assertAlmostEqual(stats["mean"], 1210 / 7)
        self.assertAlmostEqual(stats["stddev"], 365.13533042395323, places=8)

    def test_iqr_and_logical_row_positions(self):
        iqr = self.result("iqr", columns=["amount"], max_details=10)
        out = iqr["columns"][0]["anomalies"]
        self.assertEqual((out["lower_bound"], out["upper_bound"], out["count"]), (-20, 100, 1))
        self.assertEqual(out["details"], [{"row_number": 8, "value": 1000.0}])
        self.assertFalse(out["truncated"])
        other = analyze(b"x,y\n\"two\nlines\",10\nfoo,20\nNA,30\nfoo,40\nfoo,200\n", "iqr", {"columns": ["y"]})
        self.assertEqual(other["columns"][0]["anomalies"]["details"][0]["row_number"], 5)

    def test_filter_totals_and_empty(self):
        where = [{"column": "amount", "op": "ge", "value": 40}]
        filtered = self.result("filter", conditions=where, columns=["amount"], limit=2)
        self.assertEqual(filtered["matched_count"], 4)
        self.assertTrue(filtered["truncated"])
        self.assertEqual(filtered["rows"], [
            {"row_number": 4, "values": {"amount": 40.0}},
            {"row_number": 6, "values": {"amount": 50.0}},
        ])
        empty = self.result("filter", conditions=[{"column": "category", "op": "eq", "value": "C"}])
        self.assertEqual((empty["matched_count"], empty["rows"]), (0, []))

    def test_group_and_trend(self):
        groups = self.result("group", group_by="category", value_column="amount", aggregation="sum")
        self.assertEqual([(row["key"], row["row_count"], row["valid_count"], row["value"])
                          for row in groups["groups"]], [("A", 4, 3, 100), ("B", 5, 4, 1110)])
        trend = self.result("trend", date_column="date", value_column="amount", grain="month", aggregation="sum")
        self.assertEqual([(row["period"], row["value"]) for row in trend["periods"]],
                         [("2026-01", 150), ("2026-02", 1060)])

    def test_na_bool_integer_precision_and_nonfinite(self):
        raw = b'label,flag,huge,nonfinite,empty\nNA,true,18446744073709551615,inf,\n,false,18446744073709551614,-inf,\n'
        result = analyze(raw, "describe", {})
        label, flag, huge, nonfinite, empty = result["columns"]
        self.assertEqual(label["missing_count"], 1)
        self.assertIsNone(flag["statistics"])
        self.assertEqual(huge["statistics"]["maximum"], "18446744073709551615")
        self.assertEqual(huge["statistics"]["q1"], "18446744073709551614.25")
        self.assertEqual(nonfinite["nonfinite_count"], 2)
        self.assertEqual(empty["missing_count"], 2)
        json.dumps(result, allow_nan=False)

    def test_rejects_malformed_structure_unknown_columns_and_wrong_types(self):
        for raw in (b"", b"a,b\n", b"a,a\n1,2\n", b"a, \n1,2\n", b"a,b\n1\n", b"a,b\n\x00,2\n",
                    b"a,b\n\"open,2\n", b"a,b\n,,,1\n", b"a,b\n,\n", b"\xff\n"):
            with self.subTest(raw=raw), self.assertRaises(AnalysisProblem):
                analyze(raw, "schema", {})
        for operation, arguments in (
            ("describe", {"columns": ["../amount"]}),
            ("group", {"group_by": "category", "value_column": "category", "aggregation": "sum"}),
            ("filter", {"conditions": [{"column": "amount", "op": "gt", "value": "40"}]}),
            ("trend", {"date_column": "category", "value_column": "amount", "grain": "week"}),
        ):
            with self.subTest(operation=operation), self.assertRaises(AnalysisProblem):
                self.result(operation, **arguments)

    def test_insufficient_constant_and_strict_iqr(self):
        for data, reason in ((b"x\n1\n2\n3\n", "insufficient_values"), (b"x\n3\n3\n3\n3\n", "zero_iqr"),
                             (b"x\ninf\n-inf\ninf\n-inf\n", "no_finite_values")):
            anomaly = analyze(data, "iqr", {})["columns"][0]["anomalies"]
            self.assertEqual(anomaly["skip_reason"], reason)
        at_fence = analyze(b"x\n1\n2\n3\n4\n7\n", "iqr", {})["columns"][0]["anomalies"]
        self.assertEqual(at_fence["upper_bound"], 7)
        self.assertEqual(at_fence["count"], 0)

    def test_rejects_extra_fields_host_path_and_bad_aggregation(self):
        with self.assertRaises(ValidationError):
            GroupParams(group_by="category", value_column="amount", aggregation="sql", path="D:/data.csv")
        with self.assertRaises(ValidationError):
            Where(column="amount", op="gt", value=float("inf"))

    def test_limits_and_finite_output(self):
        for raw in (b"x" * (MAX_BYTES + 1), b"x\n" + b"1\n" * (MAX_ROWS + 1),
                    b"x\n" + b"1" * 4097):
            with self.assertRaisesRegex(AnalysisProblem, "exceeds"):
                analyze(raw, "schema", {})
        result = analyze(b"x\n-1.7e308\n-1.6e308\n1.6e308\n1.7e308\n", "iqr", {})
        json.dumps(result, allow_nan=False)
        self.assertEqual(result["columns"][0]["anomalies"]["skip_reason"], "nonfinite_bounds")
        too_big = encode_result({"data": "x" * MAX_OUTPUT})
        self.assertEqual(json.loads(too_big)["error"]["code"], "output_limit")


if __name__ == "__main__":
    unittest.main()
