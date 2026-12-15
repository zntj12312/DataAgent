"""Owner-scoped P4 routes backed by the existing Workflow and Outbox."""

from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Query, Response
from sqlmodel import Session, col, select

from app.api.deps import CurrentUser, SessionDep
from app.api.routes.workflows import (
    IdempotencyKey,
    enqueue,
    job_receipt,
    latest_job,
    missing,
    revision_job,
)
from app.core.config import settings
from app.core.db import database_now
from app.models import AnalysisQueueGate
from app.report_models import GeneratedReport, ReportTemplate, ReportTemplateVersion
from app.schemas.report_workflow import (
    AdoptReport,
    ReportCreate,
    TemplateCreate,
    TemplateEdit,
)
from app.services.cleaning_storage import digest
from app.services.context_compactor import compact_workflow_context
from app.services.report_content import (
    REPORT_MODEL_WINDOW,
    ReportFailure,
    sections_for_model,
    spec_checks,
)
from app.services.report_evidence import (
    MEDIA,
    OFFICE_LIMIT,
    approved_analysis,
    freeze_claims,
    report_file,
    template_spec,
)
from app.services.report_requirements import (
    check_sources,
    retain_reviewed_interpretation,
    scope_report,
    source_review,
)
from app.services.workflow_context import advance_revision, read_revision
from app.services.workflow_queue import check_workflow_admission
from app.services.workflow_storage import checked_bytes
from app.workflow_models import SourceDocument, WorkflowJob, WorkflowRun

router = APIRouter(tags=["reports"])
IfMatch = Annotated[str | None, Header(alias="If-Match", max_length=100)]


def admission_gate(session: Session) -> None:
    if (
        settings.ANALYSIS_EXECUTION != "celery"
        or session.get(AnalysisQueueGate, 1, with_for_update=True) is None
    ):
        raise HTTPException(503, "Reports require the shared task queue")


def owned(
    session: Session, model, identifier: UUID, owner: UUID, *, lock: bool = False
):
    row = session.get(model, identifier, with_for_update=lock, populate_existing=lock)
    if row is None or row.user_id != owner:
        raise missing()
    return row


def version_by_number(
    session: Session, template: ReportTemplate, version: int
) -> ReportTemplateVersion:
    row = session.exec(
        select(ReportTemplateVersion).where(
            col(ReportTemplateVersion.template_id) == template.id,
            col(ReportTemplateVersion.user_id) == template.user_id,
            col(ReportTemplateVersion.version) == version,
        )
    ).one_or_none()
    if row is None:
        raise missing()
    return row


def version_etag(row: ReportTemplateVersion) -> str:
    return (
        '"'
        + digest({"id": str(row.id), "status": row.status, "sha256": row.spec_sha256})
        + '"'
    )


def check_etag(current: ReportTemplateVersion, supplied: str | None) -> None:
    if supplied is None:
        raise HTTPException(428, "If-Match is required")
    if supplied != version_etag(current):
        raise HTTPException(412, "Template version changed")


def view_template(template: ReportTemplate, row: ReportTemplateVersion) -> dict:
    return {
        "template_id": template.id,
        "template_version_id": row.id,
        "template_version": row.version,
        "active_template_version": template.active_version,
        "source_id": template.source_document_id,
        "source_digest": template.source_sha256,
        "template_type": template.template_type,
        "output_format": template.output_format,
        "display_name": template.display_name,
        "confirmation_status": row.status,
        "spec_sha256": row.spec_sha256,
        "spec": row.spec if row.spec else None,
        "historical_fact_count": len(row.historical_facts),
        "diagnostics": row.diagnostics,
        "confirmed_at": row.confirmed_at,
    }


