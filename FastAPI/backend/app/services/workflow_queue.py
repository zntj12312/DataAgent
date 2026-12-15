"""Workflow consumption under the same execution gate as analysis tasks."""

from datetime import timedelta
from uuid import UUID, uuid4

from sqlmodel import Session

from app.core.config import settings
from app.core.db import database_now, engine
from app.models import AnalysisQueueGate
from app.services.execution_capacity import DEFER_SECONDS, EXECUTION_GATE, occupancy
from app.services.execution_lease import WorkflowLease


def check_workflow_admission(session: Session) -> None:
    from app.services.outbox import check_queue_admission

    check_queue_admission(session)


def claim_workflow_execution(job_id: UUID, generation: int) -> WorkflowLease | None:
    if not settings.WORKFLOWS_ENABLED:
        return None

    from app.workflow_models import WorkflowJob, WorkflowOutbox

    with Session(engine) as session:
        if session.get(AnalysisQueueGate, EXECUTION_GATE, with_for_update=True) is None:
            raise RuntimeError("Analysis execution gate is missing")
        row = session.get(WorkflowJob, job_id, with_for_update=True)
        if (
            row is None
            or row.status != "queued"
            or row.generation != generation
            or row.execution_owner is not None
        ):
            return None
        now = database_now(session)
        if not occupancy(session).allows(row):
            publication = session.get(WorkflowOutbox, job_id, with_for_update=True)
            if publication is not None and publication.generation == generation:
                publication.claim_token = publication.claim_until = None
                publication.next_attempt_at = now + timedelta(seconds=DEFER_SECONDS)
                session.commit()
            return None

        owner = uuid4()
        row.status = "running"
        row.execution_owner = owner
        row.execution_started_at = row.execution_started_at or now
        row.lease_expires_at = now + timedelta(seconds=settings.ANALYSIS_LEASE_SECONDS)
        session.commit()
        return WorkflowLease(job_id, generation, owner)
