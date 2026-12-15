"""Real process death, duplicate delivery, fencing, and remote recovery."""

import json
import os
from pathlib import Path

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, task, until

pytestmark = pytest.mark.skipif(
    os.getenv("R3_DOCKER_TESTS") != "1", reason="Docker acceptance only."
)


def fault_worker() -> dict:
    code = Path(__file__).with_name("r3_fault_worker.py").resolve()
    return {
        "volumes": [f"{code.as_posix()}:/r3/r3_fault_worker.py:ro"],
        "environment": {
            "PYTHONPATH": "/app/backend:/r3",
            "R3_FAULT": "${R3_FAULT:-none}",
        },
        "command": [
            "celery",
            "-A",
            "r3_fault_worker:app",
            "worker",
            "--pool=prefork",
            "--concurrency=1",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
            "--loglevel=INFO",
        ],
    }


def terminal(api: httpx.Client, path: str, headers: dict[str, str]):
    result = api.get(path, headers=headers)
    assert result.status_code == 200
    row = result.json()
    return row if row["status"] in ("failed", "succeeded") else None


def assert_record(live, task_id, expected_generation):
    code = (
        "from uuid import UUID; import sys; from sqlmodel import Session,select; "
        "from app.core.db import engine; from app.models import AnalysisTask,AnalysisResult; "
        "tid=UUID(sys.argv[1]); s=Session(engine); t=s.get(AnalysisTask,tid); "
        "n=len(s.exec(select(AnalysisResult).where(AnalysisResult.task_id==tid)).all()); "
        "print(t.queue_generation,n); s.close()"
    )
    result = live.compose("exec", "-T", "backend", "python", "-c", code, str(task_id))
    assert result == f"{expected_generation} 1"


def marker(live, stage):
    return json.loads(
        live.compose(
            "exec", "-T", "backend", "cat", f"/app/storage/reports/.r3-{stage}"
        )
    )


