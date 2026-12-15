from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.agents.mock import MockAgent
from app.core.config import settings
from app.main import app
from app.models import AnalysisTask, Dataset, User, get_datetime_utc
from app.services import task_runner
from app.services.dataset_csv import inspect_csv
from app.services.dataset_storage import LocalDatasetStorage
from app.services.task_runner import INTERRUPTED, OUTPUT_TOO_LARGE, TaskRunner


def test_openapi_exposes_task_operations(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    assert paths["/api/v1/tasks"]["post"]["responses"]["201"]
    assert paths["/api/v1/tasks/{task_id}/run"]["post"]["responses"]["202"]
    assert paths["/api/v1/tasks/{task_id}/report"]["get"]["responses"]["200"][
        "content"
    ]["text/markdown"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/tasks"),
        ("PATCH", f"/api/v1/tasks/{uuid4()}"),
    ],
)
def test_absent_bearer_is_rejected_before_reading_invalid_body(
    client: TestClient, method: str, path: str
) -> None:
    response = client.request(
        method, path, content=b"{", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.fixture
def running_task(
    db: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AnalysisTask:
    dataset_root = tmp_path / "datasets"
    monkeypatch.setattr(settings, "DATASET_STORAGE_ROOT", dataset_root)
    monkeypatch.setattr(settings, "REPORT_STORAGE_ROOT", tmp_path / "reports")
    owner = User(
        email=f"task-lifecycle-{uuid4().hex}@example.com", hashed_password="unused"
    )
    db.add(owner)
    db.flush()
    dataset_id = uuid4()
    path = LocalDatasetStorage(dataset_root).dataset(owner.id, dataset_id)
    path.live.parent.mkdir(parents=True)
    path.live.write_bytes(b"a,b\n1,2\n4,5\n")
    row = Dataset(
        id=dataset_id,
        user_id=owner.id,
        file_name="data.csv",
        file_path=path.key,
        file_size=path.live.stat().st_size,
        file_metadata=inspect_csv(path.live).model_dump(),
    )
    db.add(row)
    db.flush()
    task = AnalysisTask(
        dataset_id=row.id,
        user_id=owner.id,
        title="Summary",
        instruction="Describe",
        analysis_type="summary",
        status="running",
        started_at=get_datetime_utc(),
    )
    db.add(task)
    db.commit()
    return task


def test_startup_recovers_running_task_before_serving(
    db: Session, running_task: AnalysisTask, caplog: pytest.LogCaptureFixture
) -> None:
    uid, dataset_id = running_task.id, running_task.dataset_id
    with TestClient(app) as ready:
        assert ready.get("/api/v1/utils/health-check/").status_code == 200
        db.expire_all()
        stored = db.get(AnalysisTask, uid)
        assert stored is not None
        assert stored.status == "failed"
        assert stored.error_message == INTERRUPTED
        assert stored.finished_at is not None
        assert any(
            "event=task_recovered" in line
            and f"task_id={uid}" in line
            and f"dataset_id={dataset_id}" in line
            for line in caplog.text.splitlines()
        )


@pytest.mark.parametrize("setting", ["RESULT_MAX_BYTES", "REPORT_MAX_BYTES"])
def test_output_limit_leaves_failed_task_without_report(
    db: Session,
    running_task: AnalysisTask,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
) -> None:
    task_id = running_task.id
    monkeypatch.setattr(task_runner, setting, 1)
    runner = TaskRunner(MockAgent(), 1)
    assert runner.reserve()
    runner.run(task_id)
    assert runner.reserve()
    runner.release()
    db.refresh(running_task)
    assert (
        running_task.status == "failed"
        and running_task.error_message == OUTPUT_TOO_LARGE
    )
    assert not list(settings.REPORT_STORAGE_ROOT.rglob("*.md"))
