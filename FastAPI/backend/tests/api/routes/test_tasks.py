import asyncio
import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier, Event
from time import monotonic, sleep
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select
from starlette.background import BackgroundTasks
from starlette.types import Message, Receive, Scope, Send

from app.agents.contracts import AnalysisAgent, AnalysisInput, AnalysisOutput
from app.api.deps import get_db
from app.core.config import settings
from app.core.db import engine
from app.main import app
from app.models import AnalysisResult, AnalysisTask
from app.services import task_runner
from app.services.dataset_storage import LocalDatasetStorage
from tests.api.routes.test_datasets import register, upload

TASKS = f"{settings.API_V1_STR}/tasks"
DATASETS = f"{settings.API_V1_STR}/datasets"
CSV = b"amount,remark\n1,NA\n2,ok\n3,\n4,ok\n100,ok\n"
PRIVATE_REASON = "C:/private/storage and SELECT private_data"
INSTRUCTION = "Summarize amounts and identify outliers"

type Owner = tuple[UUID, dict[str, str]]


@pytest.fixture(autouse=True)
def storage_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    datasets, reports = tmp_path / "datasets", tmp_path / "reports"
    monkeypatch.setattr(settings, "DATASET_STORAGE_ROOT", datasets)
    monkeypatch.setattr(settings, "REPORT_STORAGE_ROOT", reports)
    monkeypatch.setattr(settings, "ANALYSIS_MAX_CONCURRENT", 1)
    return datasets, reports


@pytest.fixture
def task_client() -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


@pytest.fixture
def owner(task_client: TestClient) -> Owner:
    return register(task_client)


def upload_dataset(client: TestClient, headers: dict[str, str]) -> str:
    response = upload(client, headers, CSV)
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def task_input(dataset_id: str) -> dict[str, str]:
    return {
        "dataset_id": dataset_id,
        "title": "Amount analysis",
        "instruction": INSTRUCTION,
    }


def create_task(
    client: TestClient, headers: dict[str, str], dataset_id: str, **fields: str
) -> dict[str, Any]:
    response = client.post(
        TASKS, json={**task_input(dataset_id), **fields}, headers=headers
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


def result_rows(task_id: str) -> list[AnalysisResult]:
    with Session(engine) as session:
        return list(
            session.exec(
                select(AnalysisResult).where(AnalysisResult.task_id == UUID(task_id))
            )
        )


def report_files(root: Path) -> list[Path]:
    return [file for file in root.rglob("*") if file.is_file()]


def assert_failure(client: TestClient, headers: dict[str, str], task_id: str) -> None:
    endpoint = f"{TASKS}/{task_id}"
    response = client.get(endpoint, headers=headers)
    assert response.status_code == 200, response.text
    task = response.json()
    assert task["status"] == "failed"
    assert task["started_at"] <= task["finished_at"]
    assert task["error_message"]
    assert "C:/private/storage" not in response.text
    assert "SELECT private_data" not in response.text
    for resource in ("result", "report"):
        assert client.get(f"{endpoint}/{resource}", headers=headers).status_code == 409
    assert (
        client.patch(endpoint, headers=headers, json={"title": "New"}).status_code
        == 409
    )
    assert client.post(f"{endpoint}/run", headers=headers).status_code == 409
    assert result_rows(task_id) == []


def test_create_read_update_delete_pending_task(
    task_client: TestClient, owner: Owner
) -> None:
    owner_id, headers = owner
    dataset_id = upload_dataset(task_client, headers)
    created = create_task(task_client, headers, dataset_id)
    assert set(created) == {
        "id",
        "dataset_id",
        "title",
        "instruction",
        "analysis_type",
        "status",
        "error_message",
        "created_at",
        "started_at",
        "finished_at",
    }
    assert {field: created[field] for field in task_input(dataset_id)} == task_input(
        dataset_id
    )
    assert created["analysis_type"] == "summary"
    assert created["status"] == "pending"
    assert created["created_at"]
    assert (
        created["error_message"]
        is created["started_at"]
        is created["finished_at"]
        is None
    )
    with Session(engine) as session:
        row = session.get(AnalysisTask, UUID(created["id"]))
        assert row is not None and row.user_id == owner_id

    endpoint = f"{TASKS}/{created['id']}"
    assert task_client.get(endpoint, headers=headers).json() == created
    for resource in ("result", "report"):
        assert (
            task_client.get(f"{endpoint}/{resource}", headers=headers).status_code
            == 409
        )
    other_dataset_id = upload_dataset(task_client, headers)
    forbidden_update = task_client.patch(
        endpoint, headers=headers, json={"dataset_id": other_dataset_id}
    )
    assert forbidden_update.status_code == 422
    assert task_client.get(endpoint, headers=headers).json() == created

    changes = {
        "title": "Outlier analysis",
        "instruction": "Inspect large amounts",
        "analysis_type": "anomaly_detection",
    }
    updated = task_client.patch(endpoint, headers=headers, json=changes)
    assert updated.status_code == 200, updated.text
    assert updated.json() == {**created, **changes}
    assert task_client.get(endpoint, headers=headers).json() == updated.json()
    assert (
        task_client.delete(f"{DATASETS}/{dataset_id}", headers=headers).status_code
        == 409
    )
    deleted = task_client.delete(endpoint, headers=headers)
    assert deleted.status_code == 204 and deleted.content == b""
    assert task_client.get(endpoint, headers=headers).status_code == 404
    assert (
        task_client.get(f"{DATASETS}/{dataset_id}/preview", headers=headers).status_code
        == 200
    )


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"dataset_id": "not-a-uuid"},
        {"title": ""},
        {"instruction": ""},
        {"analysis_type": "unsupported"},
    ],
)
def test_create_rejects_invalid_task_input(
    task_client: TestClient, owner: Owner, invalid_fields: dict[str, str]
) -> None:
    _, headers = owner
    dataset_id = upload_dataset(task_client, headers)
    response = task_client.post(
        TASKS, headers=headers, json={**task_input(dataset_id), **invalid_fields}
    )
    assert response.status_code == 422
    assert task_client.get(TASKS, headers=headers).json()["total"] == 0


