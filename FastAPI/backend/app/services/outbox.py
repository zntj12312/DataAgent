"""Shared admission and recoverable Redis delivery for analysis and workflows."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Event
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from celery import Celery
from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlmodel import Session, col, select

from app.agents.deerflow import DeerFlowAnalysisAgent
from app.core.config import settings
from app.core.db import database_now, engine
from app.core.observability import (
    configure_logging,
    event,
    exception_event,
)
from app.core.task_queue import create_celery, publish_workflow
from app.models import AnalysisOutbox, AnalysisQueueGate, AnalysisTask
from app.schemas.tasks import TaskPublic
from app.services.analysis_agent import make_agent
from app.services.execution_capacity import (
    Occupancy,
    occupancy,
    reconcile_remote_capacity,
)
from app.services.progress_producer import queued
from app.services.progress_store import ProgressStore
from app.services.task_runner import persist_remote
from app.services.tasks import retire_queued_task, retired

if TYPE_CHECKING:
    from app.workflow_models import WorkflowJob, WorkflowOutbox

logger = logging.getLogger(__name__)
PUBLISH_LEASE = 12
REPUBLISH_AFTER = 30
MAX_QUEUE_WAIT = timedelta(hours=3)
MAX_GENERATIONS = 3


def check_queue_admission(session: Session) -> None:
    from app.services.tasks import unavailable

    if session.get(AnalysisQueueGate, 1, with_for_update=True) is None:
        raise unavailable()
    outstanding = session.exec(
        select(func.count())
        .select_from(AnalysisTask)
        .where(
            col(AnalysisTask.status) == "running",
            col(AnalysisTask.queue_generation) > 0,
        )
    ).one()
    if settings.WORKFLOWS_ENABLED:
        from app.workflow_models import WorkflowJob

        outstanding += session.exec(
            select(func.count())
            .select_from(WorkflowJob)
            .where(col(WorkflowJob.status).in_(("queued", "running", "cancel_requested")))
        ).one()
    if outstanding >= settings.ANALYSIS_QUEUE_LIMIT:
        event(logger, "analysis_queue_full", status=429)
        raise HTTPException(429, "Analysis queue is full", headers={"Retry-After": "2"})


def admit(_session: Session, _task: AnalysisTask) -> TaskPublic:
    raise retired()


@dataclass(frozen=True)
class Publication:
    task_id: UUID
    generation: int
    token: UUID
    attempt: int
    queued_at: datetime
    workflow: bool = False
    analysis: bool = False


def _capacity_filters(model: type[AnalysisTask] | type[WorkflowJob], now: datetime, active: Occupancy):
    eligible = [
        col(model.remote_capacity_held).is_(True),
        col(model.queued_at) <= now - MAX_QUEUE_WAIT,
    ]
    if active.total < settings.ANALYSIS_EXECUTION_LIMIT:
        saturated = [
            user
            for user, count in active.by_user.items()
            if count >= settings.ANALYSIS_USER_EXECUTION_LIMIT
        ]
        eligible.append(col(model.user_id).not_in(saturated))
    return or_(*eligible)


def _reserve_publication(
    session: Session,
    row: AnalysisOutbox | WorkflowOutbox,
    resource_id: UUID,
    queued_at: datetime,
    now: datetime,
    *,
    workflow: bool = False,
    analysis: bool = False,
) -> Publication:
    row.attempts += 1
    row.claim_token = uuid4()
    row.claim_until = now + timedelta(seconds=PUBLISH_LEASE)
    row.next_attempt_at = row.claim_until
    claim = Publication(
        resource_id, row.generation, row.claim_token, row.attempts, queued_at, workflow, analysis
    )
    session.commit()
    return claim


def _workflow_candidate(session: Session, now: datetime, active: Occupancy) -> tuple[UUID, datetime] | None:
    from app.workflow_models import WorkflowJob, WorkflowOutbox

    candidate = session.exec(
        select(WorkflowOutbox.job_id, WorkflowOutbox.next_attempt_at)
        .join(WorkflowJob, col(WorkflowJob.id) == col(WorkflowOutbox.job_id))
        .where(
            col(WorkflowJob.status) == "queued",
            col(WorkflowJob.execution_owner).is_(None),
            col(WorkflowJob.generation) == col(WorkflowOutbox.generation),
            col(WorkflowOutbox.next_attempt_at) <= now,
            _capacity_filters(WorkflowJob, now, active),
        )
        .order_by(col(WorkflowOutbox.next_attempt_at), col(WorkflowOutbox.job_id))
        .limit(1)
    ).first()
    return (candidate[0], candidate[1]) if candidate is not None else None


def _claim_workflow_publication(session: Session, job_id: UUID, now: datetime) -> Publication | None:
    from app.workflow_models import WorkflowJob, WorkflowOutbox

    job = session.get(WorkflowJob, job_id, with_for_update={"skip_locked": True})
    if job is None or job.status != "queued" or job.execution_owner is not None:
        return None
    row = session.get(WorkflowOutbox, job_id, with_for_update={"skip_locked": True})
    if row is None or row.generation != job.generation or row.next_attempt_at > now:
        return None
    if job.queued_at is None:
        raise RuntimeError("Workflow job lost its admission record")
    if job.execution_started_at is None and job.queued_at + MAX_QUEUE_WAIT <= now:
        job.status = "failed"
        job.finished_at = now
        job.failure_code = "queue_wait_expired"
        session.commit()
        return None
    return _reserve_publication(
        session, row, job_id, job.queued_at, now, workflow=True, analysis=job.phase in {"analysis", "report", "extract"}
    )


def claim_publication() -> Publication | None:
    with Session(engine) as session:
        now = database_now(session)
        active = occupancy(session)
        candidate = session.exec(
            select(AnalysisOutbox.task_id, AnalysisOutbox.next_attempt_at)
            .join(AnalysisTask, col(AnalysisTask.id) == col(AnalysisOutbox.task_id))
            .where(
                col(AnalysisTask.status) == "running",
                col(AnalysisTask.execution_owner).is_(None),
                col(AnalysisTask.queue_generation) == col(AnalysisOutbox.generation),
                col(AnalysisOutbox.next_attempt_at) <= now,
                _capacity_filters(AnalysisTask, now, active),
            )
            .order_by(col(AnalysisOutbox.next_attempt_at), col(AnalysisOutbox.task_id))
            .limit(1)
        ).first()
        if settings.WORKFLOWS_ENABLED:
            workflow = _workflow_candidate(session, now, active)
            if workflow is not None and (
                candidate is None or (workflow[1], workflow[0]) < (candidate[1], candidate[0])
            ):
                return _claim_workflow_publication(session, workflow[0], now)
        if candidate is None:
            return None
        task_id = candidate[0]
        # The selector is a scheduling hint. Claim under task -> outbox locks;
        # a Worker makes the final admission decision under the execution gate.
        task = session.get(AnalysisTask, task_id, with_for_update={"skip_locked": True})
        if task is None or task.status != "running" or task.execution_owner is not None:
            return None
        row = session.get(
            AnalysisOutbox, task_id, with_for_update={"skip_locked": True}
        )
        if (
            row is None
            or row.generation != task.queue_generation
            or row.next_attempt_at > now
        ):
            return None
        if task.queued_at is None:
            raise RuntimeError("Queued task lost its admission record")
        if task.execution_started_at is None and task.queued_at + MAX_QUEUE_WAIT <= now:
            task.status = "failed"
            task.finished_at = now
            task.error_message = "Analysis queue wait expired"
            task.failure_stage = "dispatch"
            task.failure_code = "queue_wait_expired"
            session.commit()
            return None
        return _reserve_publication(session, row, task.id, task.queued_at, now)


def confirm_publication(claim: Publication, *, sent: bool) -> None:
    with Session(engine) as session:
        if claim.workflow:
            from app.workflow_models import WorkflowOutbox

            row = session.get(WorkflowOutbox, claim.task_id, with_for_update=True)
        else:
            row = session.get(AnalysisOutbox, claim.task_id, with_for_update=True)
        if row is None or (row.claim_token, row.generation) != (
            claim.token,
            claim.generation,
        ):
            return
        now = database_now(session)
        if sent:
            row.published_at = now
        delay = REPUBLISH_AFTER if sent else min(2 ** min(claim.attempt, 5), 30)
        row.next_attempt_at = now + timedelta(seconds=delay)
        row.claim_token = row.claim_until = None
        session.commit()


def publish_next(app: Celery, progress: ProgressStore | None = None) -> bool:
    claim = claim_publication()
    if claim is None:
        return False
    if not claim.workflow:
        # Settling an old publication reservation does not require sending a delivery.
        return retire_queued_task((claim.task_id, claim.generation))
    # Connection checkout and Redis publication happen after the SQL commit.
    sent = False
    try:
        publish_workflow(app, claim.task_id, claim.generation, analysis=claim.analysis)
        sent = True
    except Exception as error:
        exception_event(
            logger,
            "workflow_publish_retry",
            error,
            task_id=claim.task_id,
            generation=claim.generation,
        )
    confirm_publication(claim, sent=sent)
    if sent:
        event(
            logger,
            "workflow_published",
            task_id=claim.task_id,
            generation=claim.generation,
            attempt=claim.attempt,
        )
        if progress is not None:
            try:
                queued(progress, claim.task_id, claim.generation, claim.queued_at)
            except Exception as error:
                exception_event(
                    logger,
                    "progress_queue_projection_unavailable",
                    error,
                    task_id=claim.task_id,
                )
    return True


def recover_expired() -> bool:
    with Session(engine) as session:
        now = database_now(session)
        task = session.exec(
            select(AnalysisTask)
            .where(
                col(AnalysisTask.status) == "running",
                col(AnalysisTask.queue_generation) > 0,
                col(AnalysisTask.execution_owner).is_not(None),
                col(AnalysisTask.lease_expires_at) <= now,
            )
            .order_by(col(AnalysisTask.lease_expires_at))
            .limit(1)
            .with_for_update(skip_locked=True)
        ).first()
        if task is None:
            return False
        row = session.get(AnalysisOutbox, task.id, with_for_update=True)
        if row is None or task.queue_generation >= MAX_GENERATIONS:
            task.status = "failed"
            task.finished_at = now
            task.failure_stage = "recovery"
            task.failure_code = "worker_attempts_exhausted"
            task.error_message = "Analysis could not recover its execution"
            tracking = task.remote_execution
            if tracking and (
                tracking.get("phase") == "remote_submission"
                or tracking.get("status") in {"pending", "running"}
            ):
                task.remote_execution = tracking | {"status": "reconcile_unconfirmed"}
        else:
            task.queue_generation += 1
            row.generation = task.queue_generation
            row.next_attempt_at = now
            row.claim_token = row.claim_until = row.published_at = None
            row.attempts = 0
        task.execution_owner = task.lease_expires_at = None
        session.commit()
        event(
            logger,
            "analysis_lease_recovered",
            task_id=task.id,
            generation=task.queue_generation,
            status=task.status,
        )
        return True


def recover_expired_workflow() -> bool:
    if not settings.WORKFLOWS_ENABLED:
        return False

    from app.workflow_models import WorkflowJob, WorkflowOutbox

    with Session(engine) as session:
        now = database_now(session)
        job = session.exec(
            select(WorkflowJob)
            .where(
                col(WorkflowJob.status).in_(("running", "cancel_requested")),
                or_(
                    col(WorkflowJob.execution_owner).is_not(None),
                    col(WorkflowJob.status) == "cancel_requested",
                ),
                col(WorkflowJob.lease_expires_at) <= now,
            )
            .order_by(col(WorkflowJob.lease_expires_at))
            .limit(1)
            .with_for_update(skip_locked=True)
        ).first()
        if job is None:
            return False
        row = session.get(WorkflowOutbox, job.id, with_for_update=True)
        if job.status == "cancel_requested":
            if job.remote_capacity_held or job.gateway_run_id is not None:
                job.status = "failed"
                job.failure_code = "remote_cancel_unconfirmed"
            else:
                job.status = "cancelled"
            job.finished_at = now
        elif row is None or job.generation >= MAX_GENERATIONS:
            job.status = "failed"
            job.finished_at = now
            job.failure_code = "worker_attempts_exhausted"
        else:
            job.status = "queued"
            job.generation += 1
            row.generation = job.generation
            row.next_attempt_at = now
            row.claim_token = row.claim_until = row.published_at = None
            row.attempts = 0
        # Keep the remote identifiers and physical reservation for reconciliation.
        job.execution_owner = job.lease_expires_at = None
        session.commit()
        event(
            logger,
            "workflow_lease_recovered",
            task_id=job.id,
            generation=job.generation,
            status=job.status,
        )
        return True


def purge_terminal() -> None:
    with Session(engine) as session:
        cutoff = database_now(session) - timedelta(days=30)
        rows = session.exec(
            select(AnalysisOutbox)
            .join(AnalysisTask, col(AnalysisTask.id) == col(AnalysisOutbox.task_id))
            .where(col(AnalysisTask.finished_at) < cutoff)
            .limit(100)
            .with_for_update(skip_locked=True)
        ).all()
        for row in rows:
            session.delete(row)
        if settings.WORKFLOWS_ENABLED:
            from app.workflow_models import WorkflowJob, WorkflowOutbox

            completion = session.exec(
                select(WorkflowOutbox)
                .join(WorkflowJob, col(WorkflowJob.id) == col(WorkflowOutbox.job_id))
                .where(col(WorkflowJob.finished_at) < cutoff)
                .limit(100)
                .with_for_update(skip_locked=True)
            ).all()
            for publication in completion:
                session.delete(publication)
        session.commit()


def serve(stop: Event) -> None:
    from contextlib import ExitStack
    from time import monotonic

    from app.core.redis import create_sync_client

    configure_logging()
    cleanup_at = 0.0
    with ExitStack() as resources:
        app = resources.enter_context(create_celery(settings))
        agent = make_agent(persist_remote)
        if isinstance(agent, DeerFlowAnalysisAgent):
            capacity = resources.enter_context(ThreadPoolExecutor(max_workers=1))
            resources.callback(stop.set)
            capacity.submit(reconcile_remote_capacity, agent, stop)
        progress = None
        if settings.PROGRESS_STREAM_ENABLED:
            redis = resources.enter_context(create_sync_client(settings))
            progress = ProgressStore(redis, settings)
        while not stop.is_set():
            try:
                if monotonic() >= cleanup_at:
                    purge_terminal()
                    cleanup_at = monotonic() + 60
                analysis_recovered = retire_queued_task() or recover_expired()
                workflow_recovered = recover_expired_workflow()
                if publish_next(app, progress) or analysis_recovered or workflow_recovered:
                    continue
            except Exception as error:
                exception_event(logger, "analysis_outbox_unavailable", error)
            stop.wait(0.5)


if __name__ == "__main__":
    import signal

    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    serve(stop)
