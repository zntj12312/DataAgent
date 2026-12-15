"""Exercise two native P3 workflows and their isolated AIO operators concurrently."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, until
from tests_redis.test_integration import docker
from tests_redis.test_p3_system import CSV
from tests_redis.test_p5_gateway_restart import (
    attempt_container,
    checkpoint_snapshot,
    configure_offline_probe,
)
from tests_redis.test_p5_reliability import (
    CONFIG,
    analyze,
    audit,
    completed,
    evidence,
    journal_state,
    native_runs,
    prepared,
)
from tests_redis.test_r53_parallel import aio_ids

pytestmark = pytest.mark.skipif(
    os.getenv("P5_DOCKER_TESTS") != "1", reason="Requires isolated Linux Docker"
)


def test_native_workflows_run_concurrently_in_two_workers(tmp_path, monkeypatch):
    configure_offline_probe(tmp_path, monkeypatch)
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            extra_env=CONFIG | {"WORKER_DATASET_MODE": "rw"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=40) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=5) as internal,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        live.compose("up", "-d", "--scale", "worker=2", "publisher", "worker")
        workers = live.compose("ps", "-q", "worker").splitlines()
        assert len(set(workers)) == 2
        accounts = [owner(api), owner(api)]
        inputs = (CSV, CSV.replace(b",40,20", b",41,20"))
        preparations = [
            pool.submit(prepared, api, account, raw)
            for account, raw in zip(accounts, inputs, strict=True)
        ]
        sources = [future.result() for future in preparations]
        requests = [
            pool.submit(analyze, api, account, source)
            for account, source in zip(accounts, sources, strict=True)
        ]
        receipts = [future.result() for future in requests]

        def overlap():
            observations = []
            for account, receipt in zip(accounts, receipts, strict=True):
                try:
                    state = journal_state(remote, account, receipt)
                except sqlite3.OperationalError as error:
                    if str(error) == "no such table: analysis":
                        return None
                    raise
                if not state or len(state["attempts"]) != 1:
                    return None
                (attempt_id,) = state["attempts"]
                containers = attempt_container(attempt_id)
                if not containers:
                    return None
                (container_id,) = containers
                runs, checkpoints = checkpoint_snapshot(remote, receipt["job_id"])
                if runs != [(state["run_id"], "running")] or not checkpoints:
                    return None
                observations.append(
                    {
                        "job_id": receipt["job_id"],
                        "run_id": state["run_id"],
                        "attempt_id": attempt_id,
                        "operator": container_id,
                        "checkpoints": len(checkpoints),
                    }
                )
            try:
                containers = docker(
                    "inspect",
                    "--format",
                    "{{.State.Running}} {{.HostConfig.NetworkMode}} {{.HostConfig.NanoCpus}} {{.HostConfig.Memory}} {{.HostConfig.PidsLimit}}",
                    *(item["operator"] for item in observations),
                ).splitlines()
            except RuntimeError:
                return None  # The operator may have finished during sampling.
            expected_limits = ["true", "none", "1000000000", "536870912", "32"]
            for item, observed in zip(observations, containers, strict=True):
                limits = observed.split()
                if limits[0] != "true":
                    return None
                assert limits == expected_limits
                item["operator_limits"] = limits[1:]
            return observations

        in_flight = until(overlap, 40)
        assert len({item["run_id"] for item in in_flight}) == 2
        trace = {
            "observed_at": datetime.now(UTC).isoformat(),
            "workers": workers,
            "overlap": in_flight,
        }
        path = tmp_path / "native-parallel.json"
        evidence(path, trace)

        results = []
        for pos, (account, source, receipt, expected) in enumerate(
            zip(accounts, sources, receipts, (134, 135), strict=True)
        ):
            completed(api, account, receipt)
            (run,) = native_runs(internal, remote, account, receipt)
            other = accounts[1 - pos]
            assert native_runs(internal, remote, other, receipt) == []
            claims_url = f"{API}/workflows/{source[0]}/claims"
            assert api.get(claims_url, headers=other.headers).status_code == 404
            claims = api.get(claims_url, headers=account.headers).raise_for_status()
            (claim,) = claims.json()["claims"]
            assert claim["available"]
            assert Decimal(str(claim["value"])) == expected
            state = journal_state(remote, account, receipt)
            assert state["usage"]["executions"] == state["usage"]["submissions"] == 1
            assert len(state["attempts"]) == 1 and state["retired_at"]
            results.append(
                {
                    "run_id": run["run_id"],
                    "claim_id": claim["claim_id"],
                    "value": claim["value"],
                    "source_data_version": claim["source_dataset_version"],
                    "usage": state["usage"],
                }
            )

        assert len({item["source_data_version"] for item in results}) == 2
        database = audit(live, *receipts)
        assert database["holds"] == 0
        for job in database["jobs"]:
            assert job["status"] == "succeeded" and job["attempts"] == [1]
            assert job["checks"] == ["passed"] and job["artifacts"] == [1, 1, 1]
        until(lambda: not aio_ids(remote.state), 30)
        for item in in_flight:
            assert not attempt_container(item["attempt_id"], include_stopped=True)
        evidence(path, trace | {"results": results, "database": database})
