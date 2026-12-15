"""Acceptance-only worker using the frozen Adapter and business file paths."""

import os
from pathlib import Path
from time import sleep
from uuid import UUID

from app.agents.deerflow import DeerFlowAnalysisAgent
from app.core.config import settings
from app.core.db import engine
from app.core.task_queue import TASK, create_celery
from app.models import AnalysisTask, get_datetime_utc
from app.services.task_runner import TaskRunner, persist_remote
from sqlmodel import Session

app = create_celery(settings)


@app.task(name=TASK)
def transport_probe(task_id: str, generation: int) -> None:
    assert generation == 1
    business_id = UUID(task_id)
    with Session(engine) as session:
        task = session.get(AnalysisTask, business_id, with_for_update=True)
        assert task is not None and task.status == "pending"
        task.status = "running"
        task.started_at = get_datetime_utc()
        owner = task.user_id
        session.commit()
    assert os.getuid() == 10001
    token = settings.DEERFLOW_INTERNAL_TOKEN
    assert token is not None
    adapter = DeerFlowAnalysisAgent(
        settings.DEERFLOW_ENDPOINT, token.get_secret_value(), 75, persist_remote
    )
    with adapter.client() as client:
        resource = f"/api/threads/{task_id}"
        assert client.get(resource).status_code in (401, 403)
        headers = adapter.headers(owner)
        headers.pop("X-CSRF-Token")
        denied = client.post(
            "/api/threads", headers=headers, json={"thread_id": task_id}
        )
        assert denied.status_code in (401, 403)
    # Leave a window for the observer to see the pre-ACK visibility record.
    sleep(0.8)
    runner = TaskRunner(adapter, 1)
    assert runner.reserve()
    runner.run(business_id)
    assert Path(settings.REPORT_STORAGE_ROOT).is_dir()
    print(f"R3 fixture prefork child pid={os.getpid()} uid={os.getuid()}", flush=True)
