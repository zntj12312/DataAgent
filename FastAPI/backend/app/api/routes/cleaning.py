"""Authenticated cleaning plans, previews and version-pinned confirmations."""

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlmodel import Session, col, select

from app.api.deps import CurrentUser, SessionDep
from app.api.routes.workflows import (
    IdempotencyKey,
    enqueue,
    job_receipt,
    latest_job,
    missing,
)
from app.cleaning_models import CleaningPlan, CleaningPlanVersion
from app.core.config import settings
from app.core.db import database_now
from app.models import AnalysisQueueGate
from app.schemas.cleaning import (
    Confirmation,
    NewCleaningPlan,
    PreviewRequest,
    output_schema,
    quality_rules,
)
from app.schemas.workflow_documents import ExtractionSchema
from app.services.cleaning_storage import (
    MAX_ROWS,
    CleaningFailure,
    digest,
    workflow_identity,
)
from app.services.context_compactor import compact_workflow_context
from app.services.workflow_context import advance_revision
from app.services.workflow_queue import check_workflow_admission
from app.workflow_models import DataVersion, WorkflowJob, WorkflowRun

router = APIRouter(tags=["cleaning"])


def plan_version(
    session: Session,
    plan: CleaningPlan,
    version_id: UUID | None = None,
    *,
    lock: bool = False,
) -> CleaningPlanVersion:
    query = select(CleaningPlanVersion).where(
        col(CleaningPlanVersion.user_id) == plan.user_id,
        col(CleaningPlanVersion.plan_id) == plan.id,
    )
    if version_id is None:
        query = query.where(col(CleaningPlanVersion.number) == plan.active_number)
    else:
        query = query.where(col(CleaningPlanVersion.id) == version_id)
    version = session.exec(query.with_for_update() if lock else query).one_or_none()
    if version is None:
        raise missing()
    return version


def find_plan(
    session: Session, plan_id: UUID, owner: UUID, *, lock: bool = False
) -> CleaningPlan:
    plan = session.get(
        CleaningPlan, plan_id, with_for_update=lock, populate_existing=lock
    )
    if plan is None or plan.user_id != owner:
        raise missing()
    return plan


def find_workflow(session: Session, workflow_id: UUID, owner: UUID) -> WorkflowRun:
    workflow = session.get(
        WorkflowRun, workflow_id, with_for_update=True, populate_existing=True
    )
    if workflow is None or workflow.user_id != owner:
        raise missing()
    return workflow


def require_idle(session: Session, workflow: WorkflowRun) -> None:
    job = latest_job(session, workflow.id)
    if job and job.status in {"queued", "running", "cancel_requested"}:
        raise HTTPException(409, "Workflow already has an unfinished job")


def admission_gate(session: Session) -> None:
    if (
        settings.ANALYSIS_EXECUTION != "celery"
        or session.get(AnalysisQueueGate, 1, with_for_update=True) is None
    ):
        raise HTTPException(503, "Cleaning requires the shared task queue")


def job_public(
    session: Session, job_id: UUID | None, owner: UUID
) -> dict[str, Any] | None:
    job = session.get(WorkflowJob, job_id) if job_id else None
    return (
        job_receipt(job) | {"status": job.status}
        if job and job.user_id == owner
        else None
    )


def repeat_receipt(session: Session, job_id: UUID, owner: UUID) -> dict[str, Any]:
    job = session.get(WorkflowJob, job_id)
    if job is None or job.user_id != owner:
        raise missing()
    return job_receipt(job)