def snapshot_spec(
    template: ReportTemplate, version: int, edit: TemplateEdit, status: str
) -> dict:
    return edit.model_dump(mode="json") | {
        "template_id": str(template.id),
        "template_version": version,
        "display_name": template.display_name,
        "source_id": str(template.source_document_id),
        "source_digest": template.source_sha256,
        "template_type": template.template_type,
        "output_format": template.output_format,
        "confirmation_status": status,
    }


def bad_scope(error: ReportFailure) -> HTTPException:
    code = str(error)
    if code == "report_scope_invalid":
        return missing()
    return HTTPException(422, code)


@router.post("/report-templates", status_code=202)
def create_template(
    request: TemplateCreate,
    session: SessionDep,
    user: CurrentUser,
    idempotency_key: IdempotencyKey,
) -> dict:
    original = owned(session, SourceDocument, request.source_id, user.id)
    if original.document_type not in MEDIA:
        raise HTTPException(
            415, "Only registered DOCX and XLSX templates are supported"
        )
    if original.size_bytes > OFFICE_LIMIT:
        raise HTTPException(413, "Template exceeds the P4 input limit")
    admission_gate(session)
    key = "report-template:" + digest(idempotency_key)
    fingerprint = digest(
        {
            "request": request.model_dump(mode="json", exclude_none=True),
            "source": original.sha256,
        }
    )
    workflow = session.exec(
        select(WorkflowRun).where(
            col(WorkflowRun.user_id) == user.id,
            col(WorkflowRun.request_key) == key,
        )
    ).one_or_none()
    if workflow:
        if workflow.request_hash != fingerprint:
            raise HTTPException(409, "Idempotency key was used for another request")
        template = session.exec(
            select(ReportTemplate).where(col(ReportTemplate.workflow_id) == workflow.id)
        ).one()
        job = latest_job(session, workflow.id, "report_template")
        if not job:
            raise missing()
        return job_receipt(job) | {"template_id": template.id}
    check_workflow_admission(session)
    workflow = WorkflowRun(
        user_id=user.id,
        request_key=key,
        request_hash=fingerprint,
        goal="Understand report template",
        phase="report_template",
    )
    session.add(workflow)
    session.flush()
    template = ReportTemplate(
        user_id=user.id,
        source_document_id=original.id,
        workflow_id=workflow.id,
        display_name=request.display_name,
        template_type=request.template_type,
        output_format=original.document_type,
        source_sha256=original.sha256,
    )
    session.add(template)
    session.flush()
    session.add(
        ReportTemplateVersion(user_id=user.id, template_id=template.id, version=1)
    )
    advance_revision(
        session,
        workflow,
        "report_template",
        {
            "report_template_id": str(template.id),
            **({"template_goal": request.goal} if request.goal else {}),
            "source_digest": original.sha256,
            "remaining_budget": {
                "model_calls": 5,
                "tokens": REPORT_MODEL_WINDOW,
                "seconds": 90,
                "render_attempts": 2,
            },
        },
        expected_revision=0,
    )
    receipt = job_receipt(enqueue(session, workflow, "report_template")) | {
        "template_id": template.id
    }
    session.commit()
    return receipt


