"""Score fixed P5 gold cases using production services and keep per-case evidence."""

import argparse
import csv
import json
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
from io import BytesIO, StringIO
from uuid import UUID


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


def measure(samples, category, name, expected, actual, *, exceptions=False, **evidence):
    samples.append(
        {
            "category": category,
            "name": name,
            "expected": expected,
            "observed": actual,
            "matches": actual == expected,
            "count_mismatches": exceptions,
            "evidence": evidence,
        }
    )


def error_code(call, error_type):
    try:
        call()
    except error_type as error:
        return str(error)
    return None


def document_metrics(samples):
    from app.schemas.workflow_documents import (
        DocumentParseResult,
        ExtractionSchema,
        SourceLocation,
    )
    from app.services.document_evidence import (
        EvidenceError,
        mark_conflicts,
        render_standard_csv,
    )
    from app.services.workflow_extraction import (
        ExtractionOutcome,
        prepare_catalog,
        validated_records,
    )

    sources = {
        1: [("Store", "Amount CNY"), ("North", "10.50"), ("South", "4")],
        2: [("Store", "Amount CNY"), ("North", "11.50")],
    }
    source_docs = []
    for key, rows in sources.items():
        source_docs.append(
            DocumentParseResult.model_validate(
                {
                    "document_id": str(UUID(int=key)),
                    "document_type": "csv",
                    "parser_version": "1",
                    "parse_status": "ok",
                    "tables": [
                        {
                            "table_id": "table-1",
                            "header": True,
                            "location": {"kind": "csv", "table": 1},
                            "rows": [
                                {
                                    "row": row,
                                    "cells": [
                                        {
                                            "value": value,
                                            "data_type": "text",
                                            "location": {
                                                "kind": "csv",
                                                "table": 1,
                                                "row": row,
                                                "column": column,
                                            },
                                        }
                                        for column, value in enumerate(cells, 1)
                                    ],
                                }
                                for row, cells in enumerate(rows, 1)
                            ],
                        }
                    ],
                }
            )
        )
    schema = ExtractionSchema.model_validate(
        {
            "fields": [
                {
                    "field_id": "store",
                    "display_name": "store",
                    "data_type": "text",
                    "description": "Store",
                    "semantic_definition": "Store name",
                },
                {
                    "field_id": "amount",
                    "display_name": "amount",
                    "data_type": "decimal",
                    "unit": "CNY",
                    "description": "Amount",
                    "semantic_definition": "Reported amount in yuan",
                },
            ],
        }
    )
    packet, evidence = prepare_catalog("Compare store amounts", source_docs, schema)
    output = ExtractionOutcome.model_validate(
        {
            "schema": packet["schema"],
            "table_mappings": [
                {
                    "document_id": table["document_id"],
                    "table_id": table["table_id"],
                    "columns": {1: "store", 2: "amount"},
                }
                for table in packet["tables"]
            ],
            "candidates": [],
        }
    )
    records = validated_records(output, schema, source_docs, evidence, ["store"])
    gold = {
        (1, 2, 1, "store", "North", None),
        (1, 2, 2, "amount", "10.5", "CNY"),
        (1, 3, 1, "store", "South", None),
        (1, 3, 2, "amount", "4", "CNY"),
        (2, 2, 1, "store", "North", None),
        (2, 2, 2, "amount", "11.5", "CNY"),
    }
    conflicts = {(1, 2, 2, "amount", "10.5", "CNY"), (2, 2, 2, "amount", "11.5", "CNY")}

    def fact(record):
        location = record.source_location
        return (
            record.document_id.int,
            location.row,
            location.column,
            record.field_id,
            record.normalized_value,
            record.unit,
        )

    observed = {fact(record) for record in records}
    marked = {fact(record) for record in records if record.conflict_group_id}
    for name, positive, candidates in (
        ("document_field_precision", gold, [fact(record) for record in records]),
        ("document_field_recall", observed, sorted(gold)),
        ("conflict_precision", conflicts, sorted(marked)),
        ("conflict_recall", marked, sorted(conflicts)),
    ):
        for item in sorted(candidates):
            measure(samples, "normal", name, True, item in positive, field=item)

    measure(
        samples,
        "refusal",
        "unresolved_conflict_rejected",
        "unresolved_conflict",
        error_code(lambda: render_standard_csv(schema, records), EvidenceError),
    )
    selected = next(
        record
        for record in records
        if fact(record) == (1, 2, 2, "amount", "10.5", "CNY")
    )
    published, rows = render_standard_csv(
        schema, records, resolutions={str(selected.conflict_group_id): str(selected.id)}
    )
    known_sources = {
        (str(record.document_id), record.field_id, record.source_location)
        for record in records
    }
    for record, lineage in zip(
        csv.DictReader(StringIO(published.decode())), rows, strict=True
    ):
        for field, value in record.items():
            sources_for_value = []
            for ref in lineage["evidence"]:
                if ref["field_id"] != field:
                    continue
                location = SourceLocation.model_validate(ref["source_location"])
                if (ref["document_id"], field, location) in known_sources:
                    original = evidence.read(UUID(ref["document_id"]), location).text
                    normalized = Decimal(original) if field == "amount" else original
                    if normalized == (Decimal(value) if field == "amount" else value):
                        sources_for_value.append(ref)
            measure(
                samples,
                "normal",
                "published_source_coverage",
                True,
                bool(sources_for_value),
                field=field,
                value=value,
                source_locations=[ref["source_location"] for ref in sources_for_value],
            )
            measure(
                samples,
                "normal",
                "unsupported_published_values",
                False,
                not sources_for_value,
                exceptions=True,
                field=field,
                value=value,
            )
    replayed = mark_conflicts([*records, *records])
    measure(
        samples,
        "fault",
        "duplicate_document_record_ids",
        0,
        len(replayed) - len({record.id for record in replayed}),
        exceptions=True,
        delivered=len(records) * 2,
        persisted=len(replayed),
    )
    return {
        "fixture_sha256": digest(sources),
        "published_sha256": sha256(published).hexdigest(),
    }


