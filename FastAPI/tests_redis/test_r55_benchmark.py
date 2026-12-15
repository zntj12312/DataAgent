"""A single-pass 1/2/4-slot comparison with real Gateway, SQLite and AIO."""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from statistics import median, quantiles
from threading import Barrier
from time import monotonic, sleep, time

import httpx
import pytest
from app.services.task_progress import STAGES

from tests_redis.r3_support import (
    API,
    GATEWAY_URL,
    IMAGE,
    gateway,
    owner,
    stack,
    task,
    until,
)
from tests_redis.test_integration import docker
from tests_redis.test_r43_sse import read_session
from tests_redis.test_r53_parallel import CONFIG, aio_ids, held

pytestmark = pytest.mark.skipif(
    os.getenv("R5_BENCHMARK") != "1", reason="Uses Linux Docker and AIO"
)
TERMINAL = {"succeeded", "failed"}


def read_mysql_connections(live) -> int:
    code = (
        "from sqlalchemy import text; from app.core.db import engine; "
        "conn=engine.connect(); "
        "status=conn.execute(text(\"SHOW GLOBAL STATUS LIKE 'Threads_connected'\")).one(); "
        "conn.close(); print(status[1])"
    )
    return int(live.compose("exec", "-T", "backend", "python", "-c", code))


def get_resources(live, remote, workers):
    boxes = aio_ids(remote.state)
    stats = ""
    try:
        stats = docker(
            "stats", "--no-stream", "--format", "{{json .}}", *workers, *boxes
        )
    except RuntimeError:
        # AIO may terminate while Docker obtains a stats snapshot.
        pass
    return {
        "at": time(),
        "aio": len(boxes),
        "stats": [json.loads(item) for item in stats.splitlines() if item],
        "redis_memory_bytes": (live.progress_observer.info("memory")["used_memory"]),
        "mysql_connections": read_mysql_connections(live),
    }


def read_frames(api, path, user):
    events, accepted, ids, reconnects = [], [], set(), 0
    cursor = None
    for attempt in range(4):
        timestamps = []

        def observe(row, *, timestamps=timestamps, attempt=attempt):
            timestamps.append(datetime.now(UTC))
            return not attempt and row["data"].get("stage") == "skill_loaded"

        received = read_session(api, path, user.headers, after=cursor, stop_at=observe)
        for row, at in zip(received, timestamps, strict=True):
            if row.get("id"):
                cursor = row["id"]
            data = row["data"]
            if row["event"] != "progress":
                continue
            key = data.get("event_key") or row.get("id")
            assert key not in ids
            ids.add(key)
            accepted.append(row)
            if data.get("stage") in STAGES:
                events.append(
                    (at - datetime.fromisoformat(data["at"])).total_seconds() * 1000
                )
        if accepted and accepted[-1]["data"]["stage"] in {
            "task_succeeded",
            "task_failed",
        }:
            break
        reconnects += 1
    assert accepted[-1]["data"]["stage"] in {"task_succeeded", "task_failed"}
    return {
        "reconnects": reconnects,
        "frames": accepted,
        "gateway_event_ages_ms": events,
    }


def max_overlap(intervals) -> int:
    edges = [(a, 1) for a, _ in intervals] + [(b, -1) for _, b in intervals]
    count = peak = 0
    for _, delta in sorted(edges):
        count += delta
        peak = max(count, peak)
    return peak


