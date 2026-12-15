"""Check that workflow deliveries use the existing Celery transport."""

import os
from pathlib import Path
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import httpx
import pytest
from app.core import task_queue

from tests_redis.r3_support import API, owner, stack, task


def test_workflow_and_analysis_share_queue_and_message_contract() -> None:
    client = Mock()
    key = uuid4()

    task_queue.publish_workflow(client, key, 2)
    client.send_task.assert_called_once_with(
        "dataagent.workflow.execute",
        args=(str(key), 2),
        queue=task_queue.QUEUE,
        retry=False,
        ignore_result=True,
    )


def test_analysis_publication_extends_only_the_execution_envelope(monkeypatch) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from app.core.config import settings
    from app.services import outbox
    from app.services.analysis_admission import analysis_resources

    monkeypatch.setattr(settings, "P3_MODEL_BUDGET", 192)
    monkeypatch.setattr(settings, "P3_EXECUTION_BUDGET", None)
    monkeypatch.setattr(settings, "P3_SUBMISSION_BUDGET", None)
    monkeypatch.setattr(settings, "P3_METRICS_PER_BATCH", 96)
    budget = analysis_resources(64)
    assert budget["executions"] == 63
    assert budget["submissions"] == 63 * 96 + 64
    now = datetime.now(UTC)
    job = SimpleNamespace(
        phase="analysis", status="queued", queued_at=now, generation=2,
        execution_owner=None, execution_started_at=None,
    )
    session = Mock()
    session.get.side_effect = [job, SimpleNamespace(generation=2, attempts=0, next_attempt_at=now)]
    key = uuid4()
    claim = outbox._claim_workflow_publication(session, key, now)
    session.commit.assert_called_once()
    assert claim is not None and claim.analysis
    monkeypatch.setattr(outbox, "claim_publication", lambda: claim)
    monkeypatch.setattr(outbox, "confirm_publication", Mock())
    client = Mock()
    assert outbox.publish_next(client)
    options = client.send_task.call_args.kwargs
    assert options["args"] == (str(key), 2)
    assert budget["seconds"] <= 600 < options["soft_time_limit"] < options["time_limit"]
    assert options["time_limit"] < 690 < task_queue.VISIBILITY_TIMEOUT


def test_workflow_capacity_counts_active_jobs_with_analysis(monkeypatch) -> None:
    from types import SimpleNamespace

    from app.services import execution_capacity

    first = uuid4()
    second = uuid4()
    session = Mock()
    session.exec.side_effect = [
        Mock(**{"all.return_value": [first]}),
        Mock(**{"all.return_value": [second]}),
    ]
    monkeypatch.setattr(
        execution_capacity,
        "settings",
        SimpleNamespace(
            WORKFLOWS_ENABLED=True,
            ANALYSIS_EXECUTION_LIMIT=2,
            ANALYSIS_USER_EXECUTION_LIMIT=1,
        ),
    )
    occupied = execution_capacity.occupancy(session)

    assert occupied.total == 2
    assert occupied.by_user == {first: 1, second: 1}
    assert not occupied.allows(
        SimpleNamespace(user_id=first, remote_capacity_held=False)
    )
    assert not occupied.allows(
        SimpleNamespace(user_id=uuid4(), remote_capacity_held=False)
    )
    assert occupied.allows(SimpleNamespace(user_id=first, remote_capacity_held=True))


def test_workflow_lease_fences_old_generation_and_expired_owner() -> None:
    from datetime import UTC, datetime, timedelta

    from app.services.execution_lease import WorkflowLease
    from app.workflow_models import WorkflowJob

    now = datetime.now(UTC)
    owner = uuid4()
    job = WorkflowJob(
        user_id=uuid4(),
        workflow_id=uuid4(),
        context_revision=1,
        phase="extract",
        status="running",
        generation=2,
        execution_owner=owner,
        lease_expires_at=now + timedelta(seconds=10),
    )
    assert not WorkflowLease(job.id, 1, owner).matches(job, now)
    assert not WorkflowLease(job.id, 2, uuid4()).matches(job, now)
    assert not WorkflowLease(job.id, 2, owner).matches(job, now + timedelta(seconds=10))
    assert WorkflowLease(job.id, 2, owner).matches(job, now)


