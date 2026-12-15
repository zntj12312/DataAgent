"""Freeze approved values and manage paths for P4 artifacts."""

import re
from typing import Any
from uuid import UUID

from sqlmodel import Session

from app.analysis_models import (
    AnalysisClaim,
    AnalysisPlan,
    AnalysisPlanVersion,
    ClaimVerification,
)
from app.report_models import ReportTemplate, ReportTemplateVersion
from app.analysis_models import submitted
from app.services.cleaning_storage import digest
from app.services.dataset_storage import DatasetFile, owned_file
from app.services.report_content import ReportFailure, as_uuid, text_value
from app.services.workflow_storage import checked_bytes, storage_root
from app.workflow_models import (
    DataVersion,
    SourceDocument,
    WorkflowArtifact,
    WorkflowJob,
)

OFFICE_LIMIT = 4 * 1024 * 1024  # Match the isolated CLI file ceiling.
MEDIA = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
SHA = re.compile(r"^[a-f0-9]{64}$")


def report_file(owner: UUID, artifact_id: UUID, fmt: str) -> DatasetFile:
    if fmt not in MEDIA:
        raise ReportFailure("report_format_invalid")
    return owned_file(storage_root("artifacts"), owner, artifact_id, "." + fmt)


def template_spec(
    session: Session, owner: UUID, version_id: UUID
) -> tuple[ReportTemplate, ReportTemplateVersion]:
    version = session.get(ReportTemplateVersion, version_id)
    template = (
        session.get(ReportTemplate, version.template_id)
        if version and version.user_id == owner
        else None
    )
    original = (
        session.get(SourceDocument, template.source_document_id)
        if template and template.user_id == owner
        else None
    )
    if not version or not template or not original or original.user_id != owner:
        raise ReportFailure("report_scope_invalid")
    if (
        original.sha256 != template.source_sha256
        or original.document_type != template.output_format
    ):
        raise ReportFailure("report_scope_invalid")
    if (
        version.status != "confirmed"
        or version.spec.get("confirmation_status") != "confirmed"
        or version.spec.get("unresolved_rules")
        or version.spec_sha256 != digest(version.spec)
    ):
        raise ReportFailure("report_template_unconfirmed")
    return template, version


def approved_analysis(
    session: Session, owner: UUID, workflow: UUID, data_id: UUID, version_id: UUID
) -> AnalysisPlan:
    data = session.get(DataVersion, data_id)
    version = session.get(AnalysisPlanVersion, version_id)
    if (
        data is None
        or data.user_id != owner
        or version is None
        or version.user_id != owner
        or version.workflow_id != workflow
        or version.source_data_version_id != data_id
    ):
        raise ReportFailure("report_scope_invalid")
    plan = session.get(AnalysisPlan, version.plan_id)
    job = session.get(WorkflowJob, plan.workflow_job_id) if plan else None
    if (
        plan is None
        or job is None
        or plan.user_id != owner
        or plan.workflow_id != workflow
    ):
        raise ReportFailure("report_scope_invalid")
    if plan.active_number != version.number or job.status != "succeeded":
        raise ReportFailure("report_analysis_unverified")
    return plan


