"""Compare the two SSE modes with the same real offline analysis and fan-out."""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from statistics import median, quantiles
from threading import Barrier

import httpx
import pytest
from app.services.progress_store import stream_key
from app.services.task_progress import STAGES

from tests_redis.r3_support import API, gateway, owner, stack, task, until
from tests_redis.test_r43_sse import progress, read_session

pytestmark = pytest.mark.skipif(
    os.getenv("R4_BENCHMARK") != "1", reason="Opt in to the SSE fan-out comparison."
)


def observe(api, path, headers, barrier, reconnect):
    arrivals = []

    def receive(row):
        arrivals.append(datetime.now(UTC))
        return reconnect and row["data"].get("stage") == "schema_checked"

    barrier.wait(timeout=15)
    before = read_session(api, path, headers, stop_at=receive)
    resumed = None
    if reconnect:
        resumed = progress(before)[-1]["id"]
        assert progress(before)[-1]["data"]["stage"] == "schema_checked"
        after = read_session(
            api,
            path,
            headers,
            after=resumed,
            stop_at=lambda _: arrivals.append(datetime.now(UTC)) or False,
        )
    else:
        after = []
    events = before + after
    assert len(arrivals) == len(events)
    stages = progress(events)
    assert stages[-1]["data"]["stage"] == "task_succeeded"
    identities = [row.get("id") or row["data"].get("event_key") for row in stages]
    assert len(identities) == len(set(identities))
    measured = [
        (received - datetime.fromisoformat(row["data"]["at"])).total_seconds() * 1000
        for row, received in zip(events, arrivals, strict=True)
        if row["data"].get("stage") in STAGES
    ]
    assert measured
    return {"events": stages, "reconnect_cursor": resumed, "ages_ms": measured}


def count_event(log, name, task_id):
    return sum(
        f"event={name} " in line and f"task_id={task_id}" in line
        for line in log.splitlines()
    )


def test_gateway_fanout_and_mysql_status_work(tmp_path: Path):
    results = []
    with gateway(tmp_path) as remote:
        for enabled in (False, True):
            root = tmp_path / ("streams" if enabled else "original")
            root.mkdir()
            with (
                stack(
                    root,
                    remote=remote,
                    production_queue=True,
                    extra_env={"PROGRESS_STREAM_ENABLED": str(enabled).lower()},
                ) as live,
                httpx.Client(base_url=live.base, trust_env=False, timeout=90) as api,
            ):
                account = owner(api)
                live.compose("up", "-d", "publisher", "worker")
                for count in (1, 2, 4):
                    key = task(api, account, group=True)
                    path = f"{API}/tasks/{key}"
                    assert (
                        api.post(path + "/run", headers=account.headers).status_code
                        == 202
                    )
                    gate = Barrier(count)
                    with ThreadPoolExecutor(max_workers=count) as pool:
                        viewers = [
                            pool.submit(
                                observe, api, path, account.headers, gate, index == 0
                            )
                            for index in range(count)
                        ]
                        samples = [future.result(timeout=100) for future in viewers]
                    serving = live.logs("backend")
                    worker = live.logs("worker")
                    gateway_log = (remote.state / "gateway.log").read_text(
                        encoding="utf-8"
                    )
                    gateway_reads = len(
                        re.findall(
                            rf"GET /api/dataagent/v1/threads/{key}/runs/[a-f0-9-]+/progress\?",
                            gateway_log,
                        )
                    )
                    event_key = stream_key(live.deployment.config, key)
                    if enabled:
                        until(
                            lambda event_key=event_key: live.progress_observer.xlen(
                                event_key
                            ),
                            10,
                        )
                    length = live.progress_observer.xlen(event_key)
                    memory = live.progress_observer.memory_usage(event_key) or 0
                    ages = [lag for sample in samples for lag in sample["ages_ms"]]
                    api_queries = count_event(serving, "sse_mysql_read", key)
                    worker_queries = count_event(worker, "progress_mysql_read", key)
                    item = {
                        "mode": "streams" if enabled else "original",
                        "subscribers": count,
                        "task_id": str(key),
                        "gateway_progress_reads": gateway_reads,
                        "api_mysql_refreshes": api_queries,
                        "api_mysql_admission_reads": count + 1,
                        "worker_mysql_refreshes": worker_queries,
                        "events": len(ages),
                        "delay_p50_ms": round(median(ages), 1),
                        "delay_p95_ms": round(
                            quantiles(ages, n=100, method="inclusive")[94], 1
                        ),
                        "redis_stream_length": length,
                        "redis_stream_bytes": memory,
                        "reconnects": 1,
                        "sample": samples,
                    }
                    assert gateway_reads > 0 and api_queries > 0
                    results.append(item)
                    (tmp_path / "comparison.json").write_text(
                        json.dumps(results, indent=2), encoding="utf-8"
                    )
                (root / "backend.log").write_text(
                    live.logs("backend"), encoding="utf-8"
                )
                (root / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
    before = [item for item in results if item["mode"] == "original"]
    after = [item for item in results if item["mode"] == "streams"]
    assert (
        before[2]["gateway_progress_reads"] >= 2.5 * before[0]["gateway_progress_reads"]
    )
    assert (
        after[2]["gateway_progress_reads"] <= 1.65 * after[0]["gateway_progress_reads"]
    )
    assert after[2]["gateway_progress_reads"] < before[2]["gateway_progress_reads"]
    assert all(item["redis_stream_bytes"] > 0 for item in after)
