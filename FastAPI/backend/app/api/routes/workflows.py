"""Authenticated document intake, workflow submission and progress."""

import json
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, or_
from sqlmodel import Session, col, select

from app.api.dataset_upload import AuthorizedUpload
from app.api.deps import CurrentUser, SessionDep
from app.core.config import settings
from app.core.db import database_now
from app.models import AnalysisQueueGate
from app.schemas.analysis_workflow import AnalysisRequest
from app.schemas.workflow_requests import (
    Confirmation,
    NewWorkflow,
    cursor_for,
    cursor_position,
    entity_tag,
)
from app.services import progress_sse
from app.services.dataset_storage import UploadTooLarge
from app.services.document_evidence import EvidenceError
from app.services.report_requirements import make_binding, validate_binding
from app.services.workflow_context import advance_revision, read_revision
from app.services.workflow_progress import progress_job, snapshot_only, workflow_reader
from app.services.workflow_queue import check_workflow_admission
from app.services.workflow_records import materialize_selection, version_sources
from app.services.workflow_storage import (
    DOCUMENT_LIMIT,
    check_upload,
    document_file,
    staged_digest,
)
from app.workflow_models import (
    DataVersion,
    Extraction,
    ExtractionRecord,
    ExtractionSource,
    ExtractionVersion,
    SourceDocument,
    WorkflowContextRevision,
    WorkflowJob,
    WorkflowOutbox,
    WorkflowRun,
)

router = APIRouter(tags=["document-workflows"])
IdempotencyKey = Annotated[str, Header(min_length=1, max_length=128)]
PAGE_BYTES = 512 * 1024


