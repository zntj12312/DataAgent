"""MySQL execution ownership and renewable fencing tokens."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Event, Thread
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import func, update
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col

from app.core.config import settings
from app.core.db import database_now, engine
from app.core.observability import exception_event
from app.models import AnalysisTask

if TYPE_CHECKING:
    from app.workflow_models import WorkflowJob

logger = logging.getLogger(__name__)


class LeaseLost(Exception):
    """An old execution no longer owns business side effects."""


@dataclass(frozen=True)
class ExecutionLease:
    task_id: UUID
    generation: int
    owner: UUID

    def matches(self, row: AnalysisTask | None, now: datetime) -> bool:
        return (
            row is not None
            and row.status == "running"
            and row.queue_generation == self.generation
            and row.execution_owner == self.owner
            and row.lease_expires_at is not None
            and row.lease_expires_at > now
        )

    def lock(self, session: Session) -> AnalysisTask:
        row = session.get(AnalysisTask, self.task_id, with_for_update=True)
        if row is None or not self.matches(row, database_now(session)):
            raise LeaseLost()
        return row

    def guard(self):
        return (
            col(AnalysisTask.queue_generation) == self.generation,
            col(AnalysisTask.execution_owner) == self.owner,
            col(AnalysisTask.lease_expires_at) > func.utc_timestamp(6),
        )


    def renewal_statement(self, deadline: datetime):
        return (
            update(AnalysisTask)
            .where(
                col(AnalysisTask.id) == self.task_id,
                col(AnalysisTask.status) == "running",
                *self.guard(),
            )
            .values(lease_expires_at=deadline)
        )


@dataclass(frozen=True)
class WorkflowLease:
    job_id: UUID
    generation: int
    owner: UUID

    def matches(self, row: WorkflowJob | None, now: datetime) -> bool:
        return (
            row is not None
            and row.status == "running"
            and row.generation == self.generation
            and row.execution_owner == self.owner
            and row.lease_expires_at is not None
            and row.lease_expires_at > now
        )

    def lock(self, session: Session) -> WorkflowJob:
        from app.workflow_models import WorkflowJob

        row = session.get(WorkflowJob, self.job_id, with_for_update=True)
        if row is None or not self.matches(row, database_now(session)):
            raise LeaseLost()
        return row

    def renewal_statement(self, deadline: datetime):
        from app.workflow_models import WorkflowJob

        return (
            update(WorkflowJob)
            .where(
                col(WorkflowJob.id) == self.job_id,
                col(WorkflowJob.status).in_(("running", "cancel_requested")),
                col(WorkflowJob.generation) == self.generation,
                col(WorkflowJob.execution_owner) == self.owner,
                col(WorkflowJob.lease_expires_at) > func.utc_timestamp(6),
            )
            .values(lease_expires_at=deadline)
        )


@contextmanager
def renewing(lease: ExecutionLease | WorkflowLease):
    stop = Event()
    resource_id = lease.job_id if isinstance(lease, WorkflowLease) else lease.task_id

    def heartbeat() -> None:
        while not stop.wait(settings.ANALYSIS_LEASE_SECONDS / 3):
            try:
                with Session(engine) as session:
                    deadline = database_now(session) + timedelta(
                        seconds=settings.ANALYSIS_LEASE_SECONDS
                    )
                    updated = session.exec(lease.renewal_statement(deadline))
                    session.commit()
                    if not updated.rowcount:
                        return
            except SQLAlchemyError as error:
                exception_event(
                    logger,
                    "analysis_lease_renewal_failed",
                    error,
                    task_id=resource_id,
                )

    thread = Thread(target=heartbeat, name="analysis-lease", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1)
