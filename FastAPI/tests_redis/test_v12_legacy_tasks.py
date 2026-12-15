"""The v1.2 API can read legacy analysis without scheduling fixed tools."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from app.api.deps import get_db
from app.api.routes.tasks import router
from app.core.config import settings
from app.core.security import create_access_token
from app.core.task_queue import QUEUE, WORKFLOW_TASK
from app.models import AnalysisOutbox, AnalysisResult, AnalysisTask, Dataset, User
from app.services import outbox, tasks
from app.services.execution_lease import ExecutionLease
from app.services.report_storage import report_file
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

NOW = datetime(2026, 12, 12, tzinfo=UTC)


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.connect() as connection:
        sqlite = connection.connection.driver_connection
        sqlite.create_collation("utf8mb4_0900_bin", lambda a, b: (a > b) - (a < b))
        sqlite.create_collation("utf8mb4_0900_as_ci", lambda a, b: (a > b) - (a < b))
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    SQLModel.metadata.create_all(
        engine,
        tables=[
            model.__table__
            for model in (AnalysisOutbox, AnalysisResult, AnalysisTask, Dataset, User)
        ],
    )
    for module in (outbox, tasks):
        monkeypatch.setattr(module, "engine", engine)
        monkeypatch.setattr(module, "database_now", lambda _session: NOW)
    monkeypatch.setattr(settings, "WORKFLOWS_ENABLED", False)
    yield engine
    engine.dispose()


def owner_and_dataset(db: Engine) -> tuple[UUID, UUID]:
    with Session(db, expire_on_commit=False) as session:
        owner = User(email=f"{uuid4()}@example.test", hashed_password="unused")
        dataset = Dataset(
            user_id=owner.id,
            file_name="historical.csv",
            file_path=f"{owner.id}/history.csv",
            file_size=8,
            file_metadata={},
        )
        session.add(owner)
        session.flush()
        session.add(dataset)
        session.commit()
        return owner.id, dataset.id


def legacy_task(owner: UUID, dataset: UUID, **state: object) -> AnalysisTask:
    return AnalysisTask(
        user_id=owner,
        dataset_id=dataset,
        title="Historical summary",
        instruction="Summarize the CSV",
        analysis_type="summary",
        **state,
    )


def headers(owner: UUID) -> dict[str, str]:
    token = create_access_token(owner, timedelta(minutes=5))
    return {"Authorization": f"Bearer {token}"}


def test_retired_writes_and_owner_scoped_history(
    db: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "REPORT_STORAGE_ROOT", tmp_path)
    owner, dataset = owner_and_dataset(db)
    another, _ = owner_and_dataset(db)
    task = legacy_task(owner, dataset, status="succeeded", finished_at=NOW)
    task_id = task.id
    report = report_file(owner, task_id).live
    report.parent.mkdir()
    content = b"# Historical analysis\n"
    report.write_bytes(content)
    with Session(db) as session:
        session.add(task)
        session.flush()
        session.add(
            AnalysisResult(
                task_id=task_id,
                summary="Completed before retirement",
                report_path=str(report),
                result_data={
                    "analysis_type": "summary",
                    "row_count": 1,
                    "column_count": 1,
                    "numeric_column_count": 1,
                    "columns": [],
                    "anomaly_count": None,
                    "anomaly_details_truncated": False,
                    "warnings": [],
                    "limitations": [],
                    "artifacts": [
                        {
                            "name": "report.md",
                            "size": len(content),
                            "sha256": sha256(content).hexdigest(),
                        }
                    ],
                },
            )
        )
        session.commit()

    def session_override() -> Iterator[Session]:
        with Session(db) as session:
            yield session

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = session_override
    app.state.task_runner = SimpleNamespace(agent=None)
    endpoint = f"/tasks/{task_id}"
    with TestClient(app) as client:
        for method, path, body in (
            ("POST", "/tasks", {"dataset_id": str(dataset)}),
            ("PATCH", endpoint, {"title": "Changed"}),
            ("POST", f"{endpoint}/run", None),
        ):
            assert client.request(method, path, json=body).status_code == 401
            response = client.request(method, path, headers=headers(owner), json=body)
            assert (response.status_code, response.json()) == (
                410,
                {"detail": tasks.RETIRED},
            )
            if path != "/tasks":
                assert (
                    client.request(
                        method, path, headers=headers(another), json=body
                    ).status_code
                    == 404
                )

        owner_headers = headers(owner)
        assert client.get("/tasks", headers=owner_headers).json()["total"] == 1
        assert client.get("/tasks", headers=headers(another)).json()["total"] == 0
        assert (
            client.get(endpoint, headers=owner_headers).json()["title"]
            == "Historical summary"
        )
        assert (
            client.get(f"{endpoint}/result", headers=owner_headers).json()["summary"]
            == "Completed before retirement"
        )
        assert (
            client.get(f"{endpoint}/diagnostics", headers=owner_headers).json()[
                "status"
            ]
            == "succeeded"
        )
        assert (
            '"stage": "task_succeeded"'
            in client.get(f"{endpoint}/events", headers=owner_headers).text
        )
        for resource in ("report", "artifacts/report.md"):
            assert (
                client.get(f"{endpoint}/{resource}", headers=owner_headers).content
                == content
            )
            assert (
                client.get(
                    f"{endpoint}/{resource}", headers=headers(another)
                ).status_code
                == 404
            )

        assert client.delete(endpoint, headers=headers(another)).status_code == 404
        assert client.delete(endpoint, headers=owner_headers).status_code == 204
        assert not report.exists()


def test_old_outbox_and_broker_deliveries_do_not_start_analysis(
    db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(
        settings, "REDIS_BROKER_PASSWORD", SecretStr("offline-broker-placeholder-only")
    )
    from app.services.queue_worker import execute_analysis

    owner, dataset = owner_and_dataset(db)
    queued = legacy_task(
        owner, dataset, status="running", queue_generation=1, queued_at=NOW
    )
    expired = legacy_task(
        owner,
        dataset,
        status="running",
        queue_generation=2,
        execution_owner=uuid4(),
        started_at=NOW - timedelta(minutes=5),
        lease_expires_at=NOW - timedelta(seconds=1),
        remote_execution={"status": "running", "phase": "execution"},
        remote_capacity_held=True,
    )
    active_owner = uuid4()
    live = legacy_task(
        owner,
        dataset,
        status="running",
        queue_generation=1,
        execution_owner=active_owner,
        lease_expires_at=NOW + timedelta(seconds=1),
    )
    draft = legacy_task(owner, dataset)
    active_lease = ExecutionLease(live.id, live.queue_generation, active_owner)
    with Session(db, expire_on_commit=False) as session:
        session.add_all([queued, expired, live, draft])
        session.flush()
        session.add(
            AnalysisOutbox(task_id=queued.id, generation=1, next_attempt_at=NOW)
        )
        session.commit()
        with pytest.raises(HTTPException) as failure:
            outbox.admit(session, draft)
        assert failure.value.status_code == 410

    monkeypatch.setattr(settings, "ANALYSIS_EXECUTION_LIMIT", 10)
    monkeypatch.setattr(settings, "ANALYSIS_USER_EXECUTION_LIMIT", 10)
    assert outbox.publish_next(SimpleNamespace())

    execute_analysis.run(str(expired.id), 1)
    execute_analysis.run(str(live.id), 1)
    with Session(db) as session:
        assert session.get(AnalysisTask, expired.id).status == "running"
        assert active_lease.matches(session.get(AnalysisTask, live.id), NOW)

    execute_analysis.run(str(expired.id), 2)
    execute_analysis.run(str(expired.id), 2)
    assert not tasks.retire_queued_task()

    with Session(db) as session:
        rows = {row.id: row for row in session.exec(select(AnalysisTask))}
    for task_id in (queued.id, expired.id):
        row = rows[task_id]
        assert (row.status, row.failure_code) == ("failed", tasks.RETIREMENT_CODE)
        assert row.finished_at == NOW
        assert row.execution_owner is row.lease_expires_at is None
    assert rows[expired.id].remote_capacity_held
    assert rows[expired.id].remote_execution["status"] == "reconcile_unconfirmed"
    assert rows[draft.id].status == "pending"
    assert active_lease.matches(rows[live.id], NOW)


def test_workflow_publication_still_reaches_the_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claim = outbox.Publication(uuid4(), 1, uuid4(), 1, NOW, workflow=True)
    send_task = Mock()
    confirm = Mock()
    monkeypatch.setattr(outbox, "claim_publication", lambda: claim)
    monkeypatch.setattr(outbox, "confirm_publication", confirm)

    assert outbox.publish_next(SimpleNamespace(send_task=send_task))

    send_task.assert_called_once_with(
        WORKFLOW_TASK,
        args=(str(claim.task_id), claim.generation),
        queue=QUEUE,
        retry=False,
        ignore_result=True,
    )
    confirm.assert_called_once_with(claim, sent=True)
