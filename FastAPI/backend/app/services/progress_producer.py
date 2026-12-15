"""Collect the committed business state and existing Gateway projection once per task."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Event as ThreadEvent
from threading import Thread
from uuid import UUID

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from app.core.config import settings
from app.core.db import database_now, engine
from app.core.observability import event, exception_event
from app.core.redis import create_sync_client
from app.models import AnalysisTask
from app.services.execution_lease import ExecutionLease
from app.services.progress_store import Event, ProgressStore
from app.services.task_progress import (
    STAGES,
    TERMINAL,
    ProgressTask,
    gateway_progress,
    project_frames,
    task_progress,
)

logger = logging.getLogger(__name__)
COLLECT_SECONDS = 0.7


def queued(store: ProgressStore, task_id: UUID, generation: int, at: datetime) -> None:
    store.append(
        Event(
            task_id=task_id,
            generation=generation,
            source_seq=0,
            stage="task_queued",
            at=as_utc(at),
        )
    )


def as_utc(at: datetime) -> datetime:
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def read_owned(lease: ExecutionLease) -> tuple[ProgressTask, UUID] | None:
    event(logger, "progress_mysql_read", task_id=lease.task_id)
    with Session(engine) as session:
        row = session.get(AnalysisTask, lease.task_id)
        if row is None:
            return None
        if not lease.matches(row, database_now(session)) and not (
            row.status in TERMINAL
            and row.queue_generation == lease.generation
            and row.execution_owner == lease.owner
        ):
            return None
        return task_progress(row), row.user_id


def collect(store: ProgressStore, lease: ExecutionLease, agent: object) -> bool:
    match = read_owned(lease)
    if match is None:
        return True
    task, owner = match
    keys = {"task_id": lease.task_id, "generation": lease.generation}
    if task.queued_at:
        queued(store, lease.task_id, lease.generation, task.queued_at)
    if task.execution_started_at:
        store.append(
            Event.model_validate(
                keys
                | {
                    "source_seq": 0,
                    "stage": "task_started",
                    "at": as_utc(task.execution_started_at),
                }
            )
        )
    tail = store.tail(lease.task_id)
    if tail is None or tail.generation > lease.generation:
        return tail is not None
    after = tail.source_seq if tail and tail.generation == lease.generation else 0
    upstream = None
    has_run = bool(task.tracking and task.tracking.run_id)
    if has_run:
        upstream = gateway_progress(agent, task, owner, after + 1)
        event(
            logger,
            "progress_gateway_collected",
            task_id=lease.task_id,
            generation=lease.generation,
            status="ok" if upstream is not None else "unavailable",
        )
        # No SQL lock is held during the Gateway read. The final Redis write can
        # still race with expiry, so consumers also filter by MySQL generation.
        checked = read_owned(lease)
        if checked is None:
            return True
        task, _ = checked
    if upstream is not None:
        for item in sorted(upstream.events, key=lambda item: item.seq):
            if item.stage in STAGES and item.seq > after:
                outcome = store.append(
                    Event.model_validate(
                        keys | {"source_seq": item.seq} | item.public()
                    ),
                    expected_flow=tail.flow,
                )
                if outcome in {"stale", "reset", "full"}:
                    return outcome == "stale"
    if (has_run and upstream is None) or (upstream and upstream.gap):
        store.append(
            Event.model_validate(
                keys
                | {
                    "source_seq": 0,
                    "stage": "agent_events_unavailable",
                    "at": datetime.now(UTC),
                }
            ),
            expected_flow=tail.flow,
        )

    # The existing projection defines the business stage vocabulary. Only the
    # Worker holding the committed terminal generation may append terminal progress.
    for frame in project_frames(task, None, 1):
        store.append(
            Event.model_validate(
                keys
                | {
                    "source_seq": 0,
                    "stage": frame.data["stage"],
                    "at": as_utc(datetime.fromisoformat(str(frame.data["at"]))),
                }
            ),
            expected_flow=tail.flow,
        )
    return task.status in TERMINAL


@contextmanager
def collecting(lease: ExecutionLease, agent: object) -> Iterator[None]:
    if not settings.PROGRESS_STREAM_ENABLED:
        yield
        return
    stop = ThreadEvent()

    def project() -> None:
        config = settings.model_copy(
            update={
                "REDIS_CONNECT_TIMEOUT": min(settings.REDIS_CONNECT_TIMEOUT, 1.0),
                "REDIS_READ_TIMEOUT": min(settings.REDIS_READ_TIMEOUT, 1.0),
            }
        )
        with create_sync_client(config) as redis:
            store = ProgressStore(redis, config)
            while True:
                final = stop.is_set()
                try:
                    if collect(store, lease, agent):
                        return
                except (RedisError, SQLAlchemyError, ValueError, KeyError) as error:
                    exception_event(
                        logger,
                        "progress_collection_unavailable",
                        error,
                        task_id=lease.task_id,
                    )
                if final:
                    return
                stop.wait(COLLECT_SECONDS)

    thread = Thread(target=project, daemon=True, name="analysis-progress")
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=4)