def context_metrics(samples):
    from app.services.context_compactor import compact_workflow_context
    from app.services.workflow_context import advance_revision, read_revision
    from sqlmodel import Session, select

    from tests_redis.test_p2_context import (
        OTHER_OWNER,
        OWNER,
        context_engine,
        seed_workflow,
    )

    original = {
        "evidence_refs": [
            {"id": "fixture-source", "location": {"kind": "csv", "row": 2}}
        ],
        "failed_checks": [{"code": "fixture_mismatch"}],
        "expired_transcript": ["First synthetic message."],
    }
    with contextmanager(context_engine.__wrapped__)() as storage:
        with Session(storage) as session:
            workflow = seed_workflow(session, original)
            workflow_id = workflow.id
            first = compact_workflow_context(session, workflow, expected_revision=1)
            advance_revision(
                session,
                workflow,
                "review",
                {"expired_tool_outputs": ["Second synthetic message."]},
                expected_revision=2,
            )
            second = compact_workflow_context(session, workflow, expected_revision=3)
            archived = (first.context_json, second.context_json)
            session.commit()

        with Session(storage) as session:
            for context, fields in zip(
                archived,
                (("expired_transcript",), ("expired_tool_outputs",)),
                strict=True,
            ):
                summary = context["context_compaction"]
                version = summary["archived_context_revision"]
                recovered = read_revision(session, OWNER, workflow_id, version)
                expected = (
                    original[fields[0]]
                    if version == 1
                    else ["Second synthetic message."]
                )
                measure(
                    samples,
                    "fault",
                    "context_recovery",
                    expected,
                    recovered.context_json.get(fields[0]) if recovered else None,
                    archived_revision=version,
                )
                for key in ("evidence_refs", "failed_checks"):
                    measure(
                        samples,
                        "fault",
                        "context_retained_reference",
                        original[key],
                        context.get(key),
                        key=key,
                        revision=version + 1,
                    )
                other_read = read_revision(session, OTHER_OWNER, workflow_id, version)
                measure(
                    samples,
                    "refusal",
                    "context_cross_user_rejected",
                    True,
                    other_read is None,
                    archived_revision=version,
                )

            from app.workflow_models import WorkflowContextRevision, WorkflowRun

            workflow = session.get(WorkflowRun, workflow_id)
            measure(
                samples,
                "fault",
                "context_stale_revision_rejected",
                "workflow_context_conflict",
                error_code(
                    lambda: compact_workflow_context(
                        session, workflow, expected_revision=3
                    ),
                    ValueError,
                ),
            )
            revisions = [
                row.revision for row in session.exec(select(WorkflowContextRevision))
            ]
            measure(
                samples,
                "fault",
                "duplicate_context_revisions",
                0,
                len(revisions) - len(set(revisions)),
                exceptions=True,
                revisions=sorted(revisions),
            )
    return {"fixture_sha256": digest(original)}