def test_mock_worker_crashes_recover_once_at_four_windows(tmp_path: Path) -> None:
    with (
        stack(
            tmp_path,
            production_queue=True,
            worker_override=fault_worker(),
            extra_env={"ANALYSIS_LEASE_SECONDS": "6", "R3_FAULT": "before_claim"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=15) as api,
    ):
        account = owner(api)
        live.compose("up", "-d", "publisher")
        for stage, generation in (
            ("before_claim", 1),
            ("after_claim", 2),
            ("after_file", 2),
            ("after_commit", 1),
        ):
            live.deployment.env["R3_FAULT"] = stage
            live.compose("up", "-d", "--force-recreate", "worker")
            key = task(api, account)
            path = f"{API}/tasks/{key}"
            assert api.post(path + "/run", headers=account.headers).status_code == 202
            row = until(lambda path=path: terminal(api, path, account.headers), 80)
            assert row["status"] == "succeeded", row
            assert marker(live, stage)["stage"] == stage
            assert_record(live, key, generation)
            assert api.get(path + "/report", headers=account.headers).status_code == 200
            until(
                lambda: (
                    live.observer.hlen(live.deployment.config.broker_prefix + "unacked")
                    == 0
                )
            )
            if stage == "after_claim":
                old = marker(live, stage)
                code = """
from uuid import UUID
import sys
from sqlmodel import Session
from app.core.db import engine
from app.services.execution_lease import ExecutionLease, LeaseLost
from app.services.task_runner import TaskRunner, persist_remote
from app.services.report_storage import report_file
from app.agents.deerflow import RemoteRun
from app.agents.mock import MockAgent
from app.models import AnalysisTask
key = UUID(sys.argv[1])
lease = ExecutionLease(key, 1, UUID(sys.argv[2]))
with Session(engine) as session:
    task = session.get(AnalysisTask, key)
    try:
        persist_remote(key, task.user_id, RemoteRun(thread_id=key, idempotency_key="stale", status="submitting"), lease=lease)
    except LeaseLost:
        print("stale write rejected")
    else:
        raise SystemExit("stale write accepted")
    artifact = report_file(task.user_id, key)
    before = artifact.live.read_bytes()
    try:
        TaskRunner(MockAgent(), 1, lease=lease).publish_queued(
            key, task.user_id, "stale", {}, {"report.md": b"stale"}
        )
    except LeaseLost:
        assert artifact.live.read_bytes() == before
        print("stale artifact rejected")
    else:
        raise SystemExit("stale artifact accepted")
"""
                result = live.compose(
                    "exec",
                    "-T",
                    "backend",
                    "python",
                    "-c",
                    code,
                    str(key),
                    old["owner"],
                )
                assert result.splitlines() == [
                    "stale write rejected",
                    "stale artifact rejected",
                ]
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
        (tmp_path / "publisher.log").write_text(
            live.logs("publisher"), encoding="utf-8"
        )


def test_remote_run_is_reused_and_uncertain_intent_does_not_start_a_run(
    tmp_path: Path,
) -> None:
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            production_queue=True,
            remote=remote,
            worker_override=fault_worker(),
            extra_env={"ANALYSIS_LEASE_SECONDS": "6", "R3_FAULT": "remote_active"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=20) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=12) as gateway_api,
    ):
        account = owner(api)
        live.compose("up", "-d", "publisher", "worker")
        key = task(api, account, group=True)
        path = f"{API}/tasks/{key}"
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        row = until(lambda: terminal(api, path, account.headers), 135)
        assert row["status"] == "succeeded", row
        with_run = marker(live, "remote_active")
        runs = gateway_api.get(
            f"/api/threads/{key}/runs", headers=remote.headers(account.id)
        )
        assert runs.status_code == 200
        (existing,) = runs.json()
        assert existing["run_id"] == with_run["run_id"]
        assert_record(live, key, 2)
        assert (
            api.get(path + "/artifacts/groups.png", headers=account.headers).status_code
            == 200
        )
        recovered = api.get(path + "/diagnostics", headers=account.headers).json()
        live.deployment.env["R3_FAULT"] = "none"
        live.compose("up", "-d", "--force-recreate", "worker")
        control = task(api, account, group=True)
        endpoint = f"{API}/tasks/{control}"
        assert api.post(endpoint + "/run", headers=account.headers).status_code == 202
        expected = until(lambda: terminal(api, endpoint, account.headers), 85)
        assert expected["status"] == "succeeded"
        baseline = api.get(endpoint + "/diagnostics", headers=account.headers).json()
        model = recovered["metrics"]["model"]
        assert model["calls"] == baseline["metrics"]["model"]["calls"] > 0
        assert model["provider_usage_status"] == "offline"
        tools = recovered["metrics"]["tools"]
        assert tools["completed"] == baseline["metrics"]["tools"]["completed"] > 0
        (tmp_path / "offline-counts.json").write_text(
            json.dumps(
                {
                    "run_id": existing["run_id"],
                    "recovered": recovered["metrics"],
                    "control": baseline["metrics"],
                }
            ),
            encoding="utf-8",
        )

        live.deployment.env["R3_FAULT"] = "remote_uncertain"
        live.compose("up", "-d", "--force-recreate", "worker")
        ambiguous = task(api, account, group=True)
        endpoint = f"{API}/tasks/{ambiguous}"
        assert api.post(endpoint + "/run", headers=account.headers).status_code == 202
        failed = until(lambda: terminal(api, endpoint, account.headers), 80)
        assert failed["status"] == "failed", failed
        diag = api.get(endpoint + "/diagnostics", headers=account.headers)
        assert (
            diag.status_code == 200
            and diag.json()["failure_code"] == "remote_submit_unconfirmed"
        )
        assert marker(live, "remote_uncertain")["task_id"] == str(ambiguous)
        rejected = gateway_api.get(
            f"/api/threads/{ambiguous}/runs", headers=remote.headers(account.id)
        )
        assert rejected.status_code == 200 and rejected.json() == []
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
        (tmp_path / "publisher.log").write_text(
            live.logs("publisher"), encoding="utf-8"
        )
