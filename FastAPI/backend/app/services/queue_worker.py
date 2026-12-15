"""The Celery workflow consumer and retired fixed-analysis delivery handler."""

import logging
from os import getpid
from socket import gethostname
from uuid import UUID

from celery.signals import worker_init, worker_process_init
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.db import engine
from app.core.observability import event
from app.core.redis import create_sync_client, redis_status
from app.core.task_queue import TASK, WORKFLOW_TASK, create_celery
from app.services.execution_lease import renewing
from app.services.tasks import retire_queued_task

logger = logging.getLogger(__name__)
app = create_celery(settings, worker_slots=settings.ANALYSIS_WORKER_SLOTS)


@worker_init.connect
def keep_analysis_task(**_kwargs: object) -> None:
    app.finalize()
    allowed = {TASK, WORKFLOW_TASK} if settings.WORKFLOWS_ENABLED else {TASK}
    for name in tuple(app.tasks):
        if name not in allowed:
            app.tasks.unregister(name)


@worker_process_init.connect
def reset_worker_connections(**_kwargs: object) -> None:
    # Kombu owns the broker connection in the parent. The child has its own SQL pool.
    engine.dispose(close=False)
    config = settings.model_copy(
        update={"REDIS_CONNECT_TIMEOUT": 0.5, "REDIS_READ_TIMEOUT": 1.0}
    )
    try:
        with create_sync_client(config, broker=True) as broker:
            broker.ping()
    except RedisError as error:
        event(
            logger,
            "analysis_worker_broker_probe",
            level=logging.WARNING,
            reason=redis_status(error),
        )


@app.task(name=TASK)
def execute_analysis(raw_task_id: str, generation: int) -> None:
    task_id = UUID(raw_task_id)
    if type(generation) is not int or generation < 1:
        raise ValueError("Invalid analysis delivery generation")
    # Keep the wire task registered so deliveries left by a previous release are acknowledged.
    retire_queued_task((task_id, generation))


@app.task(name=WORKFLOW_TASK)
def execute_workflow(raw_job_id: str, generation: int) -> None:
    if not settings.WORKFLOWS_ENABLED:
        return
    job_id = UUID(raw_job_id)
    if type(generation) is not int or generation < 1:
        raise ValueError("Invalid workflow delivery generation")

    from app.services.workflow_queue import claim_workflow_execution
    from app.services.workflow_runner import run_workflow_job

    lease = claim_workflow_execution(job_id, generation)
    if lease is None:
        event(logger, "workflow_message_skipped", task_id=job_id, generation=generation)
        return
    event(
        logger,
        "workflow_claimed",
        task_id=job_id,
        generation=generation,
        execution_owner=lease.owner,
        worker_node=gethostname(),
        worker_pid=getpid(),
    )
    with renewing(lease):
        run_workflow_job(lease)