def cleaning_metrics(samples):
    from cleaning.cleaning import execute
    from cleaning.verification import verify

    fields = [
        {"field_id": "store", "data_type": "text"},
        {"field_id": "amount", "data_type": "decimal", "unit": "CNY"},
    ]
    source = {
        "rows": [
            {"id": "r1", "values": {"store": " A ", "amount": "10.50"}},
            {"id": "r2", "values": {"store": "A", "amount": "10.50"}},
            {"id": "r3", "values": {"store": "B", "amount": None}},
            {"id": "r4", "values": {"store": "C", "amount": "4"}},
        ],
        "schema": {"fields": fields},
        "operations": [
            {"op": "normalize", "field": "store", "mode": "strip"},
            {"op": "deduplicate", "keys": ["store", "amount"], "keep": "first"},
            {
                "op": "handle_missing",
                "field": "amount",
                "strategy": "fill",
                "value": "0",
            },
        ],
        "rules": {
            "strict": True,
            "primary_key": ["store"],
            "fields": {
                "store": {"type": "text", "nullable": False},
                "amount": {"type": "decimal", "nullable": False, "min": "0"},
            },
        },
    }
    gold = {
        "r1": {"store": "A", "amount": "10.50"},
        "r3": {"store": "B", "amount": "0"},
        "r4": {"store": "C", "amount": "4"},
    }
    fixture_hash = digest(source)
    candidate = execute(source)
    verified = verify(source | {"candidate": candidate})
    actual = {row["id"]: row["values"] for row in candidate["rows"]}
    for row_id, cells in gold.items():
        for field, value in cells.items():
            measure(
                samples,
                "normal",
                "cleaning_expected_cells",
                value,
                actual.get(row_id, {}).get(field),
                row_id=row_id,
                field=field,
            )
        measure(
            samples,
            "normal",
            "cleaning_expected_lineage",
            [row_id],
            candidate["lineage"].get(row_id),
            row_id=row_id,
        )
    result_ids = [row["id"] for row in candidate["rows"]]
    measure(samples, "normal", "cleaning_expected_row_order", list(gold), result_ids)
    measure(
        samples,
        "normal",
        "cleaning_independent_verification",
        True,
        verified["passed"],
        comparison=verified["comparison"],
    )
    measure(
        samples,
        "normal",
        "cleaning_approved_deletions",
        {"r2": "deduplicate"},
        candidate["deleted"],
    )
    for row in source["rows"]:
        row_id = row["id"]
        if row_id in gold:
            measure(
                samples,
                "normal",
                "cleaning_wrong_deletions",
                False,
                row_id not in actual,
                exceptions=True,
                row_id=row_id,
            )
    measure(
        samples, "normal", "cleaning_source_unchanged", fixture_hash, digest(source)
    )
    tampered = deepcopy(candidate)
    tampered["rows"][0]["values"]["amount"] = "10.51"
    tamper_check = verify(source | {"candidate": tampered})
    measure(
        samples,
        "refusal",
        "cleaning_tamper_detected",
        True,
        not tamper_check["passed"]
        and tamper_check["comparison"]["value_mismatches"] == 1,
        comparison=tamper_check["comparison"],
    )
    return (
        {"fixture_sha256": fixture_hash, "output_sha256": digest(candidate["rows"])},
        fields,
        candidate["rows"],
    )


