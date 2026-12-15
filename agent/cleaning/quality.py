"""Typed wire values and Pandera quality rules for the trusted P2 jobs."""

from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re

import pandas as pd
import pandera.pandas as pa
from pandera.errors import SchemaErrors

FIELD_ID = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}")
ROW_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
TYPES = {"text", "integer", "decimal", "date", "month", "boolean", "datetime", "time"}
CONVERT_TYPES = TYPES - {"datetime", "time"}
MODES = {"strip", "lower", "upper", "casefold", "iso_date"}
ALIASES = {"string": "text", "number": "decimal"}
BOOLEAN_VALUES = {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}
RULES_VERSION = "p2.quality.v1"
MAX_ROWS = 10_000
MAX_FIELDS = 128
MAX_CELLS = 200_000
MAX_CELL_CHARS = 8192
MAX_TEXT_BYTES = 16 * 1024 * 1024
MAX_ERRORS = 1000
MAX_OPERATIONS = 32


def is_missing(value):
    return value is None or value == ""


def iso_date(value, *, coerce=False):
    if coerce:
        match = re.fullmatch(r"([0-9]{4})([-/])([0-9]{1,2})\2([0-9]{1,2})", value)
        if match:
            return date(int(match[1]), int(match[3]), int(match[4]))
    elif re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return date.fromisoformat(value)
    raise ValueError("type")


def _decimal(value, coerce=False):
    pattern = (
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?"
        if coerce else r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?"
    )
    if len(value) > 1024 or re.fullmatch(pattern, value) is None:
        raise ValueError("type")
    try:
        return Decimal(value)
    except InvalidOperation:
        raise ValueError("type") from None


def typed_value(value, kind, *, coerce=False):
    """Interpret one wire string using a fixed, locale-independent type grammar."""
    if kind == "text":
        return value
    if coerce:
        value = value.strip()
    if kind in {"decimal", "integer"}:
        number = _decimal(value, coerce)
        if kind == "integer" and (
            number != number.to_integral_value()
            or (not coerce and "." in value)
        ):
            raise ValueError("type")
        return number
    if kind == "boolean":
        if value in {"true", "false"}:
            return value == "true"
        if coerce and value.casefold() in BOOLEAN_VALUES:
            return BOOLEAN_VALUES[value.casefold()]
        raise ValueError("type")
    if kind == "date":
        return iso_date(value, coerce=coerce)
    if kind == "month":
        pattern = r"([0-9]{4})-([0-9]{1,2})" if coerce else r"([0-9]{4})-([0-9]{2})"
        match = re.fullmatch(pattern, value)
        if match:
            return date(int(match[1]), int(match[2]), 1)
        if coerce:
            return iso_date(value, coerce=True).replace(day=1)
        raise ValueError("type")
    if kind == "datetime" and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?",
        value,
    ):
        return datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
    if kind == "time" and re.fullmatch(
        r"[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?", value
    ):
        return time.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
    raise ValueError("type")


def canonical_value(value, kind):
    if is_missing(value):
        return value
    parsed = typed_value(value, kind, coerce=True)
    if kind == "integer":
        return format(parsed.to_integral_value(), "f")
    if kind == "decimal":
        return format(parsed, "f")
    if kind == "month":
        return parsed.isoformat()[:7]
    if kind == "date":
        return parsed.isoformat()
    if kind == "boolean":
        return "true" if parsed else "false"
    return parsed


def _valid_id(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def read_rows(rows, fields, *, complete=False):
    if not isinstance(rows, list) or len(rows) > MAX_ROWS or len(rows) * len(fields) > MAX_CELLS:
        raise ValueError("row_limit")
    authorized = set(fields)
    seen = set()
    size = 0
    normalized = []
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"id", "values"}:
            raise ValueError("invalid_row")
        row_id, values = row["id"], row["values"]
        if not _valid_id(row_id, ROW_ID) or row_id in seen or not isinstance(values, dict):
            raise ValueError("invalid_row")
        seen.add(row_id)
        if not values.keys() <= authorized or (complete and values.keys() != authorized):
            raise ValueError("unknown_field")
        for value in values.values():
            if value is not None:
                if not isinstance(value, str) or len(value) > MAX_CELL_CHARS:
                    raise ValueError("invalid_cell")
                try:
                    size += len(value.encode("utf-8"))
                except UnicodeError:
                    raise ValueError("invalid_cell") from None
                if size > MAX_TEXT_BYTES:
                    raise ValueError("cell_limit")
        normalized.append({"id": row_id, "values": {field: values.get(field) for field in fields}})
    return normalized


