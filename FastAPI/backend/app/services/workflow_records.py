"""Owner-scoped extraction record selection shared by review and publication."""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from app.schemas.workflow_documents import ExtractionRecord as Claim
from app.schemas.workflow_documents import ExtractionSchema
from app.services.document_evidence import EvidenceError, render_standard_csv
from app.workflow_models import (
    ExtractionRecord,
    ExtractionSource,
    ExtractionVersion,
    SourceDocument,
)
from pydantic import JsonValue
from sqlmodel import Session, col, select


def version_sources(
    session: Session,
    version: ExtractionVersion,
    user_id: UUID,
) -> Sequence[tuple[ExtractionSource, SourceDocument]]:
    if version.user_id != user_id:
        raise EvidenceError("source_ownership")
    return [
        (source, document)
        for source, document in session.exec(
            select(ExtractionSource, SourceDocument)
            .join(
                SourceDocument,
                col(SourceDocument.id) == col(ExtractionSource.document_id),
            )
            .where(
                col(ExtractionSource.extraction_version_id) == version.id,
                col(ExtractionSource.user_id) == user_id,
                col(SourceDocument.user_id) == user_id,
            )
            .order_by(col(ExtractionSource.position))
        ).all()
    ]


def materialize_selection(
    session: Session,
    version: ExtractionVersion,
    confirmation: dict[str, Any],
) -> tuple[bytes, list[dict[str, JsonValue]]]:
    sources = version_sources(session, version, version.user_id)
    if "retail_snapshot" in version.schema_definition:
        raise EvidenceError("legacy_snapshot_read_only")
    if "source_snapshot" in version.schema_definition:
        from app.services.source_snapshot import selection

        return selection(session, version, sources, confirmation)
    binding = version.schema_definition.get("source_binding")
    if binding:
        from app.services.source_bindings import binding_preview, reviewed

        binding_preview(version, sources)
        reviewed(binding, confirmation)
    elif confirmation.get("review_sha256"):
        raise EvidenceError("unexpected_review")
    if not confirmation["accept_failed_sources"] and any(
        source.parse_status != "ok" for source, _ in sources
    ):
        raise EvidenceError("confirm_excluded_sources")
    ids = {source.id: document.id for source, document in sources}
    rows = session.exec(
        select(ExtractionRecord).where(
            col(ExtractionRecord.user_id) == version.user_id,
            col(ExtractionRecord.extraction_version_id) == version.id,
        )
    ).all()
    claims = [
        Claim.model_validate(
            row.model_dump(
                exclude={
                    "user_id",
                    "created_at",
                    "extraction_source_id",
                    "extraction_version_id",
                }
            )
            | {"document_id": ids[row.extraction_source_id]}
        )
        for row in rows
    ]
    if binding:
        from app.services.source_bindings import bound_schema

        schema = ExtractionSchema.model_validate(
            bound_schema(binding, reviewed(binding, confirmation))
        )
        original = ExtractionSchema(
            fields=[field.model_copy(update={"unit": None}) for field in schema.fields]
        )
        return render_standard_csv(
            original, claims, accepted_record_ids=None, resolutions={}
        )
    resolutions = confirmation["resolutions"]
    legal_resolutions = {
        (str(record.conflict_group_id), str(record.id))
        for record in claims
        if record.conflict_group_id
    }
    if set(resolutions.items()) - legal_resolutions:
        raise EvidenceError("unknown_resolution")
    return render_standard_csv(
        ExtractionSchema.model_validate(version.schema_definition),
        claims,
        accepted_record_ids=confirmation["accepted_record_ids"],
        resolutions=resolutions,
    )