def analysis_metrics(samples, rows):
    gold = {"sum": "14.5", "min": "0"}
    result = {}
    numbers = [Decimal(row["values"]["amount"]) for row in rows]
    candidates = {"sum": sum(numbers), "min": min(numbers)}
    for method, proposed in gold.items():
        candidate = format(candidates[method].normalize(), "f")
        measure(
            samples,
            "normal",
            "analysis_execution_success",
            proposed,
            candidate,
            method=method,
        )
        result[method] = candidate
    return result


def report_metrics(samples, values):
    from docx import Document
    from openpyxl import load_workbook
    from reporting.office import render_report, verify_report

    rows = [
        {
            "claim_id": f"claim-{method}",
            "verification_id": f"verification-{method}",
            "metric": method,
            "value": value,
            "unit": "CNY",
            "period": "",
            "scope": "fixture",
        }
        for method, value in values.items()
    ]
    report = {
        "title": "Synthetic report",
        "sections": [
            {
                "id": "results",
                "title": "Results",
                "level": 1,
                "headers": [],
                "column_widths": [],
                "rows": rows,
                "notes": [],
                "chart_refs": [],
            }
        ],
    }
    hashes = {}
    for kind in ("docx", "xlsx"):
        raw = render_report(kind, report, {})
        hashes[kind] = sha256(raw).hexdigest()
        verified = verify_report(kind, raw, report, {})
        measure(
            samples,
            "normal",
            "report_verifier_accepts",
            True,
            verified["passed"],
            format=kind,
            verification=verified,
        )
        buffer = BytesIO()
        if kind == "docx":
            office_file = Document(BytesIO(raw))
            values = [
                [cell.text for cell in row.cells]
                for row in office_file.tables[0].rows[1:]
            ]
            office_file.tables[0].cell(1, 3).text = "99"
        else:
            office_file = load_workbook(BytesIO(raw))
            sheet = office_file.worksheets[0]
            values = list(
                sheet.iter_rows(min_row=4, max_row=5, max_col=7, values_only=True)
            )
            sheet["D4"] = "99"
        office_file.save(buffer)
        for index, (expected, refs) in enumerate(
            (
                ("14.5", ["claim-sum", "verification-sum"]),
                ("0", ["claim-min", "verification-min"]),
            )
        ):
            row = values[index] if index < len(values) else (None, None, None, None)
            measure(
                samples,
                "normal",
                "report_numeric_consistency",
                expected,
                row[3],
                format=kind,
                row=index + 1,
            )
            measure(
                samples,
                "normal",
                "report_evidence_coverage",
                refs,
                list(row[:2]),
                format=kind,
                row=index + 1,
            )
        declined = verify_report(kind, buffer.getvalue(), report, {})
        measure(
            samples,
            "refusal",
            "report_tamper_detected",
            True,
            not declined["passed"]
            and any(
                error["code"] == "claim_field_mismatch" for error in declined["errors"]
            ),
            format=kind,
            verification=declined,
        )
    return hashes


def score(samples):
    counts = {}
    for sample in samples:
        metric = counts.setdefault(
            sample["name"],
            {
                "category": sample["category"],
                "numerator": 0,
                "denominator": 0,
                "mode": "exceptions" if sample["count_mismatches"] else "matches",
            },
        )
        metric["denominator"] += 1
        metric["numerator"] += sample["matches"] != sample["count_mismatches"]
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("fastapi", "aio"))
    args = parser.parse_args()
    samples = []
    fixtures = {}
    if args.suite == "fastapi":
        fixtures["document"] = document_metrics(samples)
        fixtures["context"] = context_metrics(samples)
    else:
        fixtures["cleaning"], fields, rows = cleaning_metrics(samples)
        values = analysis_metrics(samples, rows)
        fixtures["report_sha256"] = report_metrics(samples, values)

    failed = Counter(sample["category"] for sample in samples if not sample["matches"])
    print(
        json.dumps(
            {
                "evidence_scope": "P5 fixed offline components",
                "suite": args.suite,
                "fixtures": fixtures,
                "metrics": score(samples),
                "failed_samples": dict(failed),
                "samples": samples,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