class PublishedDocument(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    file_name: str
    document_type: str
    size_bytes: int
    sha256: str
    created_at: datetime


def missing() -> HTTPException:
    return HTTPException(404, "Resource not found")


@router.post("/source-documents", status_code=201, response_model=PublishedDocument)
def create_document(session: SessionDep, upload: AuthorizedUpload) -> PublishedDocument:
    user_id, source = upload
    try:
        name, kind = check_upload(source.filename, source.file)
    except ValueError:
        raise HTTPException(415, "Unsupported or invalid document type") from None
    document_id = uuid4()
    maximum = min(DOCUMENT_LIMIT, settings.DATASET_UPLOAD_MAX_BYTES)
    published = False
    target = document_file(user_id, document_id, kind)
    try:
        with target.stage_upload(source.file, maximum) as (temporary, size):
            document = SourceDocument(
                id=document_id,
                user_id=user_id,
                file_name=name,
                document_type=kind,
                size_bytes=size,
                sha256=staged_digest(temporary),
                storage_key=target.key,
            )
            session.add(document)
            session.flush()
            target.publish(temporary)
            published = True
            result = PublishedDocument.model_validate(document)
            session.commit()
        return result
    except UploadTooLarge:
        raise HTTPException(413, "Document exceeds the upload limit") from None
    except Exception:
        session.rollback()
        if published:
            target.discard_upload()
        raise


@router.get("/source-documents", response_model=list[PublishedDocument])
def list_documents(
    session: SessionDep,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
):
    return session.exec(
        select(SourceDocument)
        .where(col(SourceDocument.user_id) == user.id)
        .order_by(col(SourceDocument.created_at).desc(), col(SourceDocument.id).desc())
        .offset(offset)
        .limit(limit)
    ).all()


@router.get("/source-documents/{document_id}", response_model=PublishedDocument)
def get_document(document_id: UUID, session: SessionDep, user: CurrentUser):
    document = session.get(SourceDocument, document_id)
    if not document or document.user_id != user.id:
        raise missing()
    return document


def latest_job(
    session: Session, workflow_id: UUID, phase: str | None = None
) -> WorkflowJob | None:
    query = select(WorkflowJob).where(col(WorkflowJob.workflow_id) == workflow_id)
    if phase:
        query = query.where(col(WorkflowJob.phase) == phase)
    return session.exec(
        query.order_by(
            col(WorkflowJob.context_revision).desc(), col(WorkflowJob.id)
        ).limit(1)
    ).first()


def job_receipt(job: WorkflowJob) -> dict[str, Any]:
    base = f"{settings.API_V1_STR}/workflow-jobs/{job.id}"
    return {
        "workflow_id": job.workflow_id,
        "job_id": job.id,
        "status_url": base,
        "events_url": base + "/events",
    }


def enqueue(session: Session, workflow: WorkflowRun, phase: str) -> WorkflowJob:
    now = database_now(session)
    job = WorkflowJob(
        user_id=workflow.user_id,
        workflow_id=workflow.id,
        phase=phase,
        context_revision=workflow.context_revision,
        queued_at=now,
    )
    session.add(job)
    session.flush()
    session.add(
        WorkflowOutbox(
            job_id=job.id,
            user_id=job.user_id,
            generation=job.generation,
            next_attempt_at=now,
        )
    )
    return job


def revision_job(
    session: Session,
    workflow: WorkflowRun,
    phase: str,
    key: str,
    value: str,
) -> tuple[WorkflowJob, WorkflowContextRevision] | None:
    row = session.exec(
        select(WorkflowJob, WorkflowContextRevision)
        .join(
            WorkflowContextRevision,
            and_(
                col(WorkflowContextRevision.user_id) == col(WorkflowJob.user_id),
                col(WorkflowContextRevision.workflow_id)
                == col(WorkflowJob.workflow_id),
                col(WorkflowContextRevision.revision)
                == col(WorkflowJob.context_revision),
            ),
        )
        .where(
            col(WorkflowJob.user_id) == workflow.user_id,
            col(WorkflowJob.workflow_id) == workflow.id,
            col(WorkflowJob.phase) == phase,
            col(WorkflowContextRevision.context_json)[key].as_string() == value,
        )
        .limit(1)
    ).first()
    return (row[0], row[1]) if row else None


@router.post("/workflows", status_code=202)
def start_workflow(
    request: NewWorkflow | AnalysisRequest,
    session: SessionDep,
    user: CurrentUser,
    idempotency_key: IdempotencyKey,
) -> dict[str, Any]:
    if isinstance(request, AnalysisRequest):
        from app.services.analysis_admission import admit_analysis

        return admit_analysis(request, session, user, idempotency_key)
    if settings.ANALYSIS_EXECUTION != "celery":
        raise HTTPException(503, "Document workflows require the shared task queue")
    if request.delivery_mode and not (
        settings.ANALYSIS_WORKFLOWS_ENABLED and settings.REPORT_WORKFLOWS_ENABLED
    ):
        raise HTTPException(503, "Guided delivery is unavailable")
    fingerprint = sha256(
        request.model_dump_json(
            exclude=(set() if request.csv_fast_path else {"csv_fast_path"})
            | (set() if request.source_scope else {"source_scope"})
            | (set() if request.template_version_id else {"template_version_id"})
            | (set() if request.template_section_ids else {"template_section_ids"})
        ).encode()
    ).hexdigest()
    if session.get(AnalysisQueueGate, 1, with_for_update=True) is None:
        raise HTTPException(503, "Task queue is unavailable")
    if request.workflow_id is None:
        existing = session.exec(
            select(WorkflowRun).where(
                col(WorkflowRun.user_id) == user.id,
                col(WorkflowRun.request_key) == idempotency_key,
            )
        ).one_or_none()
        if existing:
            original = revision_job(
                session, existing, "extract", "request_key", idempotency_key
            )
            if existing.request_hash != fingerprint or not original:
                raise HTTPException(409, "Idempotency key was used for another request")
            return job_receipt(original[0])
        workflow = WorkflowRun(
            user_id=user.id,
            goal=request.goal,
            request_key=idempotency_key,
            request_hash=fingerprint,
        )
        session.add(workflow)
        session.flush()
        extraction = Extraction(user_id=user.id, workflow_id=workflow.id)
        session.add(extraction)
        session.flush()
        number = 1
    else:
        workflow = session.get(WorkflowRun, request.workflow_id, with_for_update=True)
        if workflow is None or workflow.user_id != user.id:
            raise missing()
        already = revision_job(
            session, workflow, "extract", "request_key", idempotency_key
        )
        if already:
            if already[1].context_json.get("request_hash") != fingerprint:
                raise HTTPException(409, "Idempotency key was used for another request")
            return job_receipt(already[0])
        latest = latest_job(session, workflow.id)
        if latest and latest.status in {"queued", "running", "cancel_requested"}:
            raise HTTPException(409, "Workflow already has an unfinished job")
        extraction = session.exec(
            select(Extraction)
            .where(
                col(Extraction.user_id) == user.id,
                col(Extraction.workflow_id) == workflow.id,
            )
            .with_for_update()
        ).one_or_none()
        if extraction is None:
            raise missing()
        number = (
            session.exec(
                select(
                    func.coalesce(func.max(col(ExtractionVersion.number)), 0),
                ).where(col(ExtractionVersion.extraction_id) == extraction.id)
            ).one()
            + 1
        )
    documents = [
        get_document(document_id, session, user) for document_id in request.source_ids
    ]
    if request.csv_fast_path and documents[0].document_type != "csv":
        raise HTTPException(422, "CSV fast path requires a registered CSV")
    prior = (
        read_revision(session, user.id, workflow.id, workflow.context_revision)
        if workflow.context_revision
        else None
    )
    if (
        request.delivery_revision
        and request.delivery_revision != workflow.context_revision
    ):
        raise HTTPException(412, "Workflow version changed")
    previous = (
        prior.context_json.get("report_binding")
        if prior and not request.delivery_mode
        else None
    )
    template_sections = 0
    binding = None
    scope = (
        request.source_scope.model_dump(mode="json")
        | {"identity_fields": request.identity_fields}
        if request.source_scope
        else None
    )
    template_id = (
        None if request.delivery_mode == "task" else request.template_version_id
    )
    section_ids = request.template_section_ids
    if previous:
        validate_binding(previous, user.id)
        template_id = template_id or UUID(previous["version_id"])
        if not request.template_version_id and section_ids is None:
            section_ids = previous["section_ids"]
    if section_ids and not template_id:
        raise HTTPException(422, "Select a confirmed template before choosing sections")
    if template_id:
        from app.services.report_content import ReportFailure
        from app.services.report_evidence import template_spec

        if not settings.REPORT_WORKFLOWS_ENABLED:
            raise missing()
        try:
            template, confirmed = template_spec(session, user.id, template_id)
            if any(doc.sha256 == template.source_sha256 for doc in documents):
                raise HTTPException(422, "A template cannot supply current data")
            template_sections = len(confirmed.spec["report_sections"])
            if request.delivery_mode != "auto":
                binding = make_binding(user.id, confirmed, request.goal, section_ids)
            if scope and request.target_schema and binding is not None:
                from app.services.source_bindings import report_scope

                scope = report_scope(
                    scope,
                    binding["requirements"],
                    confirmed.spec.get("metric_definitions", {}),
                    request.target_schema,
                )
        except ReportFailure as exc:
            if str(exc) == "report_scope_invalid":
                raise missing() from None
            raise HTTPException(409, "Template must be confirmed") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    check_workflow_admission(session)
    workflow.goal = request.goal
    workflow.status = "queued"
    version = ExtractionVersion(
        user_id=user.id, extraction_id=extraction.id, number=number
    )
    session.add(version)
    session.flush()
    for position, document in enumerate(documents):
        session.add(
            ExtractionSource(
                user_id=user.id,
                extraction_version_id=version.id,
                document_id=document.id,
                position=position,
                input_sha256=document.sha256,
            )
        )
    advance_revision(
        session,
        workflow,
        "extract",
        {
            "extraction_id": str(extraction.id),
            "extraction_version_id": str(version.id),
            "document_ids": [str(document.id) for document in documents],
            "goal": request.goal,
            "target_schema": request.target_schema.model_dump(mode="json")
            if request.target_schema
            else None,
            "identity_fields": request.identity_fields,
            "csv_fast_path": request.csv_fast_path,
            "source_scope": scope,
            **({"report_binding": binding} if binding or request.delivery_mode else {}),
            **(
                {
                    "delivery": {
                        "requested": request.delivery_mode,
                        "version": str(version.id),
                        "template": str(template_id) if template_id else None,
                        "sections": template_sections,
                    },
                    "report_id": None,
                    "analysis_pending": None,
                    "active_plan_version": None,
                    "analysis_coverage": None,
                    "analysis_purpose": None,
                    "plan_review": None,
                    "report_review": None,
                }
                if request.delivery_mode
                else {"delivery": None}
                if prior and prior.context_json.get("delivery")
                else {}
            ),
            "next_action": "parse_documents",
            "request_key": idempotency_key,
            "request_hash": fingerprint,
        },
        expected_revision=workflow.context_revision,
    )
    result = job_receipt(enqueue(session, workflow, "extract"))
    session.commit()
    return result


@router.get("/workflows/{workflow_id}")
def read_workflow(
    workflow_id: UUID, session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    workflow = session.get(WorkflowRun, workflow_id)
    if not workflow or workflow.user_id != user.id:
        raise missing()
    extraction = session.exec(
        select(Extraction).where(
            col(Extraction.workflow_id) == workflow.id,
            col(Extraction.user_id) == user.id,
        )
    ).one_or_none()
    job = latest_job(session, workflow_id)
    version_id = extraction.active_version_id if extraction else None
    data = (
        session.exec(
            select(DataVersion).where(
                col(DataVersion.extraction_version_id) == version_id,
                col(DataVersion.user_id) == user.id,
            )
        ).one_or_none()
        if version_id
        else None
    )
    status = workflow.status
    if job and job.status in {
        "queued",
        "running",
        "cancel_requested",
        "failed",
        "cancelled",
    }:
        status = (
            "needs_review"
            if job.failure_code == "analysis_needs_review"
            else job.status
        )
    result = {
        "workflow_id": workflow.id,
        "status": status,
        "phase": workflow.phase,
        "revision": workflow.context_revision,
        "job_id": job.id if job else None,
        "extraction_id": extraction.id if extraction else None,
        "extraction_version_id": version_id,
        "data_version_id": data.id if data else None,
        "failure_code": job.failure_code if job else None,
    }

    if workflow.context_revision:
        revision = read_revision(
            session, user.id, workflow.id, workflow.context_revision
        )
        context = revision.context_json if revision else {}
        delivery = context.get("delivery")
        if delivery:
            result["delivery"] = {
                **delivery,
                "goal": context["goal"],
                "document_ids": context["document_ids"],
                "report_id": context.get("report_id"),
            }
            if delivery["version"] != str(version_id):
                result.update(extraction_version_id=None, data_version_id=None)
        if (job and job.phase == "analysis" and job.failure_code == "analysis_needs_review"
                and workflow.phase == "analysis_done" and workflow.status == "needs_review"
                and context.get("analysis_question")
                and context.get("last_committed_effect_id") == str(job.id)):
            result["analysis_question"] = context["analysis_question"]
        pending = context.get("analysis_pending")
        if (
            pending
            and job
            and job.failure_code == "analysis_needs_review"
            and job.phase == "analysis"
            and workflow.phase == "analysis_done"
            and context.get("last_committed_effect_id") == str(job.id)
            and pending["version"] == context.get("source_data_version_id")
            and pending["plan_id"] == context.get("active_plan_version")
        ):
            result["analysis_pending"] = pending
        if (
            revision
            and revision.context_json.get("analysis_coverage")
            and revision.context_json["analysis_coverage"]["version"]
            == revision.context_json.get("source_data_version_id")
            and revision.context_json["analysis_coverage"].get("plan_id")
            == revision.context_json.get("active_plan_version")
        ):
            result["analysis_coverage"] = revision.context_json["analysis_coverage"]
            result["plan_review"] = revision.context_json.get("plan_review")
        binding = revision.context_json.get("report_binding") if revision else None
        if binding:
            validate_binding(binding, user.id)
            result.update(
                template_version_id=binding["version_id"],
                report_requirements=binding["requirements"],
            )
    if settings.ANALYSIS_WORKFLOWS_ENABLED:
        from app.analysis_models import AnalysisPlan, AnalysisPlanVersion

        analysis_job = (
            job
            if job and job.phase == "analysis"
            else latest_job(session, workflow.id, "analysis")
        )
        if analysis_job and (
            not result.get("delivery") or context.get("active_plan_version")
        ):
            plan = session.exec(
                select(AnalysisPlan).where(
                    col(AnalysisPlan.user_id) == user.id,
                    col(AnalysisPlan.workflow_id) == workflow.id,
                    col(AnalysisPlan.workflow_job_id) == analysis_job.id,
                )
            ).one_or_none()
            if plan:
                version = session.exec(
                    select(AnalysisPlanVersion).where(
                        col(AnalysisPlanVersion.plan_id) == plan.id,
                        col(AnalysisPlanVersion.user_id) == user.id,
                        col(AnalysisPlanVersion.number) == plan.active_number,
                    )
                ).one_or_none()
                if version:
                    result["analysis_plan_id"] = plan.id
                    result["analysis_plan_version_id"] = version.id
    return result


def require_job(session: Session, job_id: UUID, user_id: UUID) -> WorkflowJob:
    job = session.get(WorkflowJob, job_id)
    if not job or job.user_id != user_id:
        raise missing()
    return job


@router.get("/workflow-jobs/{job_id}")
def read_job(job_id: UUID, session: SessionDep, user: CurrentUser) -> dict[str, Any]:
    job = require_job(session, job_id, user.id)
    return job_receipt(job) | {
        "status": job.status,
        "phase": job.phase,
        "generation": job.generation,
        "failure_code": job.failure_code,
        "finished_at": job.finished_at,
    }


@router.get("/workflow-jobs/{job_id}/events", response_class=StreamingResponse)
def workflow_events(
    job_id: UUID,
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    last_event_id: Annotated[str | None, Header()] = None,
) -> StreamingResponse:
    owner = user.id
    job = progress_job(require_job(session, job_id, owner))
    session.close()
    redis = getattr(request.app.state, "progress_redis", None)
    frames = (
        progress_sse.stream(redis, workflow_reader, settings, job, owner, last_event_id)
        if redis is not None
        else snapshot_only(job)
    )
    return StreamingResponse(
        frames,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
    )


def selected_version(
    session: Session,
    extraction_id: UUID,
    user_id: UUID,
    version_id: UUID | None,
) -> tuple[Extraction, ExtractionVersion]:
    extraction = session.get(Extraction, extraction_id)
    if not extraction or extraction.user_id != user_id:
        raise missing()
    key = version_id or extraction.active_version_id
    version = session.get(ExtractionVersion, key) if key else None
    if (
        not version
        or version.user_id != user_id
        or version.extraction_id != extraction.id
        or version.status not in {"ready", "confirmed"}
    ):
        raise missing()
    return extraction, version


@router.get("/extractions/{extraction_id}/records")
def read_records(
    extraction_id: UUID,
    response: Response,
    session: SessionDep,
    user: CurrentUser,
    version_id: UUID | None = None,
    cursor: Annotated[str | None, Query(max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> dict[str, Any]:
    after = cursor_position(extraction_id, cursor, version_id) if cursor else None
    _, version = selected_version(
        session, extraction_id, user.id, after[0] if after else version_id
    )
    grouping = select(
        ExtractionRecord.record_order, ExtractionRecord.logical_record_id
    ).where(
        col(ExtractionRecord.extraction_version_id) == version.id,
        col(ExtractionRecord.user_id) == user.id,
    )
    if after:
        grouping = grouping.where(
            or_(
                col(ExtractionRecord.record_order) > after[1],
                and_(
                    col(ExtractionRecord.record_order) == after[1],
                    col(ExtractionRecord.logical_record_id) > str(after[2]),
                ),
            )
        )
    groups = session.exec(
        grouping.distinct()
        .order_by(
            col(ExtractionRecord.record_order),
            col(ExtractionRecord.logical_record_id),
        )
        .limit(limit + 1)
    ).all()
    sources = version_sources(session, version, user.id)
    document_ids = {source.id: doc.id for source, doc in sources}
    records: list[dict[str, Any]] = []
    used_bytes = 0
    for order, logical in groups[:limit]:
        rows = session.exec(
            select(ExtractionRecord)
            .where(
                col(ExtractionRecord.user_id) == user.id,
                col(ExtractionRecord.extraction_version_id) == version.id,
                col(ExtractionRecord.logical_record_id) == logical,
            )
            .order_by(col(ExtractionRecord.field_id), col(ExtractionRecord.id))
        ).all()
        record = {
            "record_order": order,
            "logical_record_id": logical,
            "field_values": [
                row.model_dump(
                    mode="json",
                    exclude={
                        "user_id",
                        "created_at",
                        "record_order",
                        "logical_record_id",
                        "extraction_version_id",
                        "extraction_source_id",
                    },
                )
                | {"document_id": str(document_ids[row.extraction_source_id])}
                for row in rows
            ],
        }
        size = len(json.dumps(record, ensure_ascii=False).encode())
        if used_bytes + size > PAGE_BYTES:
            if not records:
                raise HTTPException(422, "Logical record exceeds preview limit")
            break
        records.append(record)
        used_bytes += size
    next_cursor = None
    if records and len(records) < len(groups):
        order, logical = groups[len(records) - 1]
        next_cursor = cursor_for(extraction_id, version.id, order, UUID(logical))
    response.headers["ETag"] = entity_tag(version.id)
    from app.services.source_bindings import binding_preview
    from app.services.source_snapshot import preview

    return {
        **preview(session, version, sources),
        **binding_preview(version, sources),
        "extraction_version_id": version.id,
        "status": version.status,
        "schema": {"fields": version.schema_definition["fields"]}
        if {"source_snapshot", "retail_snapshot", "source_binding"}.intersection(version.schema_definition)
        else version.schema_definition,
        "records": records,
        "next_cursor": next_cursor,
        "sources": [
            {
                "document_id": doc.id,
                "file_name": doc.file_name,
                "status": source.parse_status,
                "warnings": source.warnings,
            }
            for source, doc in sources
        ],
    }


@router.post("/extractions/{extraction_id}/confirm", status_code=202)
def confirm_extraction(
    extraction_id: UUID,
    payload: Confirmation,
    session: SessionDep,
    user: CurrentUser,
    idempotency_key: IdempotencyKey,
    if_match: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    if if_match is None:
        raise HTTPException(428, "If-Match is required")
    if if_match != entity_tag(payload.version_id):
        raise HTTPException(412, "Extraction version changed")
    extraction, version = selected_version(
        session, extraction_id, user.id, payload.version_id
    )
    if (
        payload.unit_resolutions or payload.confirm_relations
    ) and "source_binding" not in version.schema_definition:
        raise HTTPException(422, "No source unit review for this extraction")
    confirmation = {
        **({"confirm_relations": True} if payload.confirm_relations else {}),
        **(
            {"unit_resolutions": payload.unit_resolutions}
            if payload.unit_resolutions
            else {}
        ),
        "accepted_record_ids": sorted(str(item) for item in payload.accepted_record_ids)
        if payload.accepted_record_ids is not None
        else None,
        "resolutions": {
            str(key): str(value) for key, value in payload.resolutions.items()
        },
        "accept_failed_sources": payload.accept_failed_sources,
        **({"review_sha256": payload.review_sha256} if payload.review_sha256 else {}),
        "request_key": idempotency_key,
    }
    if version.status == "ready":
        try:
            materialize_selection(session, version, confirmation)
        except EvidenceError as error:
            raise HTTPException(422, str(error)) from None
    if session.get(AnalysisQueueGate, 1, with_for_update=True) is None:
        raise HTTPException(503, "Task queue is unavailable")
    workflow = session.get(
        WorkflowRun,
        extraction.workflow_id,
        with_for_update=True,
        populate_existing=True,
    )
    current = session.get(
        Extraction, extraction_id, with_for_update=True, populate_existing=True
    )
    version = session.get(
        ExtractionVersion,
        payload.version_id,
        with_for_update=True,
        populate_existing=True,
    )
    if not workflow or not current or not version:
        raise missing()
    if version.status == "confirmed":
        if version.confirmation != confirmation:
            raise HTTPException(409, "Extraction version is already confirmed")
        published = revision_job(
            session, workflow, "publish", "extraction_version_id", str(version.id)
        )
        if published:
            return job_receipt(published[0])
        raise HTTPException(409, "Publication job unavailable")
    if current.active_version_id != version.id or workflow.phase == "extract":
        raise HTTPException(412, "Extraction version changed")
    check_workflow_admission(session)
    version.status = "confirmed"
    version.confirmed_at = database_now(session)
    version.confirmation = confirmation
    session.add(version)
    workflow.status = "queued"
    advance_revision(
        session,
        workflow,
        "publish",
        {
            "next_action": "build_standard_csv",
            "extraction_version_id": str(version.id),
        },
        expected_revision=workflow.context_revision,
    )
    result = job_receipt(enqueue(session, workflow, "publish"))
    session.commit()
    return result


@router.get("/data-versions/{version_id}")
def read_data_version(
    version_id: UUID, session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    version = session.get(DataVersion, version_id)
    if not version or version.user_id != user.id:
        raise missing()
    result = {
        "data_version_id": version.id,
        "dataset_id": version.dataset_id,
        "extraction_version_id": version.extraction_version_id,
        "created_at": version.created_at,
        "row_count": version.row_count,
        "sha256": version.content_sha256,
        "lineage_sha256": version.lineage_sha256,
        "schema": version.schema_definition,
        "quality": version.quality_json,
    }
    if version.parent_version_id is not None:
        result["parent_data_version_id"] = version.parent_version_id
    return result