@router.get("/report-templates")
def list_templates(
    session: SessionDep,
    user: CurrentUser,
    after: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> dict:
    query = select(ReportTemplate).where(col(ReportTemplate.user_id) == user.id)
    if after:
        query = query.where(col(ReportTemplate.id) > after)
    rows = session.exec(query.order_by(col(ReportTemplate.id)).limit(limit + 1)).all()
    return {
        "data": [
            {
                "template_id": row.id,
                "display_name": row.display_name,
                "template_type": row.template_type,
                "output_format": row.output_format,
                "active_template_version": row.active_version,
            }
            for row in rows[:limit]
        ],
        "next_after": str(rows[limit - 1].id) if len(rows) > limit else None,
    }


@router.get("/report-templates/{template_id}/versions/{version}")
def read_template(
    template_id: UUID,
    version: int,
    response: Response,
    session: SessionDep,
    user: CurrentUser,
) -> dict:
    template = owned(session, ReportTemplate, template_id, user.id)
    owned(session, SourceDocument, template.source_document_id, user.id)
    row = version_by_number(session, template, version)
    response.headers["ETag"] = version_etag(row)
    return view_template(template, row)


@router.post("/report-templates/{template_id}/versions", status_code=201)
def edit_template(
    template_id: UUID,
    request: TemplateEdit,
    response: Response,
    session: SessionDep,
    user: CurrentUser,
    if_match: IfMatch = None,
) -> dict:
    template = owned(session, ReportTemplate, template_id, user.id, lock=True)
    current = version_by_number(session, template, template.active_version)
    check_etag(current, if_match)
    if current.spec and current.spec.get("source_review"):
        raise HTTPException(
            409,
            "This source-bound layout is immutable. Review a fresh template instead.",
        )
    if current.status not in {"draft", "confirmed"}:
        raise HTTPException(409, "Template analysis has no editable result")
    spec = snapshot_spec(template, current.version + 1, request, "draft") | {
        key: current.spec[key]
        for key in (
            "source_layout",
            "source_sections",
            "interpretation",
            "forbidden_regions",
        )
        if key in current.spec
    }
    retain_reviewed_interpretation(current.spec, spec)
    row = ReportTemplateVersion(
        user_id=user.id,
        template_id=template.id,
        version=current.version + 1,
        status="draft",
        spec=spec,
        spec_sha256=digest(spec),
        historical_facts=current.historical_facts,
        diagnostics=current.diagnostics,
    )
    template.active_version = row.version
    session.add(row)
    result = view_template(template, row)
    response.headers["ETag"] = version_etag(row)
    session.commit()
    return result


@router.post("/report-templates/{template_id}/versions/{version}/confirm")
def confirm_template(
    template_id: UUID,
    version: int,
    response: Response,
    session: SessionDep,
    user: CurrentUser,
    if_match: IfMatch = None,
    verify_from_sources: bool = False,
) -> dict:
    template = owned(session, ReportTemplate, template_id, user.id, lock=True)
    row = version_by_number(session, template, version)
    check_etag(row, if_match)
    if row.status != "confirmed":
        if row.version != template.active_version or row.status != "draft":
            raise HTTPException(409, "Only the active draft can be confirmed")
        try:
            edit = TemplateEdit.model_validate(
                {field: row.spec[field] for field in TemplateEdit.model_fields}
            )
            if verify_from_sources:
                if row.version != 1 or row.spec_sha256 != digest(row.spec):
                    raise ReportFailure("report_rules_unresolved")
                # Keep v1, including every inferred label and open question. The new
                # version confirms layout only and makes those questions mandatory.
                agenda = source_review(row.spec)
                data = edit.model_dump(mode="json")
                for section in data["report_sections"]:
                    section["metric_ids"] = []
                edit = TemplateEdit.model_validate(
                    data
                    | {
                        "metrics": [],
                        "dimensions": [],
                        "comparison_methods": [],
                        "unresolved_rules": [],
                    }
                )
                row = ReportTemplateVersion(
                    user_id=user.id,
                    template_id=template.id,
                    version=2,
                    status="draft",
                    spec=row.spec | {"source_review": agenda},
                    historical_facts=row.historical_facts,
                    diagnostics=row.diagnostics,
                )
                template.active_version = row.version
            spec_checks(edit)
        except ReportFailure as error:
            raise bad_scope(error) from None
        row.status = "confirmed"
        row.confirmed_at = database_now(session)
        row.spec = snapshot_spec(template, row.version, edit, "confirmed") | {
            key: row.spec[key]
            for key in (
                "source_layout",
                "source_sections",
                "interpretation",
                "forbidden_regions",
                "source_review",
            )
            if key in row.spec
        }
        row.spec_sha256 = digest(row.spec)
        session.add(row)
    response.headers["ETag"] = version_etag(row)
    result = view_template(template, row)
    session.commit()
    return result


@router.post("/generated-reports", status_code=202)
def create_report(
    request: ReportCreate,
    session: SessionDep,
    user: CurrentUser,
    idempotency_key: IdempotencyKey,
) -> dict:
    admission_gate(session)
    receipt = queue_report(request, session, user, idempotency_key)
    session.commit()
    return receipt


def queue_report(
    request: ReportCreate,
    session: Session,
    user,
    idempotency_key: str,
    *,
    continuation: dict | None = None,
) -> dict:
    workflow = owned(session, WorkflowRun, request.workflow_id, user.id, lock=True)
    request_hash = digest(request.model_dump(mode="json"))
    existing = revision_job(
        session, workflow, "report", "report_request_key", idempotency_key
    )
    if existing:
        if existing[1].context_json.get("report_request_hash") != request_hash:
            raise HTTPException(409, "Idempotency key was used for another request")
        return job_receipt(existing[0]) | {
            "report_id": existing[1].context_json["report_id"]
        }
    previous_job = latest_job(session, workflow.id)
    if previous_job and previous_job.status in {
        "queued",
        "running",
        "cancel_requested",
    }:
        raise HTTPException(409, "Workflow already has an unfinished job")
    try:
        plan = approved_analysis(
            session,
            user.id,
            workflow.id,
            request.data_version_id,
            request.analysis_plan_version_id,
        )
        template, spec_row = template_spec(
            session, user.id, request.template_version_id
        )
        labels = check_sources(session, user.id, request.data_version_id, template)
        facts = freeze_claims(
            session, plan, request.analysis_plan_version_id, request.claim_ids
        )
        analysis_job = owned(session, WorkflowJob, plan.workflow_job_id, user.id)
        original = read_revision(
            session, user.id, workflow.id, analysis_job.context_revision
        )
        current = read_revision(
            session, user.id, workflow.id, workflow.context_revision
        )
        if original is None or current is None:
            raise ReportFailure("report_scope_invalid")
        binding = original.context_json.get("report_binding")
        if spec_row.spec.get("source_review") and (
            request.allow_partial
            or original.context_json.get("analysis_purpose") != "report"
        ):
            raise ReportFailure("report_rules_unresolved")
        if binding != current.context_json.get("report_binding"):
            raise ReportFailure("report_metric_scope_mismatch")
        scoped = scope_report(spec_row, binding, user.id, facts, labels)
        from app.services.report_author import autonomous
        if not autonomous(facts):
            sections_for_model(scoped, {item["claim_id"]: item for item in facts})
    except ReportFailure as error:
        raise bad_scope(error) from None
    parent = None
    if request.previous_report_id:
        parent = owned(session, GeneratedReport, request.previous_report_id, user.id)
        if parent.workflow_id != workflow.id:
            raise missing()
        latest = session.exec(
            select(GeneratedReport)
            .where(
                col(GeneratedReport.user_id) == user.id,
                col(GeneratedReport.series_id) == parent.series_id,
            )
            .order_by(col(GeneratedReport.version).desc())
            .limit(1)
        ).one()
        parent_job = owned(session, WorkflowJob, parent.job_id, user.id)
        if latest.id != parent.id or parent_job.status in {
            "queued",
            "running",
            "cancel_requested",
        }:
            raise HTTPException(409, "Report is not the latest completed version")
    if not continuation:
        check_workflow_admission(session)
    compact_workflow_context(
        session, workflow, expected_revision=workflow.context_revision
    )
    report_id = uuid4()
    evidence_hash = digest(facts)
    advance_revision(
        session,
        workflow,
        "report",
        {
            **(
                {"delivery": continuation | {"next": None, "auto_report_id": str(report_id)}}
                if continuation else {}
            ),
            "report_request_key": idempotency_key,
            "report_request_hash": request_hash,
            "report_id": str(report_id),
            "report_template_version": str(spec_row.id),
            "report_evidence_sha256": evidence_hash,
            "report_goal": request.report_goal,
            "report_revision_note": request.revision_note,
            "report_allow_partial": request.allow_partial,
            "report_review": None,
            "report_adoption": None,
            "report_claim_refs": [item["claim_id"] for item in facts],
            "report_verification_refs": [item["verification_id"] for item in facts],
            "report_unresolved_rules": spec_row.spec["unresolved_rules"],
            "remaining_budget": {
                "model_calls": 5,
                "tokens": REPORT_MODEL_WINDOW,
                "seconds": 90,
                "render_attempts": 2,
            },
        },
        expected_revision=workflow.context_revision,
    )
    workflow.status = "queued"
    job = enqueue(session, workflow, "report")
    session.add(
        GeneratedReport(
            id=report_id,
            user_id=user.id,
            workflow_id=workflow.id,
            job_id=job.id,
            data_version_id=request.data_version_id,
            analysis_plan_version_id=request.analysis_plan_version_id,
            template_version_id=spec_row.id,
            series_id=parent.series_id if parent else report_id,
            parent_id=parent.id if parent else None,
            version=parent.version + 1 if parent else 1,
            claim_snapshot=facts,
            evidence_sha256=evidence_hash,
            request_goal=request.report_goal,
        )
    )
    return job_receipt(job) | {"report_id": report_id}


@router.get("/generated-reports/{report_id}")
def read_report(report_id: UUID, session: SessionDep, user: CurrentUser) -> dict:
    row = owned(session, GeneratedReport, report_id, user.id)
    job = owned(session, WorkflowJob, row.job_id, user.id)
    review = row.manifest.get("review", {})
    return {
        "delivery_state": review.get("state")
        or (job.status if job.status in {"cancelled", "failed"} else None),
        "review": {
            k: review[k]
            for k in (
                "state",
                "reason",
                "issues",
                "coverage",
                "requirements",
                "revision_note",
                "adoption",
                "follow_up_job_id",
            )
            if k in review
        },
        "draft_available": review.get("state") == "partial",
        "report_id": row.id,
        "series_id": row.series_id,
        "version": row.version,
        "parent_id": row.parent_id,
        "workflow_id": row.workflow_id,
        "job_id": row.job_id,
        "data_version_id": row.data_version_id,
        "analysis_plan_version_id": row.analysis_plan_version_id,
        "template_version_id": row.template_version_id,
        "status": job.status if row.status == "pending" else row.status,
        "failure_code": row.failure_code or job.failure_code,
        **(
            {
                "recovery_hint": "原模板未通过安全或格式检查。请核对表头、单位和合计范围，或选择无外链、无宏、仅含基础表格的空白模板，重新确认后生成。"
            }
            if (row.failure_code or job.failure_code)
            == "report_template_render_rejected"
            else {}
        ),
        "published_at": row.published_at,
        "manifest": row.manifest if row.status == "published" else None,
    }


@router.get("/generated-reports/{report_id}/artifacts/{artifact_id}")
def download_report(
    report_id: UUID, artifact_id: UUID, session: SessionDep, user: CurrentUser
) -> Response:
    report = owned(session, GeneratedReport, report_id, user.id)
    if report.status != "published":
        raise missing()
    return _download(session, report, artifact_id, user.id, partial=False)


def _download(session, report, artifact_id, owner, *, partial):
    from app.workflow_models import WorkflowArtifact

    entry = next(
        (
            item
            for item in report.manifest.get(
                "private_candidates" if partial else "artifacts", []
            )
            if item["id"] == str(artifact_id)
        ),
        None,
    )
    if not entry:
        raise missing()
    record = owned(session, WorkflowArtifact, artifact_id, owner)
    fmt = entry["format"]
    if (
        fmt not in MEDIA
        or record.job_id != report.job_id
        or record.kind != ("report_candidate" if partial else "verified_report")
        or record.media_type != MEDIA[fmt]
        or record.sha256 != entry["sha256"]
        or record.size_bytes != entry["size_bytes"]
        or not 0 < record.size_bytes <= OFFICE_LIMIT
    ):
        raise missing()
    target = report_file(owner, record.id, fmt)
    if target.key != record.storage_key:
        raise missing()
    try:
        raw = checked_bytes(target, record.sha256, OFFICE_LIMIT)
    except OSError, ValueError:
        raise missing() from None
    if len(raw) != record.size_bytes or not raw.startswith(b"PK\x03\x04"):
        raise missing()
    label = "PARTIAL-DRAFT" if partial else "report"
    return Response(
        raw,
        media_type=record.media_type,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="{label}-v{report.version}.{fmt}"',
        },
    )


