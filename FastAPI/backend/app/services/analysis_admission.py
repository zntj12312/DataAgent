"""Admit a scoped analysis job in the existing Workflow and Outbox transaction."""

from hashlib import sha256
from typing import Any

from fastapi import HTTPException
from sqlmodel import Session

from app.core.config import settings
from app.models import AnalysisQueueGate, User
from app.schemas.analysis_workflow import AnalysisRequest, assert_scope
from app.schemas.workflow_documents import ExtractionSchema
from app.services.cleaning_storage import (
    MAX_ROWS,
    CleaningFailure,
    digest,
    workflow_identity,
)
from app.services.context_compactor import compact_workflow_context
from app.services.workflow_context import advance_revision, read_revision
from app.services.workflow_queue import check_workflow_admission
from app.workflow_models import DataVersion, WorkflowRun


def analysis_resources(fact_count: int) -> dict[str, int]:
    # One turn each for context, plan and finalization. A complete batch
    # normally takes three more (stage, execute, submit). This is a ceiling,
    # not a reservation. Review and repair spend the same turn allowance.
    slots = settings.P3_EXECUTION_BUDGET or max(1, (settings.P3_MODEL_BUDGET - 3) // 3)
    return {
        "executions": slots,
        "submissions": settings.P3_SUBMISSION_BUDGET
        or (slots * settings.P3_METRICS_PER_BATCH + fact_count),
        "model_calls": settings.P3_MODEL_BUDGET,
        "seconds": settings.P3_DEADLINE_SECONDS,
        "tokens": settings.P3_TOKEN_BUDGET,
    }


_SCOPE_ERRORS = {
    "analysis_unknown_field",
    "analysis_invalid_date_field",
    "analysis_invalid_metric_field",
    "analysis_unit_mismatch",
}


def admit_analysis(
    request: AnalysisRequest,
    session: Session,
    user: User,
    key: str,
    *,
    continuation: dict | None = None,
) -> dict[str, Any]:
    from app.api.routes.workflows import (
        enqueue,
        job_receipt,
        latest_job,
        missing,
        revision_job,
    )

    if not settings.ANALYSIS_WORKFLOWS_ENABLED:
        raise missing()
    # Only HTTP admission depends on the API process mode. A continuation is already running under a Celery lease.
    if not continuation and settings.ANALYSIS_EXECUTION != "celery":
        raise HTTPException(503, "Analysis requires the shared task queue")
    source = session.get(DataVersion, request.source_data_version_id)
    if source is None or source.user_id != user.id:
        raise missing()
    if not source.dataset_id or source.row_count > MAX_ROWS:
        raise HTTPException(422, "DataVersion exceeds the analysis snapshot budget")
    try:
        workflow_id, _ = workflow_identity(session, source)
        scope = assert_scope(
            request, ExtractionSchema.model_validate(source.schema_definition)
        )
    except CleaningFailure:
        raise missing() from None
    except ValueError as error:
        detail = str(error) if str(error) in _SCOPE_ERRORS else "Invalid analysis scope"
        raise HTTPException(422, detail) from None
    if request.workflow_id is not None and request.workflow_id != workflow_id:
        raise missing()
    if (
        not continuation
        and session.get(AnalysisQueueGate, 1, with_for_update=True) is None
    ):
        raise HTTPException(503, "Task queue is unavailable")
    workflow = session.get(WorkflowRun, workflow_id, with_for_update=True)
    if workflow is None or workflow.user_id != user.id:
        raise missing()
    request_hash = sha256(request.model_dump_json().encode()).hexdigest()
    existing = revision_job(session, workflow, "analysis", "analysis_request_key", key)
    if existing:
        if existing[1].context_json.get("analysis_request_hash") != request_hash:
            raise HTTPException(409, "Idempotency key was used for another request")
        return job_receipt(existing[0])
    previous = latest_job(session, workflow.id)
    if previous and previous.status in {"queued", "running", "cancel_requested"}:
        raise HTTPException(409, "Workflow already has an unfinished job")
    if request.analysis_purpose == "report":
        previous_context = read_revision(
            session, user.id, workflow.id, workflow.context_revision
        )
        if (
            not previous_context
            or not previous_context.context_json.get("report_binding")
            or request.metric_definitions
            or request.fact_refs
        ):
            raise HTTPException(
                422,
                "Full report planning requires a confirmed template and autonomous scope",
            )
    if not continuation:
        check_workflow_admission(session)
    compact_workflow_context(
        session, workflow, expected_revision=workflow.context_revision
    )
    workflow.status = "queued"
    input_fingerprint = digest(
        {
            "version": str(source.id),
            "csv": source.content_sha256,
            "lineage": source.lineage_sha256,
            "scope": scope,
        }
    )
    advance_revision(
        session,
        workflow,
        "analysis",
        {
            **(
                {
                    "delivery": continuation
                    | {
                        "next": "report"
                        if request.analysis_purpose == "report"
                        else None,
                        "analysis_key": key,
                    }
                }
                if continuation
                else {}
            ),
            "analysis_request_key": key,
            "analysis_request_hash": request_hash,
            "analysis_goal": request.analysis_goal,
            "analysis_review_version": 1,
            "analysis_result_protocol": "model-cli.v2",
            "review_recalculation": None,
            "analysis_purpose": request.analysis_purpose,
            "plan_review": None,
            "analysis_coverage": None,
            "analysis_scope": scope,
            "analysis_batch_policy": {
                "version": 2,
                "size": settings.P3_METRICS_PER_BATCH,
            },
            "source_data_version_id": str(source.id),
            "input_fingerprint": input_fingerprint,
            "remaining_budget": analysis_resources(len(request.fact_refs)),
            "analysis_pending": None,
        },
        expected_revision=workflow.context_revision,
    )
    result = job_receipt(enqueue(session, workflow, "analysis"))
    if not continuation:
        session.commit()
    return result