def freeze_claims(
    session: Session,
    plan: AnalysisPlan,
    version: UUID,
    ids: list[UUID],
    *,
    lock: bool = False,
) -> list[dict[str, Any]]:
    if len(ids) != len(set(ids)):
        raise ReportFailure("report_scope_invalid")
    revision = session.get(AnalysisPlanVersion, version)
    batches = revision.definition.get("metric_batches", []) if revision else []
    required = {key: i for i, keys in enumerate(batches) for key in keys}
    cli = bool(revision and revision.definition.get("verification_mode") in ("model-cli.v1", "model-cli.v2"))
    compound = cli or bool(revision and revision.definition.get("result_tables"))
    per_batch: dict[int, UUID] = {}
    seen: set[str] = set()
    attempts: dict[UUID, int] = {}
    evidence = []
    # Acquire in a stable order, but preserve the writer's point order in the snapshot.
    current = {
        identifier: session.get(
            AnalysisClaim, identifier, populate_existing=True, with_for_update=lock
        )
        for identifier in sorted(ids)
    }
    for identifier in ids:
        claim = current[identifier]
        if (
            claim is None
            or claim.user_id != plan.user_id
            or claim.workflow_id != plan.workflow_id
            or claim.plan_version_id != version
            or claim.source_data_version_id != plan.source_data_version_id
        ):
            raise ReportFailure("report_scope_invalid")
        record = (
            session.get(
                ClaimVerification,
                claim.latest_verification_id,
                populate_existing=True,
                with_for_update=lock,
            )
            if claim.latest_verification_id
            else None
        )
        if (
            record is None
            or claim.verification_status != record.status
            or record.id != claim.latest_verification_id
            or (record.status != "passed" and not submitted(record))
            or record.user_id != claim.user_id
            or record.claim_id != claim.id
            or record.evidence_sha256 is None
            or not SHA.fullmatch(record.evidence_sha256)
            or claim.claim.get("value") is None
        ):
            raise ReportFailure("report_claim_unverified")
        fields = claim.claim
        if record.result.get("superseded"):
            raise ReportFailure("report_claim_unverified")
        if batches and claim.claim_type != "fact":
            key = fields.get("metric_id")
            attempt = claim.execution_attempt_id
            if (
                not attempt
                or not isinstance(key, str)
                or key not in required
                or key in seen
                or (compound and per_batch.setdefault(required[key], attempt) != attempt)
                or attempts.setdefault(attempt, required[key]) != required[key]
            ):
                raise ReportFailure("report_claim_unverified")
            seen.add(key)
        if claim.execution_attempt_id is not None and fields.get("evidence_refs") != [
            str(claim.execution_attempt_id)
        ]:
            raise ReportFailure("report_claim_unverified")
        formula = fields.get("formula") or {}
        if submitted(record):
            original = {k: v for k, v in fields.items() if k != "candidate_text"}
            original["claim_text"] = fields.get("candidate_text")
            if (
                not revision
                or record.evidence_sha256 != record.result.get("evidence_sha256")
                or record.evidence_sha256 != digest([
                    str(record.id), str(version), str(claim.execution_attempt_id), original
                ])
                or (claim.claim_type != "fact" and (
                    not claim.execution_attempt_id or record.method != "execution"
                    or formula not in revision.definition.get("metric_definitions", [])
                ))
            ):
                raise ReportFailure("report_claim_unverified")
        window = fields.get("time_period") or {}
        chart = record.result.get("chart_artifact_id")
        chart_sha = None
        if chart:
            image = session.get(WorkflowArtifact, as_uuid(chart))
            if (
                image is None
                or image.user_id != plan.user_id
                or image.job_id != plan.workflow_job_id
                or image.media_type != "image/png"
                or image.kind != "analysis_chart"
                or not SHA.fullmatch(image.sha256)
            ):
                raise ReportFailure("report_chart_invalid")
            chart_sha = image.sha256
        evidence.append(
            {
                "claim_id": str(claim.id),
                "verification_id": str(record.id),
                "evidence_sha256": record.evidence_sha256,
                "verification_sha256": digest(record.result),
                "metric": fields.get("metric_id") or "source_fact",
                "method": formula.get("method") or record.method,
                "field": formula.get("field"),
                "other_field": formula.get("other_field"),
                "parameters": formula.get("parameters") or {},
                "unit": fields.get("unit"),
                "time_grain": window.get("grain"),
                "period": f"{window['start']} ≤ time < {window['end']}"
                if window
                else "",
                "filters": fields.get("filters") or [],
                "dimensions": fields.get("group_by") or [],
                "sources": record.result.get("evidence_locations", []),
                "value": fields["value"],
                **({"protocol": "model-cli.v2"} if claim.claim_type == "analysis" else {}),
                "chart_ref": chart,
                "chart_sha256": chart_sha,
            }
        )
    if (compound or len(batches) > 1) and seen != set(required):
        raise ReportFailure("report_claim_unverified")
    return evidence


def verified_charts(
    owner: UUID, facts: list[dict], required: set[str]
) -> dict[str, bytes]:
    result = {}
    for row in facts:
        chart = row["chart_ref"]
        if chart and chart in required:
            try:
                identifier = as_uuid(chart)
                raw = checked_bytes(
                    owned_file(storage_root("artifacts"), owner, identifier, ".png"),
                    row["chart_sha256"],
                    640_000,
                )
            except OSError, ValueError:
                raise ReportFailure("report_chart_invalid") from None
            if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ReportFailure("report_chart_invalid")
            result[chart] = raw
    if set(result) != required or sum(map(len, result.values())) > 1_000_000:
        raise ReportFailure("report_chart_invalid")
    return result


def manifest_evidence(snapshot: list[dict]) -> list[dict]:
    return [
        {
            key: item[key]
            for key in (
                "claim_id",
                "verification_id",
                "evidence_sha256",
                "verification_sha256",
                "chart_ref",
                "chart_sha256",
                "sources",
            )
        }
        | {"method": text_value(item["method"])}
        for item in snapshot
    ]
