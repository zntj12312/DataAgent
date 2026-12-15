"""Retrieve original facts through the published lineage and P1 evidence index."""

import json
from typing import Any
from uuid import UUID

from app.schemas.workflow_documents import ExtractionSchema, SourceLocation
from app.services.cleaning_storage import WIRE_LIMIT, original_version
from app.services.dataset_storage import owned_file
from app.services.document_evidence import (
    EvidenceError,
    EvidenceIndex,
    _contains_literal,
    _normalized,
)
from app.services.workflow_storage import (
    DOCUMENT_LIMIT,
    checked_bytes,
    document_file,
    storage_root,
)
from app.workflow_models import (
    DataVersion,
    ExtractionRecord,
    ExtractionSource,
    SourceDocument,
    WorkflowContextRevision,
    WorkflowJob,
)
from sqlalchemy import and_
from sqlmodel import Session, col, select


def verified_facts(
    session: Session, source: DataVersion, refs: list[str]
) -> dict[str, dict[str, Any]]:
    from app.services.workflow_runner import saved_parse

    if not refs:
        return {}
    original = original_version(session, source)
    version = original.extraction_version_id
    standard = {
        field.field_id: field
        for field in ExtractionSchema.model_validate(original.schema_definition).fields
    }
    target = owned_file(storage_root("lineage"), source.user_id, original.id, ".json")
    if target.key != original.lineage_key:
        return {}
    try:
        lineage = json.loads(checked_bytes(target, original.lineage_sha256, WIRE_LIMIT))
        selected = {
            entry["value_id"] for row in lineage for entry in row.get("evidence", [])
        }
    except ValueError, KeyError, OSError, TypeError:
        return {}
    job = session.exec(
        select(WorkflowJob)
        .join(
            WorkflowContextRevision,
            and_(
                col(WorkflowContextRevision.workflow_id)
                == col(WorkflowJob.workflow_id),
                col(WorkflowContextRevision.user_id) == col(WorkflowJob.user_id),
                col(WorkflowContextRevision.revision)
                == col(WorkflowJob.context_revision),
            ),
        )
        .where(
            col(WorkflowJob.user_id) == source.user_id,
            col(WorkflowJob.phase) == "extract",
            col(WorkflowJob.status) == "succeeded",
            col(WorkflowContextRevision.context_json)[
                "extraction_version_id"
            ].as_string()
            == str(version),
        )
        .limit(1)
    ).first()
    if not job:
        return {}
    result = {}
    for ref in refs:
        record = session.get(ExtractionRecord, UUID(ref))
        if (
            record is None
            or record.user_id != source.user_id
            or record.extraction_version_id != version
        ):
            continue
        if ref not in selected:
            if record.conflict_group_id:
                result[ref] = {"ref": ref, "status": "needs_review"}
            continue
        link = session.get(ExtractionSource, record.extraction_source_id)
        document = (
            session.get(SourceDocument, link.document_id)
            if link and link.user_id == source.user_id
            else None
        )
        if (
            document is None
            or document.user_id != source.user_id
            or not link
            or link.input_sha256 != document.sha256
        ):
            continue
        try:
            original_file = document_file(
                source.user_id, document.id, document.document_type
            )
            if document.storage_key != original_file.key:
                continue
            checked_bytes(original_file, document.sha256, DOCUMENT_LIMIT)
            parsed = saved_parse(job, document.id)
            if parsed is None:
                continue
            location = SourceLocation.model_validate(record.source_location)
            evidence = EvidenceIndex([parsed], allowed_document_ids=[document.id]).read(
                document.id, location, max_bytes=2048, max_tokens=2048
            )
        except ValueError, OSError, EvidenceError:
            continue
        if record.extracted_value is None or record.normalized_value is None:
            continue
        field = standard.get(record.field_id or "")
        try:
            if (
                field is None
                or (
                    field.unit != record.unit
                    and not (
                        original.quality_json.get("profile") == "report-v1"
                        and record.unit is None
                        and field.unit
                        == original.quality_json["units"][field.field_id]["unit"]
                    )
                )
                or field.data_type != record.data_type
                or _normalized(record.extracted_value, field) != record.normalized_value
            ):
                continue
        except EvidenceError:
            continue
        exact = evidence.text == record.extracted_value
        quoted = bool(
            record.evidence_text
            and _contains_literal(record.evidence_text, record.extracted_value)
            and record.evidence_text in evidence.text
        )
        if not (exact or quoted):
            continue
        result[ref] = {
            "ref": ref,
            "document_id": str(document.id),
            "value": record.normalized_value,
            "unit": field.unit,
            "source_sha256": document.sha256,
            "location": location.model_dump(mode="json", exclude_none=True),
            "raw_value": record.extracted_value,
            "field_id": record.field_id,
        }
    return result