def test_task_and_result_access_is_scoped_to_owner(
    task_client: TestClient, owner: Owner
) -> None:
    owner_id, headers = owner
    other_id, other_headers = register(task_client)
    dataset_id = upload_dataset(task_client, headers)
    other_dataset = upload_dataset(task_client, other_headers)
    created = create_task(task_client, headers, dataset_id)
    other_task = create_task(task_client, other_headers, other_dataset)
    endpoint = f"{TASKS}/{created['id']}"
    assert task_client.post(f"{endpoint}/run", headers=headers).status_code == 202
    for resource in ("result", "report"):
        assert (
            task_client.get(f"{endpoint}/{resource}", headers=headers).status_code
            == 200
        )

    foreign_dataset = task_client.post(
        TASKS, headers=other_headers, json=task_input(dataset_id)
    )
    missing_dataset = task_client.post(
        TASKS, headers=other_headers, json=task_input(str(uuid4()))
    )
    assert foreign_dataset.status_code == missing_dataset.status_code == 404
    assert foreign_dataset.json() == missing_dataset.json()
    supplied_owner = task_client.post(
        TASKS,
        headers=headers,
        json={**task_input(dataset_id), "user_id": str(other_id)},
    )
    assert supplied_owner.status_code == 422
    assert task_client.get(
        TASKS, headers=other_headers, params={"user_id": str(owner_id)}
    ).json()["data"] == [other_task]
    assert (
        task_client.get(
            TASKS, headers=other_headers, params={"dataset_id": dataset_id}
        ).json()["data"]
        == []
    )

    assert task_client.post(TASKS, json=task_input(dataset_id)).status_code == 401
    assert task_client.get(TASKS).status_code == 401
    missing_endpoint = f"{TASKS}/{uuid4()}"
    for method, suffix, body in (
        ("GET", "", None),
        ("PATCH", "", {"title": "Forbidden update"}),
        ("DELETE", "", None),
        ("POST", "/run", None),
        ("GET", "/result", None),
        ("GET", "/report", None),
    ):
        foreign = task_client.request(
            method, f"{endpoint}{suffix}", headers=other_headers, json=body
        )
        missing = task_client.request(
            method, f"{missing_endpoint}{suffix}", headers=headers, json=body
        )
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json() == missing.json()
        anonymous = task_client.request(method, f"{endpoint}{suffix}", json=body)
        assert anonymous.status_code == 401
    assert task_client.get(endpoint, headers=headers).json()["status"] == "succeeded"


