"""Historical fixed-analysis task retirement and deletion compensation."""

import logging
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select

from app.agents.deerflow import ACTIVE
from app.core.db import database_now, engine
from app.core.observability import event, exception_event
from app.models import AnalysisTask
from app.services.report_storage import task_files

logger = logging.getLogger(__name__)
RETIRED = "Fixed analysis tasks are retired. Start a document workflow to analyze data."
RETIREMENT_CODE = "legacy_analysis_retired"


def unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="Analysis service is unavailable")


def retired() -> HTTPException:
    return HTTPException(410, detail=RETIRED)


def retire_queued_task(delivery: tuple[UUID, int] | None = None) -> bool:
    """Retire one unclaimed or expired legacy delivery while preserving live leases."""
    with Session(engine) as session:
        now = database_now(session)
        query = select(AnalysisTask).where(
            col(AnalysisTask.status) == "running",
            col(AnalysisTask.queue_generation) > 0,
            or_(
                col(AnalysisTask.execution_owner).is_(None),
                col(AnalysisTask.lease_expires_at) <= now,
            ),
        )
        if delivery is not None:
            task_id, generation = delivery
            query = query.where(
                col(AnalysisTask.id) == task_id,
                col(AnalysisTask.queue_generation) == generation,
            )
        task = session.exec(
            query.order_by(col(AnalysisTask.queue_generation), col(AnalysisTask.id))
            .limit(1)
            .with_for_update(skip_locked=True)
        ).first()
        if task is None:
            return False

        task.status = "failed"
        task.finished_at = now
        task.error_message = RETIRED
        task.failure_stage = "recovery"
        task.failure_code = RETIREMENT_CODE
        task.execution_owner = task.lease_expires_at = None
        tracking = task.remote_execution
        if tracking and (
            tracking.get("phase") == "remote_submission"
            or tracking.get("status") in ACTIVE
        ):
            task.remote_execution = tracking | {"status": "reconcile_unconfirmed"}
        task_id, generation = task.id, task.queue_generation
        session.commit()
    event(logger, "analysis_retired", task_id=task_id, generation=generation)
    return True


def retry_report_cleanup(owner_id: UUID, task_id: UUID) -> None:
    try:
        for file in task_files(owner_id, task_id):
            file.finish_delete()
    except OSError as error:
        exception_event(logger, "report_delete_retry_failed", error, task_id=task_id)


def delete_task(session: Session, task: AnalysisTask) -> None:
    if task.status == "running":
        raise HTTPException(status_code=409, detail="Running tasks cannot be deleted")
    if task.remote_capacity_held:
        raise HTTPException(
            status_code=409, detail="Remote execution cleanup is unconfirmed"
        )
    task_id = task.id
    staged = []
    try:
        files = task_files(task.user_id, task_id)
        session.delete(task)
        session.flush()
        for file in files:
            file.stage_delete()
            staged.append(file)
    except (OSError, SQLAlchemyError) as error:
        exception_event(logger, "task_delete_stage_failed", error, task_id=task_id)
        session.rollback()
        for file in reversed(staged):
            try:
                file.restore_delete()
            except OSError as restore_error:
                exception_event(
                    logger,
                    "report_delete_restore_failed",
                    restore_error,
                    task_id=task_id,
                )
        raise unavailable() from None

    try:
        session.commit()
    except SQLAlchemyError as error:
        exception_event(logger, "task_delete_commit_failed", error, task_id=task_id)
        try:
            session.rollback()
            if session.get(AnalysisTask, task_id, with_for_update=True) is not None:
                for file in reversed(staged):
                    file.restore_delete()
                event(logger, "report_delete_compensated", task_id=task_id)
                raise unavailable()
        except (OSError, SQLAlchemyError) as lookup_error:
            exception_event(
                logger, "task_delete_outcome_unknown", lookup_error, task_id=task_id
            )
            raise unavailable() from None

    try:
        for file in staged:
            file.finish_delete()
    except OSError as error:
        exception_event(logger, "report_delete_cleanup_failed", error, task_id=task_id)
        raise unavailable() from None
    event(logger, "task_deleted", task_id=task_id)
