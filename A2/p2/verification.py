"""Independent DuckDB comparison of immutable inputs and candidate wire data."""

from fractions import Fraction

import duckdb

from .quality import canonical_value, is_missing, read_request, read_rows, typed_value


DUCKDB_CONFIG = {
    "enable_external_access": "false",
    "autoinstall_known_extensions": "false",
    "autoload_known_extensions": "false",
    "allow_unsigned_extensions": "false",
    "allow_community_extensions": "false",
    "memory_limit": "128MB",
    "threads": "1",
    "temp_directory": "",
    "max_temp_directory_size": "0B",
    "lock_configuration": "true",
}
REASONS = {"deduplicate", "handle_missing", "merge_sources"}
BATCH_SIZE = 256

INIT = """
    CREATE TABLE expected (
        row_id VARCHAR PRIMARY KEY, ordinal BIGINT, cells MAP(VARCHAR, VARCHAR), contributors VARCHAR[]
    );
    CREATE TABLE original AS SELECT * FROM expected WHERE false;
    CREATE TABLE candidate AS SELECT * FROM expected WHERE false;
    CREATE TABLE expected_deleted (row_id VARCHAR PRIMARY KEY, reason VARCHAR);
    CREATE TABLE candidate_deleted AS SELECT * FROM expected_deleted WHERE false;
"""
ORIGINAL_INSERT = """
    INSERT INTO original
    SELECT record.row_id, record.ordinal, map(?::VARCHAR[], record.cells), record.contributors
    FROM unnest(?::STRUCT(row_id VARCHAR, ordinal BIGINT, cells VARCHAR[], contributors VARCHAR[])[]) AS batch(record)
"""
CANDIDATE_INSERT = """
    INSERT INTO candidate
    SELECT record.row_id, record.ordinal, map(?::VARCHAR[], record.cells), record.contributors
    FROM unnest(?::STRUCT(row_id VARCHAR, ordinal BIGINT, cells VARCHAR[], contributors VARCHAR[])[]) AS batch(record)
"""
DELETION_INSERT = """
    INSERT INTO candidate_deleted
    SELECT record.row_id, record.reason
    FROM unnest(?::STRUCT(row_id VARCHAR, reason VARCHAR)[]) AS batch(record)
"""
APPLY_PROJECTIONS = """
    UPDATE expected AS e
    SET cells = map_concat(e.cells, map([$field::VARCHAR], [projection.value]))
    FROM unnest($batch::STRUCT(row_id VARCHAR, value VARCHAR)[]) AS records(projection)
    WHERE e.row_id = projection.row_id
"""
KEYED = """
    SELECT row_id, ordinal, list_transform($keys::VARCHAR[], field -> map_extract_value(cells, field)) AS group_key
    FROM expected
"""
COMPLETE_KEY = "NOT list_has_any(list_transform(group_key, value -> coalesce(value, '') = ''), [true])"
REMOVE_EXPECTED = "DELETE FROM expected USING expected_deleted AS d WHERE expected.row_id = d.row_id"
DEDUPE = """
    INSERT INTO expected_deleted
    WITH keyed AS (
""" + KEYED + """
    ), ranked AS (
        SELECT row_id,
            row_number() OVER (PARTITION BY group_key ORDER BY CASE WHEN $keep_first THEN ordinal ELSE -ordinal END) AS rank
        FROM keyed WHERE
""" + COMPLETE_KEY + """
    ) SELECT row_id, 'deduplicate' FROM ranked WHERE rank > 1
"""
MERGE_MEMBERS = """
    CREATE TEMP TABLE merge_members AS
    WITH keyed AS (
""" + KEYED + """
    ), matched AS (
        SELECT row_id, ordinal, first_value(row_id) OVER (PARTITION BY group_key ORDER BY ordinal) AS leader,
            count(*) OVER (PARTITION BY group_key) AS members
        FROM keyed WHERE
""" + COMPLETE_KEY + """
    ) SELECT row_id, ordinal, leader FROM matched WHERE members > 1
"""
MERGE_VALUES = """
    CREATE TEMP TABLE merge_values AS
    SELECT member.leader, cell.key AS field, count(DISTINCT nullif(cell.value, '')) AS choices,
        min(nullif(cell.value, '')) AS value
    FROM merge_members AS member JOIN expected AS e USING (row_id),
        unnest(map_entries(e.cells)) AS entries(cell)
    GROUP BY member.leader, cell.key
"""
MERGE_UPDATE = """
    UPDATE expected AS e
    SET cells = map_concat(e.cells, merged.cells), contributors = ancestry.ids
    FROM (
        SELECT leader, map(list(field ORDER BY field), list(value ORDER BY field)) AS cells
        FROM merge_values WHERE value IS NOT NULL GROUP BY leader
    ) AS merged
    JOIN (
        SELECT m.leader, flatten(list(e.contributors ORDER BY m.ordinal)) AS ids
        FROM merge_members AS m JOIN expected AS e USING (row_id) GROUP BY m.leader
    ) AS ancestry USING (leader)
    WHERE e.row_id = merged.leader
"""
COMPARE = """
    WITH ordered AS (
        SELECT *, row_number() OVER (ORDER BY ordinal) AS candidate_ordinal FROM expected
    )
    SELECT
        (SELECT count(*) FROM original),
        (SELECT count(*) FROM candidate),
        (SELECT count(*) FROM candidate ANTI JOIN original USING (row_id)),
        (SELECT count(*) FROM original ANTI JOIN candidate USING (row_id)),
        (SELECT count(*) FROM candidate ANTI JOIN expected USING (row_id)),
        (SELECT count(*) FROM expected ANTI JOIN candidate USING (row_id)),
        (SELECT count(*) FROM ordered AS e JOIN candidate AS c USING (row_id)
            WHERE e.candidate_ordinal <> c.ordinal),
        (SELECT count(*) FROM expected AS e JOIN candidate AS c USING (row_id)
            WHERE list_sort(map_entries(e.cells)) IS DISTINCT FROM list_sort(map_entries(c.cells))),
        (SELECT count(*) FROM expected AS e JOIN candidate AS c USING (row_id)
            WHERE e.contributors IS DISTINCT FROM c.contributors),
        (SELECT count(*) FROM expected_deleted AS e FULL JOIN candidate_deleted AS c USING (row_id)
            WHERE e.reason IS DISTINCT FROM c.reason)
"""
COMPARE_KEYS = """
    WITH selected AS (SELECT ?::VARCHAR[] AS fields),
    original_groups AS (
        SELECT list_transform(fields, field -> map_extract_value(cells, field)) AS keys, count(*) AS total
        FROM original, selected GROUP BY keys
    ),
    expected_groups AS (
        SELECT list_transform(fields, field -> map_extract_value(cells, field)) AS keys, count(*) AS total
        FROM expected, selected GROUP BY keys
    ),
    candidate_groups AS (
        SELECT list_transform(fields, field -> map_extract_value(cells, field)) AS keys, count(*) AS total
        FROM candidate, selected GROUP BY keys
    )
    SELECT
        (SELECT count(*) FROM original_groups),
        (SELECT count(*) FROM candidate_groups),
        (SELECT count(*) FROM expected_groups AS e FULL JOIN candidate_groups AS c
            ON e.keys IS NOT DISTINCT FROM c.keys WHERE e.total IS DISTINCT FROM c.total),
        (SELECT count(*) FROM original AS o JOIN candidate AS c USING (row_id), selected
            WHERE list_transform(fields, field -> map_extract_value(o.cells, field))
                IS DISTINCT FROM list_transform(fields, field -> map_extract_value(c.cells, field)))
"""
COMPARISON_COLUMNS = (
    "before_rows", "after_rows", "added_rows", "removed_rows", "unexpected_additions",
    "unexpected_deletions", "row_order_mismatches", "value_mismatches", "lineage_mismatches",
    "deletion_reason_mismatches",
)