def test_list_tasks_with_stable_pagination_and_combined_filters(
    task_client: TestClient, owner: Owner
) -> None:
    _, headers = owner
    dataset_id = upload_dataset(task_client, headers)
    other_dataset = upload_dataset(task_client, headers)
    pending = create_task(task_client, headers, dataset_id)
    succeeded = create_task(task_client, headers, dataset_id)
    other = create_task(task_client, headers, other_dataset)
    assert (
        task_client.post(f"{TASKS}/{succeeded['id']}/run", headers=headers).status_code
        == 202
    )
    ids = [UUID(task["id"]) for task in (pending, succeeded, other)]
    with Session(engine) as session:
        for row in session.exec(
            select(AnalysisTask).where(col(AnalysisTask.id).in_(ids))
        ):
            row.created_at = datetime(2026, 1, 1, tzinfo=UTC)
        session.commit()

    response = task_client.get(TASKS, headers=headers, params={"offset": 1, "limit": 1})
    assert response.status_code == 200
    page = response.json()
    assert {name: page[name] for name in ("total", "offset", "limit")} == {
        "total": 3,
        "offset": 1,
        "limit": 1,
    }
    assert [item["id"] for item in page["data"]] == [str(sorted(ids, reverse=True)[1])]
    assert task_client.get(TASKS, headers=headers).json()["limit"] == 20
    filtered = task_client.get(
        TASKS, headers=headers, params={"status": "pending", "dataset_id": dataset_id}
    ).json()
    assert filtered["total"] == 1
    assert [item["id"] for item in filtered["data"]] == [pending["id"]]
    filtered = task_client.get(
        TASKS, headers=headers, params={"status": "succeeded", "dataset_id": dataset_id}
    ).json()
    assert filtered["total"] == 1
    assert [item["id"] for item in filtered["data"]] == [succeeded["id"]]
    for params in (
        {"offset": -1},
        {"limit": 0},
        {"limit": 101},
        {"status": "unknown"},
        {"dataset_id": "bad-id"},
    ):
        assert task_client.get(TASKS, headers=headers, params=params).status_code == 422


