import logging
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sentry_sdk.types import Event
from sqlalchemy.exc import OperationalError

from app.api.deps import get_db
from app.core.config import settings
from app.core.observability import event, filter_sentry_event
from app.main import app
from tests.api.routes.test_datasets import register, upload

API = "/api/v1"
PRIVATE = "sensitive-password-JWT-SQL-path"


def test_only_safe_app_events_are_allowed_to_leave_for_sentry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log = logging.getLogger("app.test")
    event(log, "simulated_failure", level=logging.ERROR, subsystem="test")
    record = caplog.records[-1]
    payload: Event = {
        "event_id": "fixed",
        "request": {"query_string": PRIVATE, "headers": {"Authorization": PRIVATE}},
        "breadcrumbs": {"values": [{"message": PRIVATE}]},
        "logentry": {"message": record.getMessage()},
    }
    enriched = filter_sentry_event(payload, {"log_record": record})
    assert enriched is not None and "simulated_failure" in str(enriched)
    assert PRIVATE not in str(enriched)
    log.error("Unexpected error %s", PRIVATE)
    assert filter_sentry_event(payload, {"log_record": caplog.records[-1]}) is None
    assert filter_sentry_event(payload, {}) is None


def test_trace_ids_and_safe_route_logging(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    trace_id = str(uuid4())
    response = client.get(
        f"{API}/utils/health-check/?secret={PRIVATE}",
        headers={"X-Request-ID": trace_id},
    )
    assert response.status_code == 200 and response.json() is True
    assert response.headers["X-Request-ID"] == trace_id
    missing = client.get(f"/{PRIVATE}", headers={"X-Request-ID": PRIVATE})
    assert missing.status_code == 404
    assert UUID(missing.headers["X-Request-ID"]).version == 4
    assert f"request_id={trace_id}" in caplog.text
    assert "route=/api/v1/utils/health-check/" in caplog.text
    assert "status=200" in caplog.text and "elapsed_ms=" in caplog.text
    assert PRIVATE not in caplog.text


@pytest.mark.parametrize(
    ("failure", "status", "detail"),
    [
        (RuntimeError(PRIVATE), 500, "Internal server error"),
        (
            OperationalError("SELECT private", [PRIVATE], OSError(PRIVATE)),
            503,
            "Service is unavailable",
        ),
    ],
)
def test_infrastructure_errors_are_traced_without_exposing_details(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    status: int,
    detail: str,
) -> None:
    def unavailable() -> None:
        raise failure

    trace_id = str(uuid4())
    monkeypatch.setitem(app.dependency_overrides, get_db, unavailable)
    response = client.get(
        f"{API}/users/me",
        headers={
            "Authorization": f"Bearer {PRIVATE}",
            "X-Request-ID": trace_id,
            "Origin": settings.FRONTEND_HOST,
        },
    )
    assert response.status_code == status
    assert response.json() == {"detail": detail}
    assert response.headers["X-Request-ID"] == trace_id
    assert response.headers["Access-Control-Allow-Origin"] == settings.FRONTEND_HOST
    assert "x-request-id" in response.headers["Access-Control-Expose-Headers"].lower()
    assert type(failure).__name__ in caplog.text
    assert PRIVATE not in response.text + caplog.text
    assert "SELECT private" not in caplog.text


def test_readiness_checks_storage_and_keeps_liveness_independent(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    datasets = tmp_path / "datasets"
    reports = tmp_path / "reports"
    datasets.mkdir()
    reports.mkdir()
    monkeypatch.setattr(settings, "DATASET_STORAGE_ROOT", datasets)
    monkeypatch.setattr(settings, "REPORT_STORAGE_ROOT", reports)
    health = f"{API}/utils/readiness/"
    ready = client.get(health)
    assert ready.status_code == 200
    assert ready.json() == {
        "status": "ready",
        "checks": {"database": "ok", "datasets": "ok", "reports": "ok"},
    }
    reports.rmdir()
    unavailable = client.get(health)
    assert unavailable.status_code == 503
    assert unavailable.json()["checks"] == {
        "database": "ok",
        "datasets": "ok",
        "reports": "unavailable",
    }
    assert not reports.exists()
    assert client.get(f"{API}/utils/health-check/").json() is True


def test_request_trace_links_upload_start_and_agent_events(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(settings, "DATASET_STORAGE_ROOT", tmp_path / "datasets")
    monkeypatch.setattr(settings, "REPORT_STORAGE_ROOT", tmp_path / "reports")
    _, headers = register(client)
    upload_trace = str(uuid4())
    dataset = upload(client, {**headers, "X-Request-ID": upload_trace}, b"x\n10\n20\n")
    assert dataset.status_code == 201
    dataset_id = dataset.json()["id"]
    task = client.post(
        f"{API}/tasks",
        headers=headers,
        json={"dataset_id": dataset_id, "title": PRIVATE, "instruction": PRIVATE},
    )
    assert task.status_code == 201
    task_id = task.json()["id"]
    trace_id = str(uuid4())
    run_uri = f"{API}/tasks/{task_id}/run"
    response = client.post(run_uri, headers={**headers, "X-Request-ID": trace_id})
    assert response.status_code == 202
    assert (
        client.get(f"{API}/tasks/{task_id}", headers=headers).json()["status"]
        == "succeeded"
    )
    lines = caplog.text.splitlines()
    assert any(
        "event=dataset_uploaded" in line
        and f"request_id={upload_trace}" in line
        and f"dataset_id={dataset_id}" in line
        and "parse_ms=" in line
        for line in lines
    )
    for name in ("task_started", "agent_started", "agent_finished", "task_succeeded"):
        assert any(
            f"event={name}" in line
            and f"request_id={trace_id}" in line
            and f"task_id={task_id}" in line
            and f"dataset_id={dataset_id}" in line
            for line in lines
        )
    assert PRIVATE not in caplog.text