def test_cancelled_status_requires_remote_confirmation(monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from app.services import outbox

    now = datetime.now(UTC)
    job = SimpleNamespace(
        id=uuid4(),
        status="cancel_requested",
        generation=1,
        execution_owner=uuid4(),
        lease_expires_at=now - timedelta(seconds=1),
        gateway_run_id=uuid4(),
        remote_capacity_held=True,
    )
    session = Mock()
    session.exec.return_value.first.return_value = job
    session.get.return_value = None
    connection = MagicMock()
    connection.__enter__.return_value = session
    monkeypatch.setattr(outbox, "Session", Mock(return_value=connection))
    monkeypatch.setattr(outbox, "database_now", Mock(return_value=now))
    monkeypatch.setattr(outbox, "settings", SimpleNamespace(WORKFLOWS_ENABLED=True))

    assert outbox.recover_expired_workflow()
    assert job.status == "failed"
    assert job.failure_code == "remote_cancel_unconfirmed"
    assert job.remote_capacity_held
    assert job.gateway_run_id is not None


QUEUE_DIAGNOSTIC = """
import sys
import traceback

source = sys.argv.pop(1)
try:
    exec(compile(source, "p1_queue_fixture", "exec"))
except Exception as error:
    location = next(
        (frame.lineno for frame in traceback.extract_tb(error.__traceback__)
         if frame.filename == "p1_queue_fixture"),
        0,
    )
    print(f"P1 queue fixture failed at line {location} with {type(error).__name__}")
"""


QUEUE_SMOKE = """
from datetime import timedelta
from sys import argv
from uuid import UUID, uuid4

from app.core.config import settings
from app.core.db import database_now, engine
from app.core.task_queue import create_celery
from app.services.execution_capacity import claim_execution, occupancy
from app.services.execution_lease import LeaseLost
from app.services.outbox import publish_next, recover_expired_workflow
from app.services.workflow_queue import check_workflow_admission, claim_workflow_execution
from app.workflow_models import WorkflowContextRevision, WorkflowJob, WorkflowOutbox, WorkflowRun
from sqlmodel import Session

first, second, analysis = map(UUID, argv[1:])
assert settings.WORKFLOWS_ENABLED
assert claim_execution(analysis, 1)

def submit(owner):
    with Session(engine) as session:
        check_workflow_admission(session)
        now = database_now(session)
        workflow = WorkflowRun(user_id=owner, request_key=uuid4().hex, request_hash="1" * 64, goal="P1 fixture")
        session.add(workflow)
        session.flush()
        session.add(WorkflowContextRevision(
            user_id=owner, workflow_id=workflow.id, revision=1, phase="extract", context_json={},
        ))
        session.flush()
        job = WorkflowJob(
            user_id=owner, workflow_id=workflow.id, context_revision=1, phase="extract", queued_at=now,
        )
        session.add(job)
        session.flush()
        session.add(WorkflowOutbox(job_id=job.id, user_id=owner, generation=1, next_attempt_at=now))
        job_id = job.id
        session.commit()
        return job_id

blocked = submit(first)
ready = submit(second)
assert claim_workflow_execution(blocked, 1) is None
with create_celery(settings) as celery:
    assert publish_next(celery)
with Session(engine) as session:
    assert session.get(WorkflowOutbox, ready).published_at is not None
    assert session.get(WorkflowOutbox, blocked).published_at is None

lease = claim_workflow_execution(ready, 1)
assert lease is not None
assert claim_workflow_execution(ready, 1) is None
old_thread, old_run = uuid4(), uuid4()
with Session(engine) as session:
    assert occupancy(session).total == 2
    job = lease.lock(session)
    job.gateway_thread_id = old_thread
    job.gateway_run_id = old_run
    job.remote_capacity_held = True
    job.lease_expires_at = database_now(session) - timedelta(seconds=1)
    session.commit()

assert recover_expired_workflow()
assert claim_workflow_execution(ready, 1) is None
with Session(engine) as session:
    job = session.get(WorkflowJob, ready)
    assert job.generation == 2 and job.status == "queued"
    assert job.gateway_thread_id == old_thread and job.gateway_run_id == old_run
    assert job.remote_capacity_held
    assert session.get(WorkflowOutbox, ready).generation == 2
    assert occupancy(session).total == 2
    try:
        lease.lock(session)
    except LeaseLost:
        pass
    else:
        raise AssertionError("stale lease committed after recovery")

with create_celery(settings) as celery:
    assert publish_next(celery)
assert claim_workflow_execution(ready, 2) is not None
print("P1 combined capacity, outbox delivery, remote identifiers and generation fencing")
"""


@pytest.mark.skipif(
    os.getenv("P11_DOCKER_TESTS") != "1",
    reason="Opt in to a disposable MySQL/Redis stack.",
)
def test_real_workflow_outbox_and_expired_lease_share_analysis_resources(
    tmp_path: Path,
) -> None:
    with (
        stack(
            tmp_path,
            extra_env={
                "ANALYSIS_EXECUTION_LIMIT": "2",
                "ANALYSIS_USER_EXECUTION_LIMIT": "1",
                "WORKFLOWS_ENABLED": "true",
            },
            production_queue=True,
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=12) as client,
    ):
        first, second = owner(client), owner(client)
        ordinary = task(client, first)
        response = client.post(f"{API}/tasks/{ordinary}/run", headers=first.headers)
        assert response.status_code == 202, response.text
        report = live.compose(
            "run",
            "--rm",
            "--no-deps",
            "--entrypoint",
            "python",
            "publisher",
            "-c",
            QUEUE_DIAGNOSTIC,
            QUEUE_SMOKE,
            str(first.id),
            str(second.id),
            str(ordinary),
        )
        assert report.endswith("generation fencing"), report
        assert (
            live.observer.llen(live.deployment.config.broker_prefix + "analysis") == 2
        )


def test_workflow_capacity_receipt_requires_terminal_run_and_complete_teardown(
    monkeypatch,
) -> None:
    from app.services import workflow_gateway

    thread, run = uuid4(), uuid4()
    gateway = object.__new__(workflow_gateway.P1Gateway)
    gateway.thread_id = thread
    gateway.thread = f"/threads/{thread}"
    request = Mock()
    monkeypatch.setattr(gateway, "request", request)
    monkeypatch.setattr(workflow_gateway, "sleep", lambda _: None)
    reply = {"status": "success", "run_id": str(run), "thread_id": str(thread)}

    assert not gateway.confirm_terminal_release(reply | {"status": "running"}, run)
    assert not gateway.confirm_terminal_release(reply | {"status": ""}, run)
    with pytest.raises(workflow_gateway.GatewayFailure, match="gateway_run_mismatch"):
        gateway.confirm_terminal_release(reply | {"run_id": str(uuid4())}, run)
    request.assert_not_called()

    request.return_value = {"metrics": {"sandbox": {"acquired": 2, "released": 1}}}
    with pytest.raises(
        workflow_gateway.GatewayFailure, match="gateway_cleanup_unconfirmed"
    ):
        gateway.confirm_terminal_release(reply, run)
    assert request.call_count == 8

    request.return_value = {"metrics": {"sandbox": {"acquired": 2, "released": 2}}}
    assert gateway.confirm_terminal_release(reply, run)
