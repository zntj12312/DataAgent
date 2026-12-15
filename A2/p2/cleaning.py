"""Deterministic cleaning for the private, trusted Pandas entry point."""

from fractions import Fraction

import pandas as pd

from .quality import canonical_value, is_missing, read_request, read_rows, typed_value


NORMALIZE_TEXT = {
    "strip": str.strip,
    "lower": str.lower,
    "upper": str.upper,
    "casefold": str.casefold,
}


def _convert(series, kind):
    converted = []
    failures = 0
    for value in series:
        try:
            converted.append(canonical_value(value, kind))
        except ValueError:
            converted.append(value)
            failures += 1
    return pd.Series(converted, index=series.index, dtype=object), failures


def _complete_keys(frame, keys):
    values = frame[keys]
    return values.notna().all(axis=1) & values.ne("").all(axis=1)


def _merge(frame, keys, lineage):
    complete = frame.loc[_complete_keys(frame, keys)]
    removed = []
    for _, group in complete.groupby(keys, sort=False):
        if len(group) < 2:
            continue
        lead, *others = group.index
        for field in frame.columns:
            distinct = list(dict.fromkeys(value for value in group[field] if not is_missing(value)))
            if len(distinct) > 1:
                raise ValueError("merge_conflict")
            if distinct:
                frame.at[lead, field] = distinct[0]
        for row_id in others:
            lineage[lead].extend(lineage[row_id])
        removed.extend(others)
    return removed


def _outliers(series):
    numbers = {}
    for row_id, value in series.items():
        if not is_missing(value):
            try:
                numbers[row_id] = Fraction(typed_value(value, "decimal", coerce=True))
            except ValueError:
                raise ValueError("outlier_requires_decimal") from None
    if not numbers:
        return set()
    ordered = sorted(numbers.values())

    def quartile(part):
        index, remainder = divmod((len(ordered) - 1) * part, 4)
        low, high = ordered[index], ordered[min(index + 1, len(ordered) - 1)]
        return low + (high - low) * Fraction(remainder, 4)

    first, third = quartile(1), quartile(3)
    margin = (third - first) * Fraction(3, 2)
    return {row_id for row_id, number in numbers.items() if number < first - margin or number > third + margin}


def _missing_counts(frame):
    return {field: int((frame[field].isna() | frame[field].eq("")).sum()) for field in frame}


def execute(payload):
    rows, fields, output_fields, operations, quality = read_request(payload)
    source = {row["id"]: row["values"] for row in rows}
    frame = pd.DataFrame(list(source.values()), index=list(source), columns=fields, dtype=object)
    lineage = {row_id: [row_id] for row_id in frame.index}
    deleted = {}
    missing_before = _missing_counts(frame)
    conversions = []
    duplicates = 0
    outliers = set()
    risks = set()
    for position, operation in enumerate(operations):
        name = operation["op"]
        field = operation.get("field")
        removed = []
        if name == "convert_type":
            attempted = int((frame[field].notna() & frame[field].ne("")).sum())
            frame[field], failed = _convert(frame[field], operation["to"])
            conversions.append({
                "operation": position, "field": field, "to": operation["to"],
                "attempted": attempted, "succeeded": attempted - failed, "failed": failed,
            })
            if failed:
                risks.add("conversion_failed")
        elif name == "normalize":
            mode = operation["mode"]
            if mode == "iso_date":
                frame[field], failed = _convert(frame[field], "date")
                if failed:
                    risks.add("normalization_failed")
            else:
                frame[field] = frame[field].map(NORMALIZE_TEXT[mode], na_action="ignore")
        elif name == "deduplicate":
            complete = frame.loc[_complete_keys(frame, operation["keys"])]
            repeated = complete.duplicated(subset=operation["keys"], keep=operation["keep"])
            removed = complete.index[repeated].tolist()
            duplicates += len(removed)
            risks.add("deduplicate")
        elif name == "handle_missing":
            missing = frame[field].isna() | frame[field].eq("")
            if operation["strategy"] == "fill":
                frame.loc[missing, field] = operation["value"]
                risks.add("fill_missing")
            else:
                removed = frame.index[missing].tolist()
                risks.add("drop_missing")
        elif name == "mark_outliers":
            marked = _outliers(frame[field])
            frame[operation["target"]] = ["true" if row_id in marked else "false" for row_id in frame.index]
            outliers.update(marked)
        elif name == "merge_sources":
            removed = _merge(frame, operation["keys"], lineage)
            risks.add("merge_sources")
        if removed:
            frame = frame.drop(index=removed)
            for row_id in removed:
                del lineage[row_id]
                deleted[row_id] = name

    output = read_rows(
        [{"id": row_id, "values": values} for row_id, values in frame.to_dict(orient="index").items()],
        output_fields, complete=True,
    )
    affected = len(deleted) + sum(
        row["values"] != source[row["id"]] or lineage[row["id"]] != [row["id"]] for row in output
    )
    return {
        "rows": output, "lineage": lineage, "deleted": deleted,
        "summary": {
            "affected_rows": affected,
            "deleted_rows": len(deleted),
            "added_rows": 0,
            "missing_before": missing_before,
            "missing_after": _missing_counts(frame),
            "conversions": conversions,
            "duplicate_rows": duplicates,
            "outlier_rows": len(outliers),
            "risk_codes": sorted(risks),
            "before_quality": quality.validate(rows, fields),
            "after_quality": quality.validate(output, output_fields),
        },
    }
