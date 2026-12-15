"""Broker loss and split-service recovery against the real acceptance stack."""

import os
from pathlib import Path

import httpx
import pytest
from redis import Redis

from tests_redis.r3_support import (
    API,
    GATEWAY_URL,
    Gateway,
    gateway,
    owner,
    stack,
    task,
    until,
)
from tests_redis.test_r34_recovery import assert_record, fault_worker, terminal

pytestmark = pytest.mark.skipif(
    os.getenv("R3_DOCKER_TESTS") != "1", reason="Docker acceptance only."
)


def test_alembic_upgrade_retains_legacy_analysis(tmp_path: Path) -> None:
    with (
        stack(tmp_path) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=15) as api,
    ):
        account = owner(api)
        key = task(api, account)
        path = f"{API}/tasks/{key}"
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        state = until(lambda: terminal(api, path, account.headers))
        assert state["status"] == "succeeded"
        before = api.get(path + "/report", headers=account.headers)
        assert before.status_code == 200
        live.compose("stop", "backend")
        migrate = ("run", "--rm", "--no-deps", "prestart", "alembic")
        live.compose(*migrate, "downgrade", "0005_task_trace")
        assert "0005_task_trace" in live.compose(*migrate, "current")
        live.compose(*migrate, "upgrade", "0006_analysis_outbox")
        assert "0006_analysis_outbox" in live.compose(*migrate, "current")
        live.compose(*migrate, "upgrade", "0007_execution_capacity")
        assert "0007_execution_capacity" in live.compose(*migrate, "current")
        live.compose(*migrate, "upgrade", "0008_document_workflows")
        assert "0008_document_workflows" in live.compose(*migrate, "current")
        live.compose(*migrate, "upgrade", "0009_cleaning_workflows")
        assert "0009_cleaning_workflows" in live.compose(*migrate, "current")
        live.compose(*migrate, "upgrade", "0010_analysis_workflows")
        assert "0010_analysis_workflows" in live.compose(*migrate, "current")
        live.compose(*migrate, "upgrade", "head")
        assert "0011_report_templates" in live.compose(*migrate, "current")
        assert "No new upgrade operations detected." in live.compose(*migrate, "check")
        live.compose("up", "-d", "--wait", "backend")
        api.base_url = "http://" + live.compose("port", "backend", "8000")
        restored = api.get(path, headers=account.headers)
        assert restored.status_code == 200
        assert restored.json()["status"] == "succeeded"
        assert "queued_at" not in restored.json()
        after = api.get(path + "/report", headers=account.headers)
        assert after.status_code == 200 and after.content == before.content
        assert_record(live, key, 0)


def test_existing_rate_gate_guards_celery_admission(tmp_path: Path) -> None:
    with (
        stack(
            tmp_path,
            production_queue=True,
            extra_env={
                "RATE_LIMIT_ENABLED": "true",
                "RATE_LIMIT_USER_MAX_REQUESTS": "1",
                "RATE_LIMIT_GLOBAL_ENABLED": "false",
            },
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=15) as api,
    ):
        account, other = owner(api), owner(api)
        admitted, limited, unavailable = (
            f"{API}/tasks/{task(api, user)}" for user in (account, account, other)
        )
        assert api.post(admitted + "/run", headers=account.headers).status_code == 202
        response = api.post(limited + "/run", headers=account.headers)
        assert response.status_code == 429
        assert response.headers["X-RateLimit-Scope"] == "user"
        assert api.get(limited, headers=account.headers).json()["status"] == "pending"

        live.compose("kill", "redis")
        response = api.post(unavailable + "/run", headers=other.headers)
        assert response.status_code == 503
        assert api.get(unavailable, headers=other.headers).json()["status"] == "pending"
        assert api.get(admitted, headers=account.headers).json()["status"] == "running"
        live.compose("up", "-d", "--wait", "redis")
        assert api.post(unavailable + "/run", headers=other.headers).status_code == 202
        live.compose("up", "-d", "publisher", "worker")
        for path, user in ((admitted, account), (unavailable, other)):
            finished = until(
                lambda path=path, user=user: terminal(api, path, user.headers), 55
            )
            assert finished["status"] == "succeeded"


