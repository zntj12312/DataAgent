"""Project a WorkflowJob into the existing Redis and SSE protocol."""

import logging
from collections.abc import AsyncIterator
from uuid import UUID

from redis.exceptions import RedisError
from sqlmodel import Session, col, select

from app.core.config import settings
from app.core.db import engine
from app.core.observability import exception_event
from app.core.redis import create_sync_client
from app.services.progress_producer import as_utc
from app.services.progress_sse import ProgressStateReader
from app.services.progress_store import Event, ProgressStore
from app.services.task_progress import Frame, ProgressTask
from app.workflow_models import WorkflowJob

logger = logging.getLogger(__name__)


def progress_job(row: WorkflowJob) -> ProgressTask:
    public_status = "running" if row.status == "queued" else row.status
    return ProgressTask(
        row.id,
        public_status,
        row.failure_code,
        row.execution_started_at,
        finished_at=row.finished_at,
        failure_code=row.failure_code,
        queue_generation=row.generation,
        queued_at=row.queued_at,
        execution_owner=row.execution_owner,
        lease_expires_at=row.lease_expires_at,
    )


def read_job_progress(job_id: UUID, user_id: UUID) -> ProgressTask | None:
    with Session(engine) as session:
        job = session.exec(
            select(WorkflowJob).where(
                col(WorkflowJob.id) == job_id, col(WorkflowJob.user_id) == user_id
            )
        ).one_or_none()
        return progress_job(job) if job else None


workflow_reader = ProgressStateReader(read_job_progress)


def publish_progress(job: WorkflowJob, stage: str) -> None:
    if not settings.PROGRESS_STREAM_ENABLED:
        return
    at = job.finished_at or job.execution_started_at or job.queued_at
    try:
        with create_sync_client(settings) as redis:
            ProgressStore(redis, settings).append(
                Event(
                    task_id=job.id,
                    generation=job.generation,
                    source_seq=0,
                    stage=stage,
                    at=as_utc(at),
                )
            )
    except RedisError as error:
        exception_event(logger, "workflow_progress_unavailable", error, task_id=job.id)


async def snapshot_only(task: ProgressTask) -> AsyncIterator[bytes]:
    yield Frame("snapshot", task.snapshot()).sse(task.task_id)
