"""Bounded, deterministic CSV computation, also the isolated AIO entry point."""

import base64
import csv
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
import hashlib
import io
import json
import math
import operator
import os
import re
import stat
import statistics
import sys

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 20_000
MAX_COLUMNS = 32
MAX_CELL = 4096
MAX_OUTPUT = 64 * 1024
UPLOADS = "/mnt/user-data/uploads"
INPUT_NAME = "dataset.csv"
WIRE_PREFIX = "DATAAGENT_A2 "
INTEGER_TOKEN = re.compile(r"[+-]?[0-9]+")
FLOAT_TOKEN = re.compile(r"(?i)[+-]?(?:(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?|inf(?:inity)?|nan)")
DATE_TOKEN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
NUMERIC_DTYPES = frozenset({"int64", "uint64", "Int64", "UInt64", "float64"})
OPERATORS = {"eq": operator.eq, "ne": operator.ne, "lt": operator.lt,
             "le": operator.le, "gt": operator.gt, "ge": operator.ge}


class AnalysisProblem(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass
class Column:
    name: str
    dtype: str
    values: list

    @property
    def numeric(self):
        return self.dtype in NUMERIC_DTYPES

    def finite_items(self):
        return [(row, value) for row, value in enumerate(self.values, 1) if is_finite(value)]


def is_finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def is_date(value):
    if not DATE_TOKEN.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def make_column(name, cells):
    tokens = [value.strip() for value in cells if value != ""]
    has_missing = len(tokens) != len(cells)
    if not tokens:
        return Column(name, "float64", [None] * len(cells))
    if all(value.lower() in {"true", "false"} for value in tokens):
        return Column(name, "boolean" if has_missing else "bool",
                      [None if value == "" else value.strip().lower() == "true" for value in cells])
    if all(is_date(value) for value in tokens):
        return Column(name, "date", [value.strip() if value else None for value in cells])
    if all(len(value) <= 21 and INTEGER_TOKEN.fullmatch(value) for value in tokens):
        numbers = [int(value) for value in tokens]
        low, high = min(numbers), max(numbers)
        if -(2**63) <= low and high < 2**63:
            return integer_column(name, cells, "Int64" if has_missing else "int64")
        if 0 <= low and high < 2**64:
            return integer_column(name, cells, "UInt64" if has_missing else "uint64")
    if all(FLOAT_TOKEN.fullmatch(value) for value in tokens):
        # Avoid silently rounding integer tokens outside the signed/unsigned 64-bit envelope.
        if not all(INTEGER_TOKEN.fullmatch(value) for value in tokens):
            return Column(name, "float64", [float(value) if value != "" else None for value in cells])
    return Column(name, "str", [value if value != "" else None for value in cells])


def integer_column(name, cells, dtype):
    return Column(name, dtype, [int(value) if value != "" else None for value in cells])


def read_table(raw):
    if len(raw) > MAX_BYTES:
        raise AnalysisProblem("input_limit", "CSV exceeds the byte limit.")
    try:
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        header = next(reader, [])
        if (not header or len(header) > MAX_COLUMNS or any(
            not name.strip() or len(name) > 80 or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
            for name in header
        ) or len({name.strip() for name in header}) != len(header)):
            raise AnalysisProblem("invalid_csv", "CSV requires bounded nonempty unique column names.")
        rows = []
        for row in reader:
            if len(row) != len(header) or any("\x00" in cell for cell in row):
                raise AnalysisProblem("invalid_csv", "CSV row shape or content is invalid.")
            if len(rows) >= MAX_ROWS or any(len(cell) > MAX_CELL for cell in row):
                raise AnalysisProblem("input_limit", "CSV exceeds the row or cell limit.")
            rows.append(row)
    except (UnicodeError, csv.Error):
        raise AnalysisProblem("invalid_csv", "CSV must be well-formed UTF-8.") from None
    if not any(cell.strip() for row in rows for cell in row):
        raise AnalysisProblem("invalid_csv", "CSV requires at least one row with data.")
    return {name: make_column(name, cells) for name, cells in zip(header, zip(*rows, strict=True), strict=True)}


def selected(table, names=None):
    names = list(table) if names is None else names
    if not names or len(set(names)) != len(names) or any(name not in table for name in names):
        raise AnalysisProblem("unknown_column", "Select distinct columns present in the CSV.")
    return [table[name] for name in names]


def precise(value):
    if isinstance(value, Fraction):
        rounded = float(value)
        if rounded == value:
            return int(value) if value.denominator == 1 else rounded
        # The AIO image runs Python 3.10, where Fraction does not support fixed-point formatting.
        decimal_value = Decimal(value.numerator) / Decimal(value.denominator)
        return format(decimal_value, ".3f").rstrip("0").rstrip(".")
    if type(value) is int and float(value) != value:
        return str(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def numeric_value(function, values):
    try:
        result = function(values)
    except OverflowError:
        return None
    return precise(result)


def quartile(ordered, quarter):
    index, remainder = divmod((len(ordered) - 1) * quarter, 4)
    lower = Fraction(ordered[index])
    if not remainder:
        return lower
    return (lower * (4 - remainder) + Fraction(ordered[index + 1]) * remainder) / 4


def profile(column):
    missing = column.values.count(None)
    nonfinite = sum(isinstance(value, float) and not math.isfinite(value) for value in column.values)
    return {"name": column.name, "dtype": column.dtype, "missing_count": missing,
            "missing_ratio": missing / len(column.values), "nonfinite_count": nonfinite}


def describe(column, values, quartiles):
    if not column.numeric:
        return None
    if not values:
        return dict.fromkeys(("minimum", "maximum", "mean", "median", "stddev", "q1", "q3")) | {"valid_count": 0}
    cast_quartile = precise if column.dtype != "float64" else lambda value: float(value)
    return {"valid_count": len(values), "minimum": precise(values[0]), "maximum": precise(values[-1]),
            "mean": numeric_value(lambda items: float(statistics.mean(items)), values),
            "median": cast_quartile(quartiles[1]), "q1": cast_quartile(quartiles[0]),
            "q3": cast_quartile(quartiles[2]),
            "stddev": numeric_value(statistics.stdev, values) if len(values) > 1 else None}


def anomalies(column, items, quartiles, budget):
    result = {"skip_reason": None, "lower_bound": None, "upper_bound": None,
              "count": 0, "details": [], "truncated": False}
    if not column.numeric:
        return result | {"skip_reason": "non_numeric"}
    if not items:
        return result | {"skip_reason": "no_finite_values"}
    if len(items) < 4:
        return result | {"skip_reason": "insufficient_values"}
    low, _, high = quartiles
    spread = high - low
    if not spread:
        return result | {"skip_reason": "zero_iqr"}
    lower, upper = low - Fraction(3, 2) * spread, high + Fraction(3, 2) * spread
    if column.dtype == "float64":
        try:
            lower, upper = float(lower), float(upper)
        except OverflowError:
            return result | {"skip_reason": "nonfinite_bounds"}
    flagged = [(row, value) for row, value in items if value < lower or value > upper]
    return result | {"lower_bound": precise(lower), "upper_bound": precise(upper), "count": len(flagged),
                     "details": [{"row_number": row, "value": precise(value)} for row, value in flagged[:budget]],
                     "truncated": len(flagged) > budget}


def describe_table(table, args, *, detect):
    columns = []
    budget = args.get("max_details", 100)
    for column in selected(table, args.get("columns")):
        items = column.finite_items() if column.numeric else []
        values = sorted(value for _, value in items)
        quartiles = tuple(quartile(values, quarter) for quarter in (1, 2, 3)) if values else ()
        row = profile(column) | {"statistics": describe(column, values, quartiles)}
        if detect:
            row["anomalies"] = anomalies(column, items, quartiles, budget)
            budget -= len(row["anomalies"]["details"])
        columns.append(row)
    result = {"columns": columns}
    if detect:
        result["anomaly_count"] = sum(row["anomalies"]["count"] for row in columns)
        result["anomaly_details_truncated"] = any(row["anomalies"]["truncated"] for row in columns)
    return result


def operand(column, raw):
    valid = False
    if column.numeric:
        valid = is_finite(raw)
    elif column.dtype in {"bool", "boolean"}:
        valid = type(raw) is bool
    elif isinstance(raw, str):
        valid = column.dtype != "date" or is_date(raw)
    if not valid:
        raise AnalysisProblem("wrong_type", "Filter value does not match the column type.")
    return raw


def conditions(table, specs):
    predicates = []
    for spec in specs:
        column = selected(table, [spec["column"]])[0]
        op = spec["op"]
        if op == "is_missing":
            predicates.append(lambda index, col=column: col.values[index] is None)
        elif op == "is_nonfinite":
            if not column.numeric:
                raise AnalysisProblem("wrong_type", "is_nonfinite requires a numeric column.")
            predicates.append(lambda index, col=column: isinstance(col.values[index], float)
                              and not math.isfinite(col.values[index]))
        else:
            compare = OPERATORS[op]
            target = operand(column, spec["value"])

            def predicate(index, col=column, cmp=compare, ref=target):
                cell = col.values[index]
                return cell is not None and (not col.numeric or is_finite(cell)) and cmp(cell, ref)

            predicates.append(predicate)
    return predicates


def filter_table(table, args):
    cols = selected(table, args.get("columns"))
    predicates = conditions(table, args["conditions"])
    matched = [index for index in range(len(cols[0].values))
               if all(predicate(index) for predicate in predicates)]
    rows = [{"row_number": index + 1, "values": {col.name: precise(col.values[index]) for col in cols}}
            for index in matched[:args.get("limit", 20)]]
    return {"matched_count": len(matched), "rows": rows, "truncated": len(rows) < len(matched)}


def aggregate(values, aggregation):
    if aggregation == "count":
        return len(values)
    if not values:
        return None
    fun = {"sum": sum if all(type(v) is int for v in values) else math.fsum,
           "mean": lambda items: float(statistics.mean(items)), "min": min, "max": max}[aggregation]
    return numeric_value(fun, values)


def aggregate_table(table, args, *, trend):
    key = selected(table, [args["date_column" if trend else "group_by"]])[0]
    value = selected(table, [args["value_column"]])[0]
    grain = args.get("grain", "day")
    if not value.numeric or (trend and (key.dtype != "date" or grain not in {"day", "month"})):
        raise AnalysisProblem("wrong_type", "Aggregation requires numeric values and a valid ISO date column for trends.")
    buckets = {}
    excluded = 0
    for k, number in zip(key.values, value.values, strict=True):
        if k is None or (key.numeric and not is_finite(k)):
            excluded += 1
            continue
        if trend and grain == "month":
            k = k[:7]
        buckets.setdefault(k, []).append(number)
    aggregation = args.get("aggregation", "sum")
    rows = []
    for k in sorted(buckets)[:args.get("limit", 50)]:
        numbers = [number for number in buckets[k] if is_finite(number)]
        rows.append({"period" if trend else "key": precise(k), "row_count": len(buckets[k]),
                     "valid_count": len(numbers), "value": aggregate(numbers, aggregation)})
    result = {"aggregation": aggregation, "bucket_count": len(buckets), "excluded_key_rows": excluded,
              "truncated": len(rows) < len(buckets), "periods" if trend else "groups": rows}
    return result | ({"grain": grain} if trend else {})


def analyze(raw, operation, args):
    table = read_table(raw)
    if operation == "schema":
        result = {"columns": [profile(column) for column in table.values()]}
    elif operation in {"describe", "iqr"}:
        result = describe_table(table, args, detect=operation == "iqr")
    elif operation == "filter":
        result = filter_table(table, args)
    elif operation in {"group", "trend"}:
        result = aggregate_table(table, args, trend=operation == "trend")
    else:
        raise AnalysisProblem("invalid_operation", "Unsupported operation.")
    return {"row_count": len(next(iter(table.values())).values), "column_count": len(table)} | result


def read_current_input():
    directory = os.open(UPLOADS, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with os.fdopen(os.open(INPUT_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise AnalysisProblem("input_unavailable", "The current task requires one regular CSV input.")
            if info.st_size > MAX_BYTES:
                raise AnalysisProblem("input_limit", "CSV exceeds the byte limit.")
            return file.read(MAX_BYTES + 1)
    finally:
        os.close(directory)


def failure(code, detail):
    return {"schema_version": 1, "status": "error", "error": {"code": code, "message": detail}}


def encode_result(envelope):
    encoded = json.dumps(envelope, allow_nan=False, separators=(",", ":"))
    if len(encoded) > MAX_OUTPUT:
        encoded = json.dumps(failure("output_limit", "Narrow the columns, rows, or anomaly detail limit."))
    return encoded


def main():
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
    try:
        operation, args = json.loads(base64.urlsafe_b64decode(sys.argv[1]))
        raw = read_current_input()
        result = {"schema_version": 1, "status": "ok", "operation": operation,
                  "input_sha256": hashlib.sha256(raw).hexdigest(), "data": analyze(raw, operation, args)}
    except AnalysisProblem as error:
        result = failure(error.code, str(error))
    except OSError:
        result = failure("input_unavailable", "Upload dataset.csv to the current task.")
    except (KeyError, ValueError, IndexError, TypeError, MemoryError):
        result = failure("invalid_input", "The bounded analysis could not read the request.")
    print(WIRE_PREFIX + encode_result(result))


if __name__ == "__main__":
    main()