def _candidate_parts(candidate, columns, original_ids):
    if not isinstance(candidate, dict) or not {"rows", "lineage", "deleted"} <= candidate.keys():
        raise ValueError("invalid_candidate")
    rows = read_rows(candidate["rows"], columns, complete=True)
    lineage, deleted = candidate["lineage"], candidate["deleted"]
    if not isinstance(lineage, dict) or lineage.keys() != {row["id"] for row in rows} or not isinstance(deleted, dict):
        raise ValueError("invalid_candidate")
    contributors = set()
    for ancestors in lineage.values():
        if not isinstance(ancestors, list) or not ancestors or len(ancestors) > len(original_ids):
            raise ValueError("invalid_candidate")
        for ancestor in ancestors:
            if not isinstance(ancestor, str) or ancestor not in original_ids or ancestor in contributors:
                raise ValueError("invalid_candidate")
            contributors.add(ancestor)
    if not deleted.keys() <= original_ids or any(
        not isinstance(reason, str) or reason not in REASONS for reason in deleted.values()
    ):
        raise ValueError("invalid_candidate")
    return rows, lineage, deleted


def _insert_rows(db, sql, columns, rows, lineage=None):
    for start in range(0, len(rows), BATCH_SIZE):
        batch = [{
            "row_id": row["id"], "ordinal": index, "cells": list(row["values"].values()),
            "contributors": [row["id"]] if lineage is None else lineage[row["id"]],
        } for index, row in enumerate(rows[start:start + BATCH_SIZE], start + 1)]
        db.execute(sql, [columns, batch])


