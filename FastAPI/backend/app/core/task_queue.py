"""The single analysis queue and its Redis transport policy."""

from urllib.parse import quote
from uuid import UUID

from celery import Celery
from kombu import Exchange, Queue

from app.core.redis_config import RedisSettings

QUEUE = "analysis"
TASK = "dataagent.analysis.execute"
WORKFLOW_TASK = "dataagent.workflow.execute"
WORKER_SOFT_TIMEOUT = 105
WORKER_HARD_TIMEOUT = 120
# The P3 adapter can run for 600s. Leave time for remote cleanup and
# persistence before Celery interrupts a worker. All deliveries share a broker.
ANALYSIS_SOFT_TIMEOUT = 630
ANALYSIS_HARD_TIMEOUT = 660
VISIBILITY_TIMEOUT = ANALYSIS_HARD_TIMEOUT + 120


def create_celery(config: RedisSettings, *, worker_slots: int = 1) -> Celery:
    password = config.REDIS_BROKER_PASSWORD
    if not config.REDIS_ENABLED or password is None:
        raise ValueError("A dedicated Redis broker credential is required")
    username = quote(config.REDIS_BROKER_USERNAME, safe="")
    secret = quote(password.get_secret_value(), safe="")
    broker = f"redis://{username}:{secret}@{config.REDIS_HOST}:{config.REDIS_PORT}/{config.REDIS_BROKER_DB}"
    app = Celery("dataagent", broker=broker)
    app.conf.update(
        task_queues=(Queue(QUEUE, Exchange(QUEUE, type="direct"), routing_key=QUEUE),),
        task_default_queue=QUEUE,
        task_default_exchange=QUEUE,
        task_default_routing_key=QUEUE,
        task_create_missing_queues=False,
        task_serializer="json",
        accept_content=("json",),
        task_ignore_result=True,
        task_store_errors_even_if_ignored=False,
        task_acks_late=True,
        task_acks_on_failure=True,
        task_acks_on_timeout=True,
        task_reject_on_worker_lost=True,
        task_soft_time_limit=WORKER_SOFT_TIMEOUT,
        task_time_limit=WORKER_HARD_TIMEOUT,
        task_publish_retry=False,
        worker_pool="prefork",
        worker_concurrency=worker_slots,
        worker_prefetch_multiplier=1,
        worker_enable_remote_control=False,
        worker_send_task_events=False,
        task_send_sent_event=False,
        broker_connection_retry_on_startup=True,
        broker_connection_max_retries=10,
        broker_pool_limit=2,
        broker_transport_options={
            "global_keyprefix": config.broker_prefix,
            "visibility_timeout": VISIBILITY_TIMEOUT,
            "priority_steps": [0],
            "socket_connect_timeout": config.REDIS_CONNECT_TIMEOUT,
            "socket_timeout": max(3.0, config.REDIS_READ_TIMEOUT),
            "retry_on_timeout": False,
        },
    )
    return app


def _publish(
    app: Celery, name: str, resource_id: UUID, generation: int, *, analysis: bool = False
) -> None:
    options = (
        {"soft_time_limit": ANALYSIS_SOFT_TIMEOUT, "time_limit": ANALYSIS_HARD_TIMEOUT}
        if analysis
        else {}
    )
    app.send_task(
        name,
        args=(str(resource_id), generation),
        queue=QUEUE,
        retry=False,
        ignore_result=True,
        **options,
    )


def publish_analysis(app: Celery, task_id: UUID, generation: int) -> None:
    _publish(app, TASK, task_id, generation)


def publish_workflow(
    app: Celery, job_id: UUID, generation: int, *, analysis: bool = False
) -> None:
    _publish(app, WORKFLOW_TASK, job_id, generation, analysis=analysis)