def test_redis_loss_is_republished_and_api_restart_preserves_worker(
    tmp_path: Path,
) -> None:
    with (
        stack(
            tmp_path,
            production_queue=True,
            worker_override=fault_worker(),
            extra_env={"R3_FAULT": "hold"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=15) as api,
    ):
        account = owner(api)
        key = task(api, account)
        path = f"{API}/tasks/{key}"
        live.compose("up", "-d", "publisher")
        live.compose("kill", "redis")
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        queued = api.get(path, headers=account.headers).json()
        assert queued["status"] == "running" and "execution_started_at" not in queued
        until(lambda: "analysis_publish_retry" in live.logs("publisher"))
        live.compose("up", "-d", "--wait", "redis")
        config = live.deployment.config
        queue = config.broker_prefix + "analysis"
        until(lambda: live.observer.llen(queue) > 0)
        live.compose("stop", "publisher")

        # Use the broker principal on this disposable namespace. MySQL stays intact.
        assert config.REDIS_BROKER_PASSWORD is not None
        with Redis(
            host="127.0.0.1",
            port=config.REDIS_PORT,
            db=config.REDIS_BROKER_DB,
            username=config.REDIS_BROKER_USERNAME,
            password=config.REDIS_BROKER_PASSWORD.get_secret_value(),
            socket_timeout=2,
        ) as broker:
            assert broker.delete(queue) == 1
        assert live.observer.llen(queue) == 0
        live.compose("up", "-d", "publisher")
        until(lambda: live.observer.llen(queue) > 0, 55)

        live.compose("up", "-d", "worker")

        def claimed():
            row = api.get(path, headers=account.headers).json()
            return row if row.get("execution_started_at") else None

        started = until(claimed)
        waiting_key = task(api, account)
        waiting_path = f"{API}/tasks/{waiting_key}"
        accepted = api.post(waiting_path + "/run", headers=account.headers)
        assert accepted.status_code == 202
        assert (
            accepted.json()["queued_at"]
            and "execution_started_at" not in accepted.json()
        )
        live.compose("kill", "backend")
        live.compose("up", "-d", "--wait", "--wait-timeout", "35", "backend")
        api.base_url = "http://" + live.compose("port", "backend", "8000")
        after_restart = api.get(path, headers=account.headers).json()
        assert after_restart["status"] == "running", after_restart
        assert after_restart["execution_started_at"] == started["execution_started_at"]
        live.compose(
            "exec", "-T", "backend", "touch", "/app/storage/reports/.r3-release"
        )
        result = until(lambda: terminal(api, path, account.headers), 65)
        assert result["status"] == "succeeded", result
        assert_record(live, key, 1)
        assert api.get(path + "/report", headers=account.headers).status_code == 200
        waiting = until(lambda: terminal(api, waiting_path, account.headers), 65)
        assert waiting["status"] == "succeeded", waiting
        assert_record(live, waiting_key, 1)
        until(lambda: live.observer.llen(queue) == 0)
        until(lambda: live.observer.hlen(config.broker_prefix + "unacked") == 0)
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
        (tmp_path / "publisher.log").write_text(
            live.logs("publisher"), encoding="utf-8"
        )


def test_gateway_unreachable_fails_without_persisting_result(tmp_path: Path) -> None:
    absent = Gateway(tmp_path, "a" * 32)
    with (
        stack(tmp_path, remote=absent, production_queue=True) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=10) as api,
    ):
        account = owner(api)
        live.compose("up", "-d", "publisher", "worker")
        path = f"{API}/tasks/{task(api, account, group=True)}"
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        result = until(lambda: terminal(api, path, account.headers))
        assert result["status"] == "failed", result
        diag = api.get(path + "/diagnostics", headers=account.headers).json()
        assert diag["failure_code"] == "gateway_unavailable"
        assert diag["run_id"] is None
        assert api.get(path + "/result", headers=account.headers).status_code == 409
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")


def test_remote_deadline_cancels_real_run_and_keeps_local_failure(
    tmp_path: Path,
) -> None:
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            extra_env={"DEERFLOW_DEADLINE_SECONDS": "5"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=12) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=12) as gateway_api,
    ):
        account = owner(api)
        live.compose("up", "-d", "publisher", "worker")
        key = task(api, account, group=True)
        path = f"{API}/tasks/{key}"
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        result = until(lambda: terminal(api, path, account.headers), 55)
        assert result["status"] == "failed", result
        diag = api.get(path + "/diagnostics", headers=account.headers).json()
        assert diag["failure_code"] == "deadline_exceeded", diag
        assert diag["run_id"]
        assert api.get(path + "/result", headers=account.headers).status_code == 409

        def remote_terminal():
            runs = gateway_api.get(
                f"/api/threads/{key}/runs", headers=remote.headers(account.id)
            )
            assert runs.status_code == 200
            (run,) = runs.json()
            assert run["run_id"] == diag["run_id"]
            return run if run["status"] in {"interrupted", "cancelled"} else None

        until(remote_terminal, 55)
        settled = until(
            lambda: (
                api.get(path + "/diagnostics", headers=account.headers)
                .json()
                .get("remote_status")
                in {"interrupted", "cancelled"}
            ),
            35,
        )
        assert settled
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
