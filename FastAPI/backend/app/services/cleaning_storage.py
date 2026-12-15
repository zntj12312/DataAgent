"""Read the registered data snapshot and construct fenced publication bytes."""

import csv
import io
import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Any
from uuid import UUID

from sqlmodel import Session, col, select

from app.core.config import settings
from app.schemas.workflow_documents import ExtractionSchema
from app.services.dataset_storage import LocalDatasetStorage, owned_file
from app.services.workflow_storage import checked_bytes, storage_root
from app.workflow_models import (
    DataVersion,
    Extraction,
    ExtractionVersion,
    WorkflowContextRevision,
    WorkflowRun,
)

DATA_LIMIT = 2 * 1024 * 1024
WIRE_LIMIT = 8 * 1024 * 1024
MAX_ROWS = 10000


class CleaningFailure(ValueError):
    """An explicit, safe failure for a bad snapshot or candidate."""


def wire(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def digest(value: Any) -> str:
    return sha256(wire(value)).hexdigest()


def original_version(session: Session, child: DataVersion) -> DataVersion:
    visited = {child.id}
    current = child
    while current.parent_version_id is not None:
        parent: DataVersion | None = session.get(DataVersion, current.parent_version_id)
        if (
            parent is None
            or parent.user_id != child.user_id
            or parent.id in visited
            or len(visited) >= 64
        ):
            raise CleaningFailure("cleaning_source_missing")
        visited.add(parent.id)
        current = parent
    if current.extraction_version_id is None:
        raise CleaningFailure("cleaning_source_missing")
    return current


def workflow_identity(session: Session, version: DataVersion) -> tuple[UUID, list[str]]:
    initial = original_version(session, version)
    extraction_version = session.get(ExtractionVersion, initial.extraction_version_id)
    extraction = (
        session.get(Extraction, extraction_version.extraction_id)
        if extraction_version
        else None
    )
    if extraction is None or extraction.user_id != version.user_id:
        raise CleaningFailure("cleaning_source_missing")
    workflow = session.get(WorkflowRun, extraction.workflow_id)
    if workflow is None or workflow.user_id != version.user_id:
        raise CleaningFailure("cleaning_source_missing")
    origin = session.exec(
        select(WorkflowContextRevision)
        .where(
            col(WorkflowContextRevision.workflow_id) == workflow.id,
            col(WorkflowContextRevision.user_id) == version.user_id,
            col(WorkflowContextRevision.phase) == "extract",
            col(WorkflowContextRevision.context_json)[
                "extraction_version_id"
            ].as_string()
            == str(initial.extraction_version_id),
        )
        .order_by(col(WorkflowContextRevision.revision).asc())
        .limit(1)
    ).first()
    return workflow.id, list(
        origin.context_json.get("identity_fields", [])
    ) if origin else []


@dataclass(frozen=True)
class Snapshot:
    rows: list[dict[str, Any]]
    schema: ExtractionSchema


def source_snapshot(version: DataVersion) -> Snapshot:
    if version.dataset_id is None or version.row_count > MAX_ROWS:
        raise CleaningFailure("cleaning_input_limit")
    dataset = LocalDatasetStorage(settings.DATASET_STORAGE_ROOT).dataset(
        version.user_id, version.dataset_id
    )
    lineage = owned_file(storage_root("lineage"), version.user_id, version.id, ".json")
    try:
        if dataset.key != version.storage_key or lineage.key != version.lineage_key:
            raise CleaningFailure("cleaning_source_missing")
        raw = checked_bytes(dataset, version.content_sha256, DATA_LIMIT)
        report = json.loads(checked_bytes(lineage, version.lineage_sha256, WIRE_LIMIT))
        references = report if isinstance(report, list) else report["rows"]
        schema = ExtractionSchema.model_validate(version.schema_definition)
        labels = [field.display_name for field in schema.fields]
        identifiers = [field.field_id for field in schema.fields]
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
        if next(reader) != labels or len(references) != version.row_count:
            raise CleaningFailure("cleaning_source_mismatch")
        rows = []
        known: set[str] = set()
        for number, (columns, reference) in enumerate(
            zip(reader, references, strict=True), 1
        ):
            if len(columns) != len(labels) or reference["row"] != number:
                raise CleaningFailure("cleaning_source_mismatch")
            row_id = str(
                UUID(reference.get("row_id") or reference["logical_record_id"])
            )
            if row_id in known:
                raise CleaningFailure("cleaning_source_mismatch")
            known.add(row_id)
            rows.append(
                {
                    "id": row_id,
                    "values": {
                        key: value or None
                        for key, value in zip(identifiers, columns, strict=True)
                    },
                }
            )
        return Snapshot(rows, schema)
    except CleaningFailure:
        raise
    except OSError, ValueError, KeyError, TypeError, csv.Error, StopIteration:
        raise CleaningFailure("cleaning_source_mismatch") from None


def clean_artifacts(
    candidate: dict[str, Any],
    published_schema: ExtractionSchema,
    snapshot: Snapshot,
    input_version: DataVersion,
) -> tuple[bytes, bytes]:
    """Serialize verified values and preserve source references by immutable ID."""
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    fields = [field.field_id for field in published_schema.fields]
    writer.writerow([field.display_name for field in published_schema.fields])
    source_ids = {row["id"] for row in snapshot.rows}
    lineage, covered, output_ids = [], set(), set()
    removed = candidate.get("deleted")
    references = candidate.get("lineage")
    rows = candidate.get("rows")
    if (
        not isinstance(removed, dict)
        or not isinstance(references, dict)
        or not isinstance(rows, list)
        or not rows
    ):
        raise CleaningFailure("cleaning_candidate_invalid")
    if len(rows) > MAX_ROWS:
        raise CleaningFailure("cleaning_output_limit")
    for number, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise CleaningFailure("cleaning_candidate_invalid")
        row_id, values = row.get("id"), row.get("values")
        if (
            not isinstance(row_id, str)
            or row_id not in source_ids
            or row_id in output_ids
            or not isinstance(values, dict)
            or set(values) != set(fields)
            or any(
                value is not None
                and (not isinstance(value, str) or len(value) > 4096 or "\0" in value)
                for value in values.values()
            )
        ):
            raise CleaningFailure("cleaning_candidate_invalid")
        origins = references.get(row_id)
        if (
            not isinstance(origins, list)
            or not origins
            or any(
                not isinstance(origin, str) or origin not in source_ids
                for origin in origins
            )
            or row_id not in origins
        ):
            raise CleaningFailure("cleaning_candidate_invalid")
        output_ids.add(row_id)
        covered.update(origins)
        writer.writerow([values[key] for key in fields])
        if out.tell() > DATA_LIMIT:
            raise CleaningFailure("cleaning_output_limit")
        lineage.append({"row": number, "row_id": row_id, "source_rows": origins})
    if set(removed) != source_ids - output_ids or set(references) != output_ids:
        raise CleaningFailure("cleaning_candidate_invalid")
    if any(
        not isinstance(reason, str) or not reason or len(reason) > 64
        for reason in removed.values()
    ):
        raise CleaningFailure("cleaning_candidate_invalid")
    if source_ids - (covered | set(removed)):
        raise CleaningFailure("cleaning_candidate_invalid")
    csv_bytes = out.getvalue().encode("utf-8")
    lineage_bytes = wire(
        {
            "version": 1,
            "parent_data_version_id": str(input_version.id),
            "rows": lineage,
            "deleted": removed,
        }
    )
    if len(csv_bytes) > DATA_LIMIT or len(lineage_bytes) > WIRE_LIMIT:
        raise CleaningFailure("cleaning_output_limit")
    return csv_bytes, lineage_bytes