def _operation_fields(operation, columns):
    name = operation.get("op")
    if name in ("deduplicate", "merge_sources"):
        allowed = {"op", "keys"} | ({"keep"} if name == "deduplicate" else set())
        keys = operation.get("keys")
        if (
            operation.keys() != allowed or not isinstance(keys, list)
            or not keys or len(keys) > len(columns)
            or any(not isinstance(key, str) or key not in columns for key in keys)
            or len(keys) != len(set(keys))
            or (name == "deduplicate" and operation["keep"] not in ("first", "last"))
        ):
            raise ValueError("invalid_operation")
        return
    if not isinstance(operation.get("field"), str) or operation["field"] not in columns:
        raise ValueError("unknown_field")
    if name == "convert_type" and operation.keys() == {"op", "field", "to"}:
        if operation["to"] in tuple(CONVERT_TYPES):
            return
    if name == "normalize" and operation.keys() == {"op", "field", "mode"}:
        if operation["mode"] in tuple(MODES):
            return
    if name == "handle_missing":
        if operation.keys() == {"op", "field", "strategy"} and operation["strategy"] == "drop":
            return
        if (
            operation.keys() == {"op", "field", "strategy", "value"}
            and operation["strategy"] == "fill" and isinstance(operation["value"], str)
            and 0 < len(operation["value"]) <= MAX_CELL_CHARS
        ):
            try:
                operation["value"].encode("utf-8")
            except UnicodeError:
                raise ValueError("invalid_operation") from None
            return
    if name == "mark_outliers" and operation.keys() == {"op", "field", "target"}:
        target = operation["target"]
        if _valid_id(target, FIELD_ID) and target not in columns and len(columns) < MAX_FIELDS:
            columns.append(target)
            return
    raise ValueError("invalid_operation")


def read_request(payload):
    schema = payload.get("schema")
    raw_fields = schema.get("fields") if isinstance(schema, dict) else None
    if not isinstance(raw_fields, list) or not 1 <= len(raw_fields) <= MAX_FIELDS:
        raise ValueError("invalid_schema")
    fields = []
    for definition in raw_fields:
        field = definition.get("field_id") if isinstance(definition, dict) else None
        if not _valid_id(field, FIELD_ID) or field in fields:
            raise ValueError("invalid_schema")
        fields.append(field)
    operations = payload.get("operations")
    if not isinstance(operations, list) or len(operations) > MAX_OPERATIONS:
        raise ValueError("invalid_operation")
    output_fields = fields.copy()
    for operation in operations:
        if not isinstance(operation, dict):
            raise ValueError("invalid_operation")
        _operation_fields(operation, output_fields)
    rows = read_rows(payload.get("rows"), fields)
    if len(rows) * len(output_fields) > MAX_CELLS:
        raise ValueError("row_limit")
    quality = DatasetValidationService(payload.get("rules"))
    if not quality.rules["fields"].keys() <= set(output_fields):
        raise ValueError("unknown_rule_field")
    return rows, fields, output_fields, operations, quality


def _rule_spec(rule):
    if not isinstance(rule, dict) or not rule.keys() <= {"type", "nullable", "unique", "min", "max", "enum", "coerce"}:
        raise ValueError("invalid_rules")
    raw_type = rule.get("type")
    if not isinstance(raw_type, str):
        raise ValueError("invalid_rules")
    kind = ALIASES.get(raw_type, raw_type)
    if kind not in TYPES:
        raise ValueError("invalid_rules")
    normalized = {
        "type": kind, "nullable": rule.get("nullable", True),
        "unique": rule.get("unique", False), "coerce": rule.get("coerce", False),
    }
    if any(not isinstance(normalized[key], bool) for key in ("nullable", "unique", "coerce")):
        raise ValueError("invalid_rules")
    if "enum" in rule:
        if not isinstance(rule["enum"], list) or not 1 <= len(rule["enum"]) <= 100:
            raise ValueError("invalid_rules")
        normalized["enum"] = rule["enum"][:]
    for key in ("min", "max"):
        if key in rule:
            normalized[key] = rule[key]
    return normalized


def _rule_value(value, kind):
    if kind == "boolean" and isinstance(value, bool):
        return value
    if kind in {"decimal", "integer"} and type(value) in (int, float):
        value = str(value)
    if not isinstance(value, str) or len(value) > MAX_CELL_CHARS:
        raise ValueError("invalid_rules")
    try:
        return typed_value(value, kind, coerce=True)
    except ValueError:
        raise ValueError("invalid_rules") from None


def _range_check(bounds, operator, name):
    def compare(value):
        try:
            return operator(value, bounds)
        except TypeError:
            return False

    return pa.Check(compare, element_wise=True, name=name, error=name)


