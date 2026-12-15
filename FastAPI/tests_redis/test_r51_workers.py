"""Two independently connected Linux workers must both execute a real queued task."""

import json
import os
import re
from pathlib import Path

import httpx
import pytest
from app.core.task_queue import create_celery

from tests_redis.r3_support import API, owner, stack, task, until
from tests_redis.test_r34_recovery import fault_worker, terminal


def test_configurable_prefork_slots_leave_prefetch_and_acks_unchanged():
    from app.core.redis_config import RedisSettings
    from pydantic import SecretStr

    config = RedisSettings(
        REDIS_ENABLED=True,
        REDIS_APP_PASSWORD=SecretStr("a" * 32),
        REDIS_BROKER_PASSWORD=SecretStr("b" * 32),
    )
    with create_celery(config, worker_slots=2) as app:
        assert app.conf.worker_concurrency == 2
        assert app.conf.worker_prefetch_multiplier == 1
        assert app.conf.task_acks_late and app.conf.task_reject_on_worker_lost


@pytest.mark.skipif(os.getenv("R5_DOCKER_TESTS") != "1", reason="Uses Linux Docker")
def test_two_single_slot_replicas_both_claim_and_finish(tmp_path: Path):
    with (
        stack(
            tmp_path,
            production_queue=True,
            worker_override=fault_worker(),
            extra_env={"R3_FAULT": "r5_probe_hold", "ANALYSIS_EXECUTION_LIMIT": "2"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=15) as api,
    ):
        accounts = [owner(api), owner(api)]
        ids = [task(api, account) for account in accounts]
        targets = [f"{API}/tasks/{tid}" for tid in ids]
        live.compose("up", "-d", "--scale", "worker=2", "worker", "publisher")
        for path, account in zip(targets, accounts, strict=True):
            response = api.post(path + "/run", headers=account.headers)
            assert response.status_code == 202
        sample = until(
            lambda: (
                live.logs("worker")
                if live.logs("worker").count("event=analysis_claimed") >= 2
                else None
            ),
            35,
        )
        claims = re.findall(r"event=analysis_claimed .*worker_node=(\S+)", sample)
        assert len(claims) == len(set(claims)) == 2, sample
        active = [
            api.get(path, headers=account.headers).json()
            for path, account in zip(targets, accounts, strict=True)
        ]
        assert all(
            row["status"] == "running" and row["execution_started_at"] for row in active
        )
        assert len(live.compose("ps", "-q", "worker").splitlines()) == 2

        def pool_samples():
            try:
                return [
                    json.loads(
                        live.compose(
                            "exec",
                            "-T",
                            "backend",
                            "cat",
                            f"/app/storage/reports/.r5-pool-{tid}",
                        )
                    )
                    for tid in ids
                ]
            except (RuntimeError, json.JSONDecodeError):
                return None

        connections = until(pool_samples, 15)
        assert {item["node"] for item in connections} == set(claims)
        assert len({item["mysql_connection_id"] for item in connections}) == 2
        assert len({item["redis_connection_id"] for item in connections}) == 2
        live.compose(
            "exec", "-T", "backend", "touch", "/app/storage/reports/.r3-release"
        )
        for path, account in zip(targets, accounts, strict=True):
            assert (
                until(
                    lambda path=path, account=account: terminal(
                        api, path, account.headers
                    )
                )["status"]
                == "succeeded"
            )
            assert api.get(path + "/report", headers=account.headers).status_code == 200
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
        (tmp_path / "workers.json").write_text(
            json.dumps(
                {
                    "worker_nodes": claims,
                    "connection_observations": connections,
                    "slots": 2,
                    "simultaneously_active_tasks": [str(tid) for tid in ids],
                }
            ),
            encoding="utf-8",
        )