def plan_public(
    session: Session, plan: CleaningPlan, version: CleaningPlanVersion
) -> dict[str, Any]:
    return {
        "plan_id": plan.id,
        "plan_version_id": version.id,
        "plan_version": version.number,
        "active_plan_version": plan.active_number,
        "workflow_id": plan.workflow_id,
        "input_data_version_id": plan.input_data_version_id,
        "input_sha256": version.input_sha256,
        "plan_sha256": version.plan_sha256,
        "schema_version": version.schema_version,
        "created_from": version.origin,
        "risk_level": version.risk_level,
        "reason": version.definition["reason"],
        "operations": version.definition["operations"],
        "operation_order": list(range(1, len(version.definition["operations"]) + 1)),
        "output_schema": version.output_schema,
        "rules": version.rules,
        "preview_fingerprint": version.preview_fingerprint,
        "preview": version.preview,
        "confirmed_at": version.confirmed_at,
        "preview_job": job_public(session, version.preview_job_id, plan.user_id),
        "execute_job": job_public(session, version.execute_job_id, plan.user_id),
        "published_data_version_id": version.published_version_id,
    }


@router.post("/data-versions/{version_id}/cleaning-plans", status_code=201)
def create_plan(
    version_id: UUID,
    request: NewCleaningPlan,
    session: SessionDep,
    user: CurrentUser,
    idempotency_key: IdempotencyKey,
) -> dict[str, Any]:
    source = session.get(DataVersion, version_id)
    if source is None or source.user_id != user.id:
        raise missing()
    if source.row_count > MAX_ROWS:
        raise HTTPException(422, "DataVersion exceeds the cleaning row budget")
    try:
        workflow_id, identities = workflow_identity(session, source)
        schema = output_schema(
            ExtractionSchema.model_validate(source.schema_definition),
            request,
            identity_fields=identities,
        )
        rules = quality_rules(schema, request).model_dump(
            mode="json", exclude_none=True
        )
    except CleaningFailure:
        raise missing() from None
    except ValueError as error:
        detail = (
            str(error)
            if str(error)
            in {
                "unknown_cleaning_field",
                "confirmed_identity_required",
                "unit_incompatible",
                "normalization_type_mismatch",
                "outlier_type_mismatch",
                "duplicate_output_field",
                "unknown_quality_field",
                "quality_type_mismatch",
            }
            else "Invalid cleaning plan"
        )
        raise HTTPException(422, detail) from None
    workflow = find_workflow(session, workflow_id, user.id)
    definition = request.model_dump(mode="json")
    model_schema = schema.model_dump(mode="json")
    fingerprint = digest(
        {
            "input": str(source.id),
            "sha256": source.content_sha256,
            "definition": definition,
            "rules": rules,
            "output_schema": model_schema,
        }
    )
    existing = session.exec(
        select(CleaningPlanVersion).where(
            col(CleaningPlanVersion.user_id) == user.id,
            col(CleaningPlanVersion.request_key) == idempotency_key,
        )
    ).one_or_none()
    if existing:
        if existing.plan_sha256 != fingerprint:
            raise HTTPException(409, "Idempotency key was used for another request")
        plan = find_plan(session, existing.plan_id, user.id)
        return plan_public(session, plan, existing)
    if request.plan_id:
        plan = find_plan(session, request.plan_id, user.id, lock=True)
        if plan.input_data_version_id != source.id or plan.workflow_id != workflow.id:
            raise HTTPException(409, "Plan is bound to another input version")
        require_idle(session, workflow)
        plan.active_number += 1
    else:
        plan = CleaningPlan(
            user_id=user.id, workflow_id=workflow.id, input_data_version_id=source.id
        )
    session.add(plan)
    session.flush()
    version = CleaningPlanVersion(
        user_id=user.id,
        plan_id=plan.id,
        number=plan.active_number,
        schema_version=request.schema_version,
        risk_level=request.risk,
        definition=definition,
        rules=rules,
        output_schema=model_schema,
        input_sha256=source.content_sha256,
        plan_sha256=fingerprint,
        request_key=idempotency_key,
    )
    session.add(version)
    session.flush()
    result = plan_public(session, plan, version)
    session.commit()
    return result


@router.get("/cleaning-plans/{plan_id}")
def read_plan(
    plan_id: UUID,
    session: SessionDep,
    user: CurrentUser,
    version_id: UUID | None = None,
) -> dict[str, Any]:
    plan = find_plan(session, plan_id, user.id)
    return plan_public(session, plan, plan_version(session, plan, version_id))