class DatasetValidationService:
    """Build Pandera checks from fixed, data-only versioned JSON rules."""

    rules_version = RULES_VERSION

    def __init__(self, rules):
        if not isinstance(rules, dict) or not rules.keys() <= {"fields", "primary_key", "strict"}:
            raise ValueError("invalid_rules")
        fields, primary = rules.get("fields", {}), rules.get("primary_key", [])
        strict = rules.get("strict", False)
        if (
            not isinstance(strict, bool) or not isinstance(fields, dict) or len(fields) > MAX_FIELDS
            or not all(_valid_id(field, FIELD_ID) for field in fields)
            or not isinstance(primary, list) or len(primary) > len(fields)
            or any(not isinstance(key, str) or key not in fields for key in primary)
            or len(set(primary)) != len(primary)
        ):
            raise ValueError("invalid_rules")
        self.rules = {
            "fields": {field: _rule_spec(rule) for field, rule in fields.items()},
            "primary_key": primary[:],
            "strict": strict,
        }
        self.schema = self._build_schema()
        self.rules_digest = sha256(json.dumps(
            {"version": RULES_VERSION, "rules": self.rules},
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode()).hexdigest()

    def _build_schema(self):
        from operator import ge, le

        columns = {}
        primary = self.rules["primary_key"]
        for field, rule in self.rules["fields"].items():
            kind = rule["type"]
            checks = []
            if "min" in rule:
                checks.append(_range_check(_rule_value(rule["min"], kind), ge, "min"))
            if "max" in rule:
                checks.append(_range_check(_rule_value(rule["max"], kind), le, "max"))
            if "min" in rule and "max" in rule:
                try:
                    if _rule_value(rule["min"], kind) > _rule_value(rule["max"], kind):
                        raise ValueError("invalid_rules")
                except TypeError:
                    raise ValueError("invalid_rules") from None
            if "enum" in rule:
                allowed = [_rule_value(value, kind) for value in rule["enum"]]
                checks.append(pa.Check.isin(allowed, error="enum"))
            if rule["unique"]:
                checks.append(pa.Check(
                    lambda series: series.isna() | ~series.duplicated(keep=False),
                    ignore_na=False, name="unique", error="unique",
                ))
            if field in primary:
                checks.append(pa.Check(
                    lambda series: series.notna(), ignore_na=False,
                    name="primary_key", error="primary_key",
                ))
            columns[field] = pa.Column(object, nullable=rule["nullable"], checks=checks)
        primary_checks = []
        if primary:
            primary_checks.append(pa.Check(
                lambda frame: ~frame[primary].notna().all(axis=1) | ~frame.duplicated(subset=primary, keep=False),
                ignore_na=False, name="primary_key", error="primary_key",
            ))
        return pa.DataFrameSchema(columns, strict=self.rules["strict"], checks=primary_checks, coerce=False)

    def validate(self, rows, columns=None):
        if columns is None:
            columns = tuple(dict.fromkeys(field for row in rows for field in row["values"]))
        normalized = read_rows(rows, columns)
        errors = set()
        ids = [row["id"] for row in normalized]
        fields = self.rules["fields"]
        data = pd.DataFrame([row["values"] for row in normalized], index=ids, columns=columns, dtype=object)
        for field in fields.keys() & data.columns:
            rule = fields[field]
            checked = []
            for row_id, raw in data[field].items():
                value = None
                if not is_missing(raw):
                    try:
                        value = typed_value(raw, rule["type"], coerce=rule["coerce"])
                    except ValueError:
                        errors.add((field, row_id, "type"))
                checked.append(value)
            data[field] = pd.Series(checked, index=ids, dtype=object)
        try:
            self.schema.validate(data, lazy=True)
        except SchemaErrors as error:
            for failure in error.failure_cases.itertuples(index=False):
                self._record_error(failure, errors)
        ordered = sorted(errors, key=lambda error: (error[0] or "", error[1] or "", error[2]))
        return {
            "passed": not ordered,
            "errors": [
                {"field": field, "row_id": row_id, "code": code}
                for field, row_id, code in ordered[:MAX_ERRORS]
            ],
            "error_count": len(ordered),
            "truncated": len(ordered) > MAX_ERRORS,
            "rules_version": RULES_VERSION,
            "rules_digest": self.rules_digest,
        }

    def _record_error(self, failure, errors):
        check = failure.check if isinstance(failure.check, str) else ""
        field = failure.column if _valid_id(failure.column, FIELD_ID) else None
        row_id = failure.index if _valid_id(failure.index, ROW_ID) else None
        code = {
            "not_nullable": "nullable", "column_in_dataframe": "missing_field",
            "column_in_schema": "unexpected_field", "unique": "unique", "enum": "enum",
            "min": "min", "max": "max", "primary_key": "primary_key",
        }.get(check, "schema")
        if code in {"missing_field", "unexpected_field"} and _valid_id(failure.failure_case, FIELD_ID):
            field = failure.failure_case
        if (field, row_id, "type") in errors and code in {"nullable", "primary_key"}:
            return
        if code == "primary_key" and field is not None and field not in self.rules["primary_key"]:
            return
        errors.add((field, row_id, code))
