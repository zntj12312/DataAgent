"""Owner-scoped cancellation of a queued or running workflow job."""

from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlmodel import col, select

from app.api.deps import CurrentUser, SessionDep
from app.api.routes.workflows import job_receipt, missing
from app.services.workflow_cancel import request_cancellation
from app.workflow_models import WorkflowJob

router = APIRouter(tags=["document-workflows"])


@router.post("/workflow-jobs/{job_id}/cancel", status_code=202)
def cancel_job(job_id: UUID, session: SessionDep, user: CurrentUser) -> dict:
    job = session.exec(
        select(WorkflowJob)
        .where(col(WorkflowJob.id) == job_id, col(WorkflowJob.user_id) == user.id)
        .with_for_update()
    ).one_or_none()
    if job is None:
        raise missing()
    if job.status in {"succeeded", "failed"}:
        raise HTTPException(409, "Workflow job is already finished")
    request_cancellation(session, job)
    return job_receipt(job) | {
        "status": job.status,
        "phase": job.phase,
        "generation": job.generation,
        "failure_code": job.failure_code,
        "finished_at": job.finished_at,
    }