@router.get("/generated-reports/{report_id}/draft")
def download_partial(
    report_id: UUID, session: SessionDep, user: CurrentUser
) -> Response:
    report = owned(session, GeneratedReport, report_id, user.id)
    review = report.manifest.get("review", {})
    if (
        review.get("state") != "partial"
        or report.status != "failed"
        or not review.get("checks", {}).get("marked")
        or not review.get("checks", {}).get("allow_partial")
        or report.failure_code != "report_partial"
    ):
        raise missing()
    entries = report.manifest.get("private_candidates", [])
    if len(entries) != 1:
        raise missing()
    return _download(session, report, UUID(entries[0]["id"]), user.id, partial=True)


@router.post("/generated-reports/{report_id}/accept")
def accept_report(
    report_id: UUID, request: AdoptReport, session: SessionDep, user: CurrentUser
) -> dict:
    from app.services.report_runner import live_evidence

    existing = owned(session, GeneratedReport, report_id, user.id)
    workflow = owned(session, WorkflowRun, existing.workflow_id, user.id, lock=True)
    row = owned(session, GeneratedReport, report_id, user.id, lock=True)
    review = row.manifest.get("review", {})
    entries = row.manifest.get("artifacts", [])
    if (
        row.status != "published"
        or review.get("state") not in {"ready_for_review", "accepted"}
        or request.version != row.version
        or len(entries) != 1
        or entries[0]["sha256"] != request.sha256
    ):
        raise HTTPException(409, "Report version or receipt changed")
    if review["state"] == "accepted":
        return review["adoption"]
    newest = session.exec(
        select(GeneratedReport)
        .where(
            col(GeneratedReport.user_id) == user.id,
            col(GeneratedReport.series_id) == row.series_id,
        )
        .order_by(col(GeneratedReport.version).desc())
        .limit(1)
        .with_for_update()
    ).one()
    last = latest_job(session, workflow.id)
    if (
        newest.id != row.id
        or not last
        or last.id != row.job_id
        or last.status != "succeeded"
        or review["issues"]
        or not row.manifest["verification"]["passed"]
    ):
        raise HTTPException(409, "Only the current verified report can be adopted")
    try:
        live_evidence(session, row, review["spec_sha256"], review["sources_sha256"])
        _download(session, row, UUID(entries[0]["id"]), user.id, partial=False)
    except (ReportFailure, HTTPException):
        raise HTTPException(409, "Evidence or file no longer valid") from None
    adoption = {
        "report_id": str(row.id),
        "version": row.version,
        "sha256": request.sha256,
        "user_id": str(user.id),
        "accepted_at": database_now(session).isoformat(),
        "state": "accepted",
    }
    row.manifest = row.manifest | {
        "review": review | {"state": "accepted", "adoption": adoption}
    }
    advance_revision(
        session,
        workflow,
        "report",
        {
            "report_adoption": adoption,
            "report_review": {
                "report_id": str(row.id),
                "state": "accepted",
                "issues": [],
            },
        },
        expected_revision=workflow.context_revision,
    )
    session.add(row)
    session.commit()
    return adoption