def test_run_returns_202_while_agent_is_blocked_and_enforces_capacity(
    task_client: TestClient, owner: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, headers = owner
    dataset_id = upload_dataset(task_client, headers)
    first = create_task(task_client, headers, dataset_id)
    second = create_task(task_client, headers, dataset_id)
    first_url, second_url = f"{TASKS}/{first['id']}", f"{TASKS}/{second['id']}"
    entered, release = Event(), Event()
    agent = cast(AnalysisAgent, app.state.task_runner.agent)
    real_execute = agent.execute

    def wait_for_release(
        _agent: AnalysisAgent, analysis_input: AnalysisInput
    ) -> AnalysisOutput:
        entered.set()
        if not release.wait(timeout=20):
            raise RuntimeError("Test did not release the Agent")
        return real_execute(analysis_input)

    monkeypatch.setattr(type(agent), "execute", wait_for_release)
    request_sessions: list[Session] = []
    result_sessions: list[Session] = []

    def record_request_session() -> Iterator[Session]:
        with Session(engine) as session:
            request_sessions.append(session)
            yield session

    def record_result_session(session: Session, *_event_args: object) -> None:
        if any(isinstance(row, AnalysisResult) for row in session.new):
            result_sessions.append(session)

    monkeypatch.setitem(app.dependency_overrides, get_db, record_request_session)

    async def exercise() -> None:
        response_sent = asyncio.Event()
        messages: list[Message] = []

        async def observe_response(scope: Scope, receive: Receive, send: Send) -> None:
            async def capture(message: Message) -> None:
                messages.append(message)
                await send(message)
                if message["type"] == "http.response.body" and not message.get(
                    "more_body"
                ):
                    response_sent.set()

            await app(scope, receive, capture)

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=observe_response),
                base_url="http://test",
            ) as run_client,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            running_request = asyncio.create_task(
                run_client.post(f"{first_url}/run", headers=headers)
            )
            try:
                await asyncio.wait_for(response_sent.wait(), timeout=10)
                assert not running_request.done()
                assert messages[0]["status"] == 202
                assert json.loads(messages[1]["body"])["status"] == "running"
                assert await asyncio.to_thread(entered.wait, 5)

                duplicate, over_capacity = await asyncio.gather(
                    client.post(f"{first_url}/run", headers=headers),
                    client.post(f"{second_url}/run", headers=headers),
                )
                assert duplicate.status_code == 409
                assert over_capacity.status_code == 429
                assert over_capacity.headers["Retry-After"] == "1"
                assert (await client.get(second_url, headers=headers)).json() == second
                assert (await client.get(first_url, headers=headers)).json()[
                    "status"
                ] == "running"
                assert (
                    await client.patch(
                        first_url, headers=headers, json={"title": "Forbidden"}
                    )
                ).status_code == 409
                assert (
                    await client.delete(first_url, headers=headers)
                ).status_code == 409
                for resource in ("result", "report"):
                    assert (
                        await client.get(f"{first_url}/{resource}", headers=headers)
                    ).status_code == 409

                # MySQL grants this lock only if analysis holds no task row lock.
                with Session(engine) as session:
                    row = session.exec(
                        select(AnalysisTask)
                        .where(AnalysisTask.id == UUID(first["id"]))
                        .with_for_update(nowait=True)
                    ).one()
                    assert row.status == "running"
                    assert row.started_at is not None and row.finished_at is None
            finally:
                release.set()
                response = await asyncio.wait_for(running_request, timeout=10)

            assert response.status_code == 202
            assert (await client.get(first_url, headers=headers)).json()[
                "status"
            ] == "succeeded"
            assert (
                await client.post(f"{second_url}/run", headers=headers)
            ).status_code == 202
            assert (await client.get(second_url, headers=headers)).json()[
                "status"
            ] == "succeeded"

    event.listen(Session, "before_flush", record_result_session)
    try:
        asyncio.run(exercise())
    finally:
        event.remove(Session, "before_flush", record_result_session)
    assert request_sessions and result_sessions
    assert all(session not in request_sessions for session in result_sessions)
    assert len(result_rows(first["id"])) == 1
    assert len(result_rows(second["id"])) == 1