def _insert_deletions(db, deleted):
    entries = [{"row_id": row_id, "reason": reason} for row_id, reason in deleted.items()]
    for start in range(0, len(entries), BATCH_SIZE):
        db.execute(DELETION_INSERT, [entries[start:start + BATCH_SIZE]])


def _project(db, field, updated):
    for start in range(0, len(updated), BATCH_SIZE):
        batch = [
            {"row_id": row_id, "value": value}
            for row_id, value in updated[start:start + BATCH_SIZE]
        ]
        db.execute(APPLY_PROJECTIONS, {"field": field, "batch": batch})


def _normalize(value, mode):
    if mode == "strip":
        return value.strip()
    if mode == "lower":
        return value.lower()
    if mode == "upper":
        return value.upper()
    return value.casefold()


def _replay_scalars(db, operation):
    field = operation["field"]
    rows = db.execute(
        "SELECT row_id, map_extract_value(cells, ?) FROM expected ORDER BY ordinal", [field]
    ).fetchall()
    if operation["op"] == "mark_outliers":
        _mark_outliers(db, operation["target"], rows)
        return
    mode = operation.get("mode")
    target_kind = operation.get("to", "date")
    changed = []
    for row_id, old in rows:
        if old is None:
            continue
        try:
            new = _normalize(old, mode) if mode and mode != "iso_date" else canonical_value(old, target_kind)
        except ValueError:
            continue
        if old != new:
            changed.append((row_id, new))
    _project(db, field, changed)


def _mark_outliers(db, marker, rows):
    amounts = {}
    for row_id, value in rows:
        if not is_missing(value):
            try:
                amounts[row_id] = Fraction(typed_value(value, "decimal", coerce=True))
            except ValueError:
                raise ValueError("outlier_requires_decimal") from None
    outlying = set()
    if amounts:
        ordered = sorted(amounts.values())
        far = len(ordered) - 1
        lower_index, lower_weight = divmod(far, 4)
        upper_index, upper_weight = divmod(3 * far, 4)
        lower = (ordered[lower_index] * (4 - lower_weight) + ordered[min(lower_index + 1, far)] * lower_weight) / 4
        upper = (ordered[upper_index] * (4 - upper_weight) + ordered[min(upper_index + 1, far)] * upper_weight) / 4
        outlying = {
            row_id for row_id, number in amounts.items()
            if 2 * number < 5 * lower - 3 * upper or 2 * number > 5 * upper - 3 * lower
        }
    _project(db, marker, [(row_id, "true" if row_id in outlying else "false") for row_id, _ in rows])


