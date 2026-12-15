"""Admit analysis executions under one InnoDB lock shared by all workers."""

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from threading import Event
from time import monotonic
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import and_, or_
from sqlmodel import Session, col, select

from app.agents.deerflow import DeerFlowAnalysisAgent, RemoteAnalysisError
from app.core.config import settings
from app.core.db import database_now, engine
from app.core.observability import event, exception_event
from app.models import AnalysisOutbox, AnalysisQueueGate, AnalysisTask
from app.services.execution_lease import ExecutionLease
from app.services.task_progress import TERMINAL, gateway_progress, task_progress

logger = logging.getLogger(__name__)
EXECUTION_GATE = 2
DEFER_SECONDS = 2
REMOTE_TERMINAL = {"success", "error", "timeout", "interrupted", "validated"}


class CapacityClaim(Protocol):
    @property
    def user_id(self) -> UUID: ...

    @property
    def remote_capacity_held(self) -> bool: ...


@dataclass(frozen=True)
class Occupancy:
    total: int
    by_user: dict[UUID, int]

    def allows(self, task: CapacityClaim) -> bool:
        # A recovery generation can resume the same reservation, even at capacity.
        return task.remote_capacity_held or (
            self.total < settings.ANALYSIS_EXECUTION_LIMIT
            and self.by_user.get(task.user_id, 0)
            < settings.ANALYSIS_USER_EXECUTION_LIMIT
        )


def occupancy(session: Session) -> Occupancy:
    counts = Counter(
        session.exec(
            select(AnalysisTask.user_id).where(
                or_(
                    col(AnalysisTask.remote_capacity_held).is_(True),
                    and_(
                        col(AnalysisTask.status) == "running",
                        col(AnalysisTask.queue_generation) > 0,
                        col(AnalysisTask.execution_owner).is_not(None),
                    ),
                )
            )
        ).all()
    )
    if settings.WORKFLOWS_ENABLED:
        from app.workflow_models import WorkflowJob

        counts.update(
            session.exec(
                select(WorkflowJob.user_id).where(
                    or_(
                        col(WorkflowJob.remote_capacity_held).is_(True),
                        and_(
                            col(WorkflowJob.status).in_(("running", "cancel_requested")),
                            col(WorkflowJob.execution_owner).is_not(None),
                        ),
                    )
                )
            ).all()
        )
    return Occupancy(counts.total(), dict(counts))


def claim_execution(task_id: UUID, generation: int) -> ExecutionLease | None:
    with Session(engine) as session:
        if session.get(AnalysisQueueGate, EXECUTION_GATE, with_for_update=True) is None:
            raise RuntimeError("Analysis execution gate is missing")
        row = session.get(AnalysisTask, task_id, with_for_update=True)
        if (
            row is None
            or row.status != "running"
            or row.queue_generation != generation
            or row.execution_owner is not None
        ):
            return None
        now = database_now(session)
        active = occupancy(session)
        if not active.allows(row):
            publication = session.get(AnalysisOutbox, task_id, with_for_update=True)
            if publication is not None and publication.generation == generation:
                publication.claim_token = publication.claim_until = None
                publication.next_attempt_at = now + timedelta(seconds=DEFER_SECONDS)
                session.commit()
            event(
                logger,
                "analysis_capacity_deferred",
                task_id=task_id,
                generation=generation,
                global_occupied=active.total,
                user_occupied=active.by_user.get(row.user_id, 0),
            )
            return None

        owner = uuid4()
        row.execution_owner = owner
        row.execution_started_at = row.execution_started_at or now
        row.lease_expires_at = now + timedelta(seconds=settings.ANALYSIS_LEASE_SECONDS)
        session.commit()
        return ExecutionLease(task_id, generation, owner)


def reconcile_remote_capacity(agent: DeerFlowAnalysisAgent, stop: Event) -> None:
    while not stop.wait(1):
        try:
            release_finished(agent, stop)
            if settings.WORKFLOWS_ENABLED:
                from app.services.workflow_runner import reconcile_released_capacity

                reconcile_released_capacity(stop)
        except Exception as error:
            exception_event(logger, "analysis_remote_capacity_unavailable", error)


def release_finished(agent: DeerFlowAnalysisAgent, stop: Event) -> None:
    """Give capacity back only after the owning Gateway reports sandbox teardown."""
    with Session(engine) as session:
        rows = session.exec(
            select(AnalysisTask)
            .where(
                col(AnalysisTask.remote_capacity_held).is_(True),
                col(AnalysisTask.status).in_(TERMINAL),
            )
            .order_by(col(AnalysisTask.finished_at))
            .limit(16)
        ).all()
        candidates = [
            (task_progress(row), row.user_id, row.remote_execution) for row in rows
        ]

    for task, owner, snapshot in candidates:
        if stop.is_set():
            return
        tracking = task.tracking
        if tracking is None or tracking.run_id is None:
            continue
        report = gateway_progress(agent, task, owner, 0)
        usage = report.metrics.sandbox if report is not None else None
        if (
            usage is None
            or not usage.acquired
            or (usage.released or 0) < usage.acquired
        ):
            continue
        # A teardown receipt alone does not certify that the remote run is terminal.
        if tracking.status not in REMOTE_TERMINAL:
            try:
                with agent.client() as client:
                    record = agent.request(
                        client,
                        "GET",
                        f"/api/threads/{tracking.thread_id}/runs/{tracking.run_id}",
                        monotonic() + 1.5,
                        headers=agent.headers(owner),
                    )
                agent.update(tracking, record)
            except RemoteAnalysisError, KeyError, TypeError, ValueError:
                continue
            if tracking.status not in REMOTE_TERMINAL:
                continue
        with Session(engine) as session:
            row = session.get(AnalysisTask, task.task_id, with_for_update=True)
            if (
                row is None
                or row.status not in TERMINAL
                or not row.remote_capacity_held
                or row.queue_generation != task.queue_generation
                or row.remote_execution != snapshot
            ):
                continue
            row.remote_capacity_held = False
            session.commit()
        event(
            logger,
            "analysis_remote_capacity_released",
            task_id=task.task_id,
            generation=task.queue_generation,
            run_id=tracking.run_id,
        )