def enqueue_cleaning(
    session: Session,
    workflow: WorkflowRun,
    version: CleaningPlanVersion,
    phase: str,
    now: datetime,
) -> WorkflowJob:
    require_idle(session, workflow)
    check_workflow_admission(session)
    compact_workflow_context(
        session, workflow, expected_revision=workflow.context_revision
    )
    workflow.status = "queued"
    advance_revision(
        session,
        workflow,
        phase,
        {
            "cleaning_plan_version_id": str(version.id),
            "cleaning_plan_hash": version.plan_sha256,
            "plan_refs": {"cleaning": str(version.id)},
            "rule_refs": {"cleaning": digest(version.rules)},
            "cleaning_queued_at": now.isoformat(),
        },
        expected_revision=workflow.context_revision,
    )
    return enqueue(session, workflow, phase)


@router.post("/cleaning-plans/{plan_id}/preview", status_code=202)
def preview_plan(
    plan_id: UUID,
    payload: PreviewRequest,
    session: SessionDep,
    user: CurrentUser,
    idempotency_key: IdempotencyKey,
) -> dict[str, Any]:
    plan = find_plan(session, plan_id, user.id)
    admission_gate(session)
    workflow = find_workflow(session, plan.workflow_id, user.id)
    plan = find_plan(session, plan_id, user.id, lock=True)
    version = plan_version(session, plan, payload.plan_version_id, lock=True)
    if version.preview_job_id:
        if version.preview_key == idempotency_key:
            return repeat_receipt(session, version.preview_job_id, user.id)
        raise HTTPException(409, "Preview already exists for this plan version")
    if plan.active_number != version.number:
        raise HTTPException(409, "Plan version is stale")
    job = enqueue_cleaning(
        session, workflow, version, "clean_preview", database_now(session)
    )
    version.preview_key, version.preview_job_id = idempotency_key, job.id
    session.add(version)
    result = job_receipt(job)
    session.commit()
    return result


@router.post("/cleaning-plans/{plan_id}/confirm", status_code=202)
def confirm_plan(
    plan_id: UUID,
    payload: Confirmation,
    session: SessionDep,
    user: CurrentUser,
    idempotency_key: IdempotencyKey,
) -> dict[str, Any]:
    plan = find_plan(session, plan_id, user.id)
    admission_gate(session)
    workflow = find_workflow(session, plan.workflow_id, user.id)
    plan = find_plan(session, plan_id, user.id, lock=True)
    version = plan_version(session, plan, payload.plan_version_id, lock=True)
    source = session.get(DataVersion, plan.input_data_version_id)
    if (
        source is None
        or source.user_id != user.id
        or source.id != payload.input_data_version_id
        or source.content_sha256 != version.input_sha256
        or payload.preview_fingerprint != version.preview_fingerprint
    ):
        raise HTTPException(412, "Plan input or preview does not match")
    if version.execute_job_id:
        if (
            version.confirm_key == idempotency_key
            and version.approved_high_risk == payload.approve_high_risk
        ):
            return repeat_receipt(session, version.execute_job_id, user.id)
        raise HTTPException(409, "Plan version is already confirmed")
    if plan.active_number != version.number:
        raise HTTPException(412, "Plan version is stale")
    if not version.preview or version.preview.get("passed") is not True:
        raise HTTPException(422, "The preview did not pass independent validation")
    if version.risk_level == "high" and not payload.approve_high_risk:
        raise HTTPException(
            422, "Explicit approval is required for high-risk operations"
        )
    now = database_now(session)
    job = enqueue_cleaning(session, workflow, version, "clean_execute", now)
    version.execute_job_id = job.id
    version.confirm_key, version.approved_high_risk = (
        idempotency_key,
        payload.approve_high_risk,
    )
    version.confirmed_at = now
    session.add(version)
    result = job_receipt(job)
    session.commit()
    return result