def test_completed_analysis_uses_staged_dataset_and_deletes_only_task_artifacts(
    task_client: TestClient, owner: Owner, storage_roots: tuple[Path, Path]
) -> None:
    owner_id, headers = owner
    datasets, reports = storage_roots
    dataset_id = upload_dataset(task_client, headers)
    dataset_file = LocalDatasetStorage(datasets).dataset(owner_id, UUID(dataset_id))
    dataset_file.stage_delete()
    assert dataset_file.tombstone.read_bytes() == CSV
    created = create_task(
        task_client, headers, dataset_id, analysis_type="anomaly_detection"
    )
    task_id = created["id"]
    endpoint = f"{TASKS}/{task_id}"
    accepted = task_client.post(f"{endpoint}/run", headers=headers)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["status"] == "running"
    finished = task_client.get(endpoint, headers=headers).json()
    assert finished["status"] == "succeeded"
    assert finished["started_at"] <= finished["finished_at"]
    assert finished["error_message"] is None
    assert task_client.post(f"{endpoint}/run", headers=headers).status_code == 409
    assert (
        task_client.patch(
            endpoint, headers=headers, json={"title": "Forbidden"}
        ).status_code
        == 409
    )

    response = task_client.get(f"{endpoint}/result", headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    assert set(result) == {"id", "task_id", "summary", "result_data", "created_at"}
    assert result["task_id"] == task_id and result["summary"]
    data = result["result_data"]
    assert (data["row_count"], data["column_count"], data["numeric_column_count"]) == (
        5,
        2,
        1,
    )
    amount, remark = data["columns"]
    assert amount["name"] == "amount" and amount["missing_count"] == 0
    assert remark["name"] == "remark" and remark["missing_count"] == 1
    assert remark["missing_ratio"] == pytest.approx(0.2)
    statistics = amount["statistics"]
    assert (
        statistics["valid_count"],
        statistics["minimum"],
        statistics["maximum"],
    ) == (5, 1, 100)
    assert (
        statistics["mean"],
        statistics["median"],
        statistics["q1"],
        statistics["q3"],
    ) == (22, 3, 2, 4)
    assert data["anomaly_count"] == 1 and not data["anomaly_details_truncated"]
    assert amount["anomalies"]["lower_bound"] == -1
    assert amount["anomalies"]["upper_bound"] == 7
    assert amount["anomalies"]["details"] == [{"row_number": 5, "value": 100}]
    assert data["limitations"]

    report = task_client.get(f"{endpoint}/report", headers=headers)
    assert report.status_code == 200, report.text
    assert report.headers["content-type"].startswith("text/markdown")
    assert (
        INSTRUCTION in report.text and "amount" in report.text and "100" in report.text
    )
    rows = result_rows(task_id)
    assert len(rows) == 1 and rows[0].result_data == data
    assert not Path(rows[0].report_path).is_absolute()
    assert rows[0].report_path == f"{owner_id}/{task_id}.md"
    assert report_files(reports) == [reports / rows[0].report_path]
    assert report_files(reports)[0].read_text(encoding="utf-8") == report.text
    assert str(reports) not in response.text and str(datasets) not in report.text

    assert task_client.delete(endpoint, headers=headers).status_code == 204
    assert result_rows(task_id) == []
    assert report_files(reports) == []
    for resource in ("result", "report"):
        assert (
            task_client.get(f"{endpoint}/{resource}", headers=headers).status_code
            == 404
        )
    assert dataset_file.tombstone.read_bytes() == CSV
    assert (
        task_client.get(f"{DATASETS}/{dataset_id}/preview", headers=headers).status_code
        == 200
    )


def test_failed_task_settles_after_database_writes_recover_without_restart(
    task_client: TestClient, owner: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, headers = owner
    dataset_id = upload_dataset(task_client, headers)
    task = create_task(task_client, headers, dataset_id)
    endpoint = f"{TASKS}/{task['id']}"
    outage = Event()
    outage.set()

    class InterruptedSession(Session):
        def commit(self) -> None:
            if outage.is_set():
                raise SQLAlchemyError(PRIVATE_REASON)
            super().commit()

    def fail(_agent: AnalysisAgent, _analysis_input: AnalysisInput) -> AnalysisOutput:
        raise RuntimeError(PRIVATE_REASON)

    agent = cast(AnalysisAgent, app.state.task_runner.agent)
    monkeypatch.setattr(type(agent), "execute", fail)
    monkeypatch.setattr(task_runner, "Session", InterruptedSession)
    assert task_client.post(f"{endpoint}/run", headers=headers).status_code == 202
    assert task_client.get(endpoint, headers=headers).json()["status"] == "running"
    outage.clear()
    deadline = monotonic() + 4
    while monotonic() < deadline:
        if task_client.get(endpoint, headers=headers).json()["status"] == "failed":
            break
        sleep(0.05)
    assert_failure(task_client, headers, task["id"])


def test_agent_failure_records_safe_status_and_releases_capacity(
    task_client: TestClient,
    owner: Owner,
    storage_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, headers = owner
    _, reports = storage_roots
    dataset_id = upload_dataset(task_client, headers)
    task = create_task(task_client, headers, dataset_id)
    agent = cast(AnalysisAgent, app.state.task_runner.agent)

    def fail(_agent: AnalysisAgent, _analysis_input: AnalysisInput) -> AnalysisOutput:
        raise RuntimeError(PRIVATE_REASON)

    with monkeypatch.context() as patch:
        patch.setattr(type(agent), "execute", fail)
        assert (
            task_client.post(f"{TASKS}/{task['id']}/run", headers=headers).status_code
            == 202
        )
    assert_failure(task_client, headers, task["id"])
    assert report_files(reports) == []
    next_task = create_task(task_client, headers, dataset_id)
    assert (
        task_client.post(f"{TASKS}/{next_task['id']}/run", headers=headers).status_code
        == 202
    )
    assert (
        task_client.get(f"{TASKS}/{next_task['id']}", headers=headers).json()["status"]
        == "succeeded"
    )
    assert (
        task_client.delete(f"{TASKS}/{task['id']}", headers=headers).status_code == 204
    )


def test_unwritable_report_storage_never_exposes_a_result(
    task_client: TestClient, owner: Owner, storage_roots: tuple[Path, Path]
) -> None:
    _, headers = owner
    _, reports = storage_roots
    dataset_id = upload_dataset(task_client, headers)
    task = create_task(task_client, headers, dataset_id)
    if reports.is_dir():
        reports.rmdir()
    reports.write_text("Existing non-directory file", encoding="utf-8")
    assert (
        task_client.post(f"{TASKS}/{task['id']}/run", headers=headers).status_code
        == 202
    )
    assert_failure(task_client, headers, task["id"])
    assert reports.read_text(encoding="utf-8") == "Existing non-directory file"


@pytest.mark.parametrize(
    "commit_reached_mysql", [False, True], ids=["rollback", "lost-reply"]
)
def test_result_commit_failure_reconciles_mysql_and_report(
    task_client: TestClient,
    owner: Owner,
    storage_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    commit_reached_mysql: bool,
) -> None:
    _, headers = owner
    _, reports = storage_roots
    dataset_id = upload_dataset(task_client, headers)
    task = create_task(task_client, headers, dataset_id)
    endpoint = f"{TASKS}/{task['id']}"
    real_commit = Session.commit
    failed_commits: list[Session] = []

    def remember_result(session: Session, *_event_args: object) -> None:
        if any(isinstance(row, AnalysisResult) for row in session.new):
            session.info["test_committing_result"] = True

    def interrupt_commit(session: Session) -> None:
        if any(
            isinstance(row, AnalysisResult) for row in session.new
        ) or session.info.pop("test_committing_result", False):
            failed_commits.append(session)
            if commit_reached_mysql:
                real_commit(session)
            raise SQLAlchemyError(PRIVATE_REASON)
        real_commit(session)

    event.listen(Session, "before_flush", remember_result)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Session, "commit", interrupt_commit)
            assert (
                task_client.post(f"{endpoint}/run", headers=headers).status_code == 202
            )
    finally:
        event.remove(Session, "before_flush", remember_result)
    assert len(failed_commits) == 1
    if commit_reached_mysql:
        assert (
            task_client.get(endpoint, headers=headers).json()["status"] == "succeeded"
        )
        assert task_client.get(f"{endpoint}/result", headers=headers).status_code == 200
        assert task_client.get(f"{endpoint}/report", headers=headers).status_code == 200
        assert len(result_rows(task["id"])) == len(report_files(reports)) == 1
    else:
        assert_failure(task_client, headers, task["id"])
        assert report_files(reports) == []


def test_only_one_simultaneous_start_wins_when_capacity_is_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ANALYSIS_MAX_CONCURRENT", 2)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        _, headers = register(client)
        dataset_id = upload_dataset(client, headers)
        task = create_task(client, headers, dataset_id)
        endpoint = f"{TASKS}/{task['id']}"
        ready = Barrier(2)

        def start() -> int:
            ready.wait(timeout=5)
            return int(client.post(f"{endpoint}/run", headers=headers).status_code)

        first = pool.submit(start)
        second = pool.submit(start)
        statuses = [first.result(timeout=15), second.result(timeout=15)]
        assert sorted(statuses) == [202, 409]
        assert client.get(endpoint, headers=headers).json()["status"] == "succeeded"
        assert len(result_rows(task["id"])) == 1


@pytest.mark.parametrize(
    "commit_reached_mysql", [False, True], ids=["rollback", "lost-reply"]
)
def test_start_commit_must_succeed_before_agent_executes(
    task_client: TestClient,
    owner: Owner,
    monkeypatch: pytest.MonkeyPatch,
    commit_reached_mysql: bool,
) -> None:
    _, headers = owner
    dataset_id = upload_dataset(task_client, headers)
    task = create_task(task_client, headers, dataset_id)
    endpoint = f"{TASKS}/{task['id']}"
    real_commit = Session.commit

    def interrupt_start(session: Session) -> None:
        starting = any(
            isinstance(row, AnalysisTask) and row.status == "running"
            for row in session.dirty
        )
        if starting:
            if commit_reached_mysql:
                real_commit(session)
            raise SQLAlchemyError(PRIVATE_REASON)
        real_commit(session)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", interrupt_start)
        accepted = task_client.post(f"{endpoint}/run", headers=headers)
    if not commit_reached_mysql:
        assert accepted.status_code == 503
        assert PRIVATE_REASON not in accepted.text
        assert task_client.get(endpoint, headers=headers).json() == task
        assert result_rows(task["id"]) == []
        accepted = task_client.post(f"{endpoint}/run", headers=headers)
    assert accepted.status_code == 202
    assert task_client.get(endpoint, headers=headers).json()["status"] == "succeeded"
    assert len(result_rows(task["id"])) == 1


def test_uncertain_start_with_failed_lookup_settles_only_that_attempt(
    task_client: TestClient, owner: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, headers = owner
    dataset_id = upload_dataset(task_client, headers)
    task = create_task(task_client, headers, dataset_id)
    endpoint = f"{TASKS}/{task['id']}"
    commit = Session.commit
    get = Session.get
    lost_reply = False

    def disconnect_start(session: Session) -> None:
        nonlocal lost_reply
        if any(
            isinstance(row, AnalysisTask) and row.status == "running"
            for row in session.dirty
        ):
            commit(session)
            lost_reply = True
            raise SQLAlchemyError("start acknowledgement lost")
        commit(session)

    def disconnect_first_confirmation(session: Session, entity, ident, **kwargs):
        nonlocal lost_reply
        if entity is AnalysisTask and lost_reply:
            lost_reply = False
            raise SQLAlchemyError("reconciliation lookup unavailable")
        return get(session, entity, ident, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", disconnect_start)
        patch.setattr(Session, "get", disconnect_first_confirmation)
        assert task_client.post(f"{endpoint}/run", headers=headers).status_code == 503
    assert_failure(task_client, headers, task["id"])
    next_task = create_task(task_client, headers, dataset_id)
    assert (
        task_client.post(f"{TASKS}/{next_task['id']}/run", headers=headers).status_code
        == 202
    )


def test_background_registration_failure_records_failure_and_releases_slot(
    task_client: TestClient, owner: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, headers = owner
    dataset_id = upload_dataset(task_client, headers)
    task = create_task(task_client, headers, dataset_id)

    def reject_enqueue(
        _background: BackgroundTasks, *_args: object, **_kwargs: object
    ) -> None:
        raise RuntimeError(PRIVATE_REASON)

    with monkeypatch.context() as patch:
        patch.setattr(BackgroundTasks, "add_task", reject_enqueue)
        rejected = task_client.post(f"{TASKS}/{task['id']}/run", headers=headers)
    assert rejected.status_code == 503
    assert PRIVATE_REASON not in rejected.text
    assert_failure(task_client, headers, task["id"])
    retry = create_task(task_client, headers, dataset_id)
    retry_url = f"{TASKS}/{retry['id']}"
    assert task_client.post(f"{retry_url}/run", headers=headers).status_code == 202
    assert task_client.get(retry_url, headers=headers).json()["status"] == "succeeded"


def test_failed_task_deletion_commit_restores_existing_result_and_report(
    task_client: TestClient,
    owner: Owner,
    storage_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, headers = owner
    _, reports = storage_roots
    dataset_id = upload_dataset(task_client, headers)
    task = create_task(task_client, headers, dataset_id)
    endpoint = f"{TASKS}/{task['id']}"
    assert task_client.post(f"{endpoint}/run", headers=headers).status_code == 202
    result = task_client.get(f"{endpoint}/result", headers=headers).json()
    report = task_client.get(f"{endpoint}/report", headers=headers).text
    paths = report_files(reports)
    assert len(paths) == 1

    def reject_commit(_session: Session) -> None:
        raise SQLAlchemyError(PRIVATE_REASON)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", reject_commit)
        failed = task_client.delete(endpoint, headers=headers)
    assert failed.status_code == 503
    assert PRIVATE_REASON not in failed.text
    assert task_client.get(f"{endpoint}/result", headers=headers).json() == result
    assert task_client.get(f"{endpoint}/report", headers=headers).text == report
    assert report_files(reports) == paths
    assert task_client.delete(endpoint, headers=headers).status_code == 204
    assert result_rows(task["id"]) == []
    assert report_files(reports) == []