def seconds(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def collect_results(api, internal, live, remote, users, size, slots):
    keys = [task(api, user, group=True) for user in users[:size]]
    paths = [f"{API}/tasks/{key}" for key in keys]
    start = time()
    barrier = Barrier(size)

    def submit(path, user):
        barrier.wait(timeout=10)
        entered = time()
        result = api.post(path + "/run", headers=user.headers)
        return {
            "status": result.status_code,
            "ack_ms": (time() - entered) * 1000,
            "detail": result.json().get("detail")
            if result.status_code != 202
            else None,
        }

    with ThreadPoolExecutor(max_workers=size) as pool:
        submissions = [
            pool.submit(submit, path, user)
            for path, user in zip(paths, users, strict=False)
        ]
        accepted = [future.result() for future in submissions]

    size_accepted = sum(row["status"] == 202 for row in accepted)
    assert size_accepted
    watched = next(i for i, item in enumerate(accepted) if item["status"] == 202)
    pending = {i for i, item in enumerate(accepted) if item["status"] == 202}
    workers = live.compose("ps", "-q", "worker").splitlines()
    samples, rows = [], {}
    with ThreadPoolExecutor(max_workers=1) as pool:
        watcher = pool.submit(read_frames, api, paths[watched], users[watched])
        end = monotonic() + 240
        while pending and monotonic() < end:
            for index in sorted(pending):
                response = api.get(paths[index], headers=users[index].headers)
                response.raise_for_status()
                row = response.json()
                if row["status"] in TERMINAL:
                    rows[index] = row
                    pending.remove(index)
            if pending:
                samples.append(get_resources(live, remote, workers))
                sleep(0.25)
        if pending:
            pytest.fail(f"Accepted tasks did not finish within 240s: {sorted(pending)}")
        sse = watcher.result(timeout=15)

    done = time()
    runtime_state, run_windows, aio_windows = [], [], []
    for index, row in sorted(rows.items()):
        key, user = keys[index], users[index]
        threads = internal.get(
            f"/api/threads/{key}/runs", headers=remote.headers(user.id)
        )
        runs = threads.json() if threads.is_success else []
        if row["status"] == "succeeded":
            assert len(runs) == 1
            assert internals_ok(api, paths[index], user)
        remote_run = runs[0] if len(runs) == 1 else None
        if remote_run:
            run_windows.append(
                (seconds(remote_run["created_at"]), seconds(remote_run["updated_at"]))
            )
            history = internal.get(
                f"/api/dataagent/v1/threads/{key}/runs/{remote_run['run_id']}/progress",
                headers=remote.headers(user.id),
            )
            events = history.json().get("events", []) if history.is_success else []
            openings = [
                seconds(event["at"])
                for event in events
                if event["stage"] == "sandbox_acquired"
            ]
            closures = [
                seconds(event["at"])
                for event in events
                if event["stage"] == "sandbox_released"
            ]
            aio_windows.extend(zip(openings, closures, strict=False))
        runtime_state.append(
            {
                "task": str(key),
                "owner": str(user.id),
                "status": row["status"],
                "queue_seconds": seconds(row["execution_started_at"])
                - seconds(row["queued_at"]),
                "execution_seconds": seconds(row["finished_at"])
                - seconds(row["execution_started_at"]),
                "end_to_end_seconds": seconds(row["finished_at"])
                - seconds(row["queued_at"]),
                "started": row["execution_started_at"],
                "finished": row["finished_at"],
                "failure": row.get("error_message"),
                "run": remote_run["run_id"] if remote_run else None,
            }
        )
    core = (remote.state / "gateway.log").read_text(encoding="utf-8")
    sqlite = [
        record
        for line in core.splitlines()
        if line.startswith("R5_SQLITE ")
        and start
        <= (record := json.loads(line.removeprefix("R5_SQLITE ")))["at"]
        <= done
    ]
    assert sqlite, "SQLite instrumentation did not run"
    relevant = [
        line
        for line in live.logs("worker").splitlines()
        if "event=analysis_claimed " in line
        and any(f"task_id={key}" in line for key in keys)
    ]
    amounts = [item["elapsed_ms"] for item in sqlite]
    successful = sum(row["status"] == "succeeded" for row in runtime_state)
    elapsed = done - start
    query_count = sum(
        1
        for line in core.splitlines()
        if "/progress?after_seq=" in line
        and any(f"/threads/{key}/" in line for key in keys)
    )
    return {
        "slots": slots,
        "submitted": size,
        "accepted": size_accepted,
        "successful": successful,
        "batch_seconds": elapsed,
        "throughput_per_minute": successful / elapsed * 60,
        "lease_peak": max_overlap(
            [
                (seconds(row["started"]), seconds(row["finished"]))
                for row in runtime_state
            ]
        ),
        "remote_run_interval_peak": max_overlap(run_windows),
        "aio_telemetry_peak": max_overlap(aio_windows),
        "aio_docker_peak": max((item["aio"] for item in samples), default=0),
        "worker_nodes": sorted(
            {re.search(r"worker_node=(\S+)", line)[1] for line in relevant}
        ),
        "api": accepted,
        "tasks": runtime_state,
        "resource_samples": samples,
        "gateway_progress_queries": query_count,
        "sqlite_write_operations": len(amounts),
        "sqlite_latency_p50_ms": median(amounts),
        "sqlite_latency_p95_ms": quantiles(amounts, n=100, method="inclusive")[94]
        if len(amounts) > 1
        else amounts[0],
        "sqlite_latency_max_ms": max(amounts),
        "sqlite_lock_errors": sum(item["locked"] for item in sqlite),
        "sse": sse,
    }


def internals_ok(api, path, user):
    return (
        api.get(path + "/result", headers=user.headers).is_success
        and api.get(path + "/artifacts/result.json", headers=user.headers).is_success
    )


def test_capacity_matrix_against_real_offline_gateway(tmp_path: Path):
    slots_to_test, loads = {
        "stable": ((1, 2), (1, 2, 4, 8)),
        "four": ((4,), (1, 2, 4, 8)),
        "four-burst": ((4,), (8,)),
        "full": ((1, 2, 4), (1, 2, 4, 8)),
    }[os.getenv("R5_BENCHMARK_PROFILE", "stable")]
    data = []
    with gateway(tmp_path, sqlite_probe=True) as remote:
        for slots in slots_to_test:
            if (
                slots == 4
                and int(docker("info", "--format", "{{.MemTotal}}")) < 6 * 1024**3
            ):
                (tmp_path / "skipped-four.txt").write_text(
                    "Docker memory below 6 GiB", encoding="utf-8"
                )
                pytest.skip(
                    "Four-slot experiment needs at least 6 GiB of Docker memory"
                )
            root = tmp_path / str(slots)
            root.mkdir()
            with (
                stack(
                    root,
                    remote=remote,
                    production_queue=True,
                    extra_env=CONFIG | {"ANALYSIS_EXECUTION_LIMIT": str(slots)},
                    services={
                        "worker": {
                            "image": IMAGE,
                            "cpus": 2 / slots,
                            "mem_limit": f"{1536 // slots}m",
                        }
                    },
                ) as live,
                httpx.Client(base_url=live.base, trust_env=False, timeout=110) as api,
                httpx.Client(
                    base_url=GATEWAY_URL, trust_env=False, timeout=8
                ) as internal,
            ):
                users = [owner(api) for _ in range(8)]
                live.compose(
                    "up", "-d", "--scale", f"worker={slots}", "worker", "publisher"
                )
                try:
                    for size in loads:
                        result = collect_results(
                            api, internal, live, remote, users, size, slots
                        )
                        data.append(result)
                        try:
                            assert result["lease_peak"] <= slots
                            assert result["accepted"] == result["successful"] == size
                            until(lambda: held(live) == 0, 18)
                        finally:
                            result["remaining_remote_reservations"] = held(live)
                            (tmp_path / "matrix.json").write_text(
                                json.dumps(data, indent=2), encoding="utf-8"
                            )
                finally:
                    (root / "worker.log").write_text(
                        live.logs("worker"), encoding="utf-8"
                    )
    peaks = {
        row["slots"]: max(
            other["remote_run_interval_peak"]
            for other in data
            if other["slots"] == row["slots"]
        )
        for row in data
    }
    assert all(peaks[slots] == slots for slots in slots_to_test if slots in peaks)
