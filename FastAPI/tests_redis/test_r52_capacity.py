"""Run quota contention against independent workers and real database transactions."""

import json
import os
from collections import Counter
from pathlib import Path

import httpx
import pytest

from tests_redis.r3_support import API, owner, stack, task, until
from tests_redis.test_r34_recovery import assert_record, fault_worker, terminal


@pytest.mark.skipif(os.getenv("R5_DOCKER_TESTS") != "1", reason="Uses real containers")
def test_shared_global_and_per_owner_execution_limits(tmp_path: Path):
    config = {
        "R3_FAULT": "hold",
        "ANALYSIS_EXECUTION_LIMIT": "2",
        "ANALYSIS_USER_EXECUTION_LIMIT": "1",
    }
    with (
        stack(
            tmp_path,
            production_queue=True,
            worker_override=fault_worker(),
            extra_env=config,
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=12) as api,
    ):
        first, second, third = [owner(api) for _ in range(3)]
        accounts = [first, first, first, second, third]
        ids = [task(api, account) for account in accounts]
        paths = [f"{API}/tasks/{tid}" for tid in ids]
        live.compose("up", "-d", "--scale", "worker=4", "worker", "publisher")
        for path, account in zip(paths, accounts, strict=True):
            assert api.post(path + "/run", headers=account.headers).status_code == 202

        def active_tasks():
            rows = [
                api.get(path, headers=account.headers).json()
                for path, account in zip(paths, accounts, strict=True)
            ]
            return Counter(
                str(account.id)
                for row, account in zip(rows, accounts, strict=True)
                if row.get("execution_started_at") and row["status"] == "running"
            )

        def verify():
            counts = active_tasks()
            assert sum(counts.values()) <= 2, counts
            assert max(counts.values(), default=0) <= 1, counts
            return counts if len(counts) == 2 else None

        seen = until(verify, 37)
        assert sum(seen.values()) == 2
        assert sum(active_tasks().values()) == 2
        live.compose(
            "exec", "-T", "backend", "touch", "/app/storage/reports/.r3-release"
        )
        for key, path, account in zip(ids, paths, accounts, strict=True):
            assert (
                until(
                    lambda path=path, account=account: terminal(
                        api, path, account.headers
                    )
                )["status"]
                == "succeeded"
            )
            assert_record(live, key, 1)
        (tmp_path / "limits.json").write_text(
            json.dumps(
                {
                    "simultaneous_tasks": 2,
                    "per_owner": dict(seen),
                    "submitted": len(ids),
                }
            ),
            encoding="utf-8",
        )
