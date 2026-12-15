"""Lossless bridge between reviewed result tables and individual evidence claims."""

from decimal import Decimal

from .agent_contracts import canonical
from .intent import output_contract


FORMAT = """
For this batch return exactly the listed tables. A table is a nonempty array of flat rows.
Each row contains all and only the 'by' keys (original string identifiers) and every numerical
column under its SHORT name. Numeric values are finite decimal strings in the stated unit.
Example shape for a table named 'sales' with by=['store'] and two columns:
{"sales":[{"store":"A","net":"42","rate":"0.5"}]}. For no grouping, return one row.
Use the exact population and denominator. Never make up missing evidence, groups, or units.
"""


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def batches(tables, width):
    """Keep all measures sharing one row together, even for a wide table."""
    result = []
    for table in tables:
        ids = [table["id"] + "." + k for k in table["columns"]]
        if not result or len(result[-1]) + len(ids) > width:
            result.append([])
        result[-1].extend(ids)
    return result


def layout(plan):
    outputs = output_contract(plan)
    return {
        t["id"]: {
            "by": t["by"],
            "columns": {
                k: {
                    n: v
                    for n, v in outputs[t["id"] + "." + k].items()
                    if n != "group_by"
                }
                for k in t["columns"]
            },
        }
        for t in plan["result_tables"]
    }


def flatten(results, tables):
    """Check row identities once, then project aligned columns into the existing proof protocol."""
    from .agent_contracts import number

    if not isinstance(results, dict) or set(results) != {t["id"] for t in tables}:
        raise ValueError("table_set")
    out = {}
    for table in tables:
        key, by, cols = table["id"], table["by"], table["columns"]
        rows = results[key]
        if not isinstance(rows, list) or not rows or (not by and len(rows) != 1):
            raise ValueError("row_count")
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or set(row) != set(by).union(cols):
                raise ValueError("row_columns")
            groups = {k: row[k] for k in by}
            if any(v is not None and not isinstance(v, str) for v in groups.values()):
                raise ValueError("group_type")
            marker = canonical(groups)
            if marker in seen:
                raise ValueError("duplicate_group")
            seen.add(marker)
            for col in cols:
                mid = f"{key}.{col}"
                v = row[col]
                if type(v) in (int, Decimal):
                    v = str(v)
                number(v)
                if by:
                    out.setdefault(mid, []).append(
                        {"groups": groups, "period": None, "value": v}
                    )
                else:
                    out[mid] = v
    return out