def _merge(db, keys):
    db.execute(MERGE_MEMBERS, {"keys": keys})
    db.execute(MERGE_VALUES)
    if db.execute("SELECT EXISTS (SELECT 1 FROM merge_values WHERE choices > 1)").fetchone()[0]:
        raise ValueError("merge_conflict")
    db.execute(MERGE_UPDATE)
    db.execute("INSERT INTO expected_deleted SELECT row_id, 'merge_sources' FROM merge_members WHERE row_id <> leader")
    db.execute(REMOVE_EXPECTED)
    db.execute("DROP TABLE merge_values; DROP TABLE merge_members")


def _replay(db, operations):
    for operation in operations:
        kind = operation["op"]
        if kind == "deduplicate":
            db.execute(DEDUPE, {"keys": operation["keys"], "keep_first": operation["keep"] == "first"})
            db.execute(REMOVE_EXPECTED)
        elif kind == "merge_sources":
            _merge(db, operation["keys"])
        elif kind == "handle_missing":
            field = operation["field"]
            if operation["strategy"] == "fill":
                db.execute("""
                    UPDATE expected SET cells = map_concat(cells, map([$field::VARCHAR], [$value::VARCHAR]))
                    WHERE coalesce(map_extract_value(cells, $field), '') = ''
                """, {"field": field, "value": operation["value"]})
            else:
                db.execute("""
                    INSERT INTO expected_deleted SELECT row_id, 'handle_missing' FROM expected
                    WHERE coalesce(map_extract_value(cells, ?), '') = ''
                """, [field])
                db.execute(REMOVE_EXPECTED)
        else:
            _replay_scalars(db, operation)


def _compare_groups(db, operations, primary_key):
    key_sets = []
    for keys in [primary_key] + [op["keys"] for op in operations if "keys" in op]:
        if keys and keys not in key_sets:
            key_sets.append(keys)
    groups = []
    for keys in key_sets or [[]]:
        before, after, mismatch, altered = db.execute(COMPARE_KEYS, [keys]).fetchone()
        groups.append({
            "fields": keys, "before_groups": before, "after_groups": after,
            "group_count_mismatches": mismatch, "changed_keys": altered,
        })
    return groups


def verify(payload):
    rows, fields, output_fields, operations, quality = read_request(payload)
    original_ids = {row["id"] for row in rows}
    try:
        output, lineage, deleted = _candidate_parts(payload.get("candidate"), output_fields, original_ids)
    except ValueError:
        return {
            "passed": False, "comparison": {"candidate_shape_valid": False},
            "quality": {
                "passed": False, "errors": [], "error_count": 0, "truncated": False,
                "rules_digest": quality.rules_digest, "rules_version": quality.rules_version,
            },
        }
    with duckdb.connect(":memory:", config=DUCKDB_CONFIG) as db:
        db.execute(INIT)
        _insert_rows(db, ORIGINAL_INSERT, fields, rows)
        db.execute("INSERT INTO expected SELECT * FROM original")
        _replay(db, operations)
        _insert_rows(db, CANDIDATE_INSERT, output_fields, output, lineage)
        _insert_deletions(db, deleted)
        counts = db.execute(COMPARE).fetchone()
        groups = _compare_groups(db, operations, quality.rules["primary_key"])
    comparison = dict(zip(COMPARISON_COLUMNS, counts))
    comparison.update(candidate_shape_valid=True, groups=groups)
    quality_report = quality.validate(output, output_fields)
    for error in quality_report["errors"]:
        if error["row_id"] not in original_ids:
            error["row_id"] = None
    passed = not any(counts[4:]) and not any(group["group_count_mismatches"] for group in groups)
    return {"passed": passed and quality_report["passed"], "comparison": comparison, "quality": quality_report}
