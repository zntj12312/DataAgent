import socket
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import settings
from app.main import app
from tests.api.routes.test_tasks import (
    DATASETS,
    TASKS,
    create_task,
    register,
    upload_dataset,
)


def drop_connection(listener: socket.socket) -> None:
    connection, _ = listener.accept()
    connection.close()


@pytest.mark.parametrize("enabled", [False, True])
def test_history_and_new_analysis_with_redis_disabled_or_unreachable(
    enabled: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "DATASET_STORAGE_ROOT", tmp_path / "datasets")
    monkeypatch.setattr(settings, "REPORT_STORAGE_ROOT", tmp_path / "reports")
    monkeypatch.setattr(settings, "REDIS_ENABLED", False)
    with TestClient(app) as client:
        _, headers = register(client)
        dataset = upload_dataset(client, headers)
        history = create_task(client, headers, dataset)["id"]
        expected = client.post(f"{TASKS}/{history}/run", headers=headers)
        assert expected.status_code == 202
        result = client.get(f"{TASKS}/{history}/result", headers=headers)
        assert result.status_code == 200

    with socket.socket() as endpoint, ThreadPoolExecutor(max_workers=1) as executor:
        endpoint.bind(("127.0.0.1", 0))
        if enabled:
            endpoint.listen(1)
            endpoint.settimeout(5)
            dropped = executor.submit(drop_connection, endpoint)
        monkeypatch.setattr(settings, "REDIS_ENABLED", enabled)
        monkeypatch.setattr(settings, "REDIS_HOST", "127.0.0.1")
        monkeypatch.setattr(settings, "REDIS_PORT", endpoint.getsockname()[1])
        monkeypatch.setattr(settings, "REDIS_APP_PASSWORD", SecretStr("a" * 32))
        monkeypatch.setattr(settings, "REDIS_CONNECT_TIMEOUT", 0.2)
        with TestClient(app) as client:
            if enabled:
                assert client.portal is not None
                assert client.portal.call(app.state.redis.probe) == "unavailable"
                dropped.result(timeout=5)
            else:
                assert app.state.redis is None
            assert (
                client.get(f"{DATASETS}/{dataset}", headers=headers).status_code == 200
            )
            assert (
                client.get(f"{TASKS}/{history}", headers=headers).json()["status"]
                == "succeeded"
            )
            restored = client.get(f"{TASKS}/{history}/result", headers=headers)
            assert restored.status_code == 200
            assert restored.json() == result.json()
            assert (
                client.get(f"{TASKS}/{history}/report", headers=headers).status_code
                == 200
            )
            new_task = create_task(client, headers, dataset)["id"]
            assert (
                client.post(f"{TASKS}/{new_task}/run", headers=headers).status_code
                == 202
            )
            assert (
                client.get(f"{TASKS}/{new_task}", headers=headers).json()["status"]
                == "succeeded"
            )
            assert (
                client.get(f"{settings.API_V1_STR}/utils/readiness/").status_code == 200
            )
        assert app.state.redis is None
