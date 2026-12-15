"""Compare the frozen and candidate containers using one measured workload."""

import json
import os
import re
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex
from threading import Barrier, Event, Thread
from time import monotonic, sleep, time
from uuid import uuid4

import httpx
import pytest

from tests_redis.r3_support import API, IMAGE, Owner, owner, stack, task
from tests_redis.test_integration import ROOT, docker
from tests_redis.test_r55_benchmark import max_overlap

pytestmark = pytest.mark.skipif(
    os.getenv("R6_BENCHMARK") != "1", reason="Runs the R6 Docker comparison"
)
BASE_IMAGE = os.getenv("R6_V10_IMAGE", "dataagent-r6-v10:local")
LOADS = (1, 2, 4, 8, 16)
CSV = (
    "date,category,amount\n"
    + "".join(
        f"2026-{i % 12 + 1:02d}-{i % 27 + 1:02d},C{i % 7},{i % 997 + 1}\n"
        for i in range(2048)
    )
).encode()
AUDIT_SQL = """
import json, os, platform
from importlib.metadata import version
from pathlib import Path
from sqlalchemy import text
from app.core.db import engine

with engine.connect() as conn:
    def rows(query):
        return [dict(row) for row in conn.execute(text(query)).mappings()]
    is_queue = bool(rows("SHOW TABLES LIKE 'analysis_outbox'"))
    extra = ", queue_generation, remote_capacity_held, execution_started_at" if is_queue else ""
    state = rows("SELECT id, user_id, status, started_at, finished_at, remote_execution" + extra + " FROM tasks")
    results = rows("SELECT task_id, report_path, count(*) AS row_count FROM analysis_results GROUP BY task_id, report_path")
    files = [str(path.relative_to(os.environ['REPORT_STORAGE_ROOT'])) for path in Path(os.environ['REPORT_STORAGE_ROOT']).rglob('*') if path.is_file()]
    outstanding = rows("SELECT count(*) AS size FROM analysis_outbox AS o JOIN tasks AS t ON o.task_id=t.id WHERE t.status='running'")[0]['size'] if is_queue else 0
    versions = dict(python=platform.python_version(), mysql=rows('SELECT VERSION() AS version')[0]['version'])
    if is_queue:
        versions.update(celery=version('celery'), redis_py=version('redis'))
    print(json.dumps(dict(tasks=state, results=results, files=files, outstanding=outstanding, versions=versions), default=str))
"""
SQL_SAMPLE = """
import json
from sqlalchemy import text
from app.core.db import engine

with engine.connect() as conn:
    def rows(query):
        return [tuple(row) for row in conn.execute(text(query))]
    print(json.dumps(dict(connections=int(rows("SHOW GLOBAL STATUS LIKE 'Threads_connected'")[0][1]), running=rows("SELECT user_id, count(*) FROM tasks WHERE status='running' GROUP BY user_id"))))
"""


def mock_service(**resources):
    probe = Path(__file__).with_name("r6_mock_probe").resolve().as_posix()
    return resources | {
        "volumes": [f"{probe}:/r6-probe:ro"],
        "environment": {"PYTHONPATH": "/app/backend:/r6-probe", "R6_MOCK_DELAY": "0.8"},
    }


@contextmanager
def frozen_stack(root: Path) -> Iterator:
    source = Path(
        os.getenv("R6_V10_SOURCE", str(ROOT / ".dataagent/r6-acceptance/v10"))
    ).resolve()
    project = "r6-v10-" + uuid4().hex[:10]
    db_password = token_hex(24)
    env = os.environ | {
        "COMPOSE_PROJECT_NAME": project,
        "COMPOSE_DISABLE_ENV_FILE": "true",
        "ANALYSIS_MAX_CONCURRENT": "2",
        "BACKEND_HOST_PORT": "0",
        "PROJECT_NAME": "R6 synthetic benchmark",
        "LOG_LEVEL": "INFO",
        "SECRET_KEY": token_hex(32),
        "FIRST_SUPERUSER": "admin@example.com",
        "FIRST_SUPERUSER_PASSWORD": token_hex(24),
        "MYSQL_DATABASE": "r6_test",
        "MYSQL_USER": "r6_test",
        "MYSQL_PASSWORD": db_password,
        "MYSQL_ROOT_PASSWORD": token_hex(24),
        "CONTAINER_DATABASE_URL": f"mysql+pymysql://r6_test:{db_password}@db:3306/r6_test",
        "SENTRY_DSN": "",
        "SMTP_HOST": "",
    }
    override = root / "compose-overlay.json"
    override.write_text(
        json.dumps(
            {
                "services": {
                    "db": {"cpus": 1.5, "mem_limit": "1024m"},
                    "prestart": {"image": BASE_IMAGE},
                    "backend": mock_service(
                        image=BASE_IMAGE, cpus=3, mem_limit="1792m"
                    ),
                }
            }
        ),
        encoding="utf-8",
    )
    args = (
        "compose",
        "-p",
        project,
        "-f",
        str(source / "compose.yml"),
        "-f",
        str(override),
    )

    def compose(*command):
        return docker(*args, *command, env=env)

    try:
        compose("up", "-d", "--wait", "--wait-timeout", "55", "backend")
        yield compose, "http://" + compose("port", "backend", "8000"), None
    finally:
        compose("down", "--volumes")


@contextmanager
def queue_stack(root, slots):
    with stack(
        root,
        production_queue=True,
        extra_env={
            "ANALYSIS_AGENT": "mock",
            "ANALYSIS_EXECUTION_LIMIT": str(slots),
            "ANALYSIS_USER_EXECUTION_LIMIT": "1",
            "ANALYSIS_QUEUE_LIMIT": "32",
            "ANALYSIS_WORKER_SLOTS": "1",
            "PROGRESS_STREAM_ENABLED": "true",
            "RATE_LIMIT_ENABLED": "false",
            "LOG_LEVEL": "INFO",
            "SENTRY_DSN": "",
            "SMTP_HOST": "",
        },
        services={
            "db": {"cpus": 1.5, "mem_limit": "1024m"},
            "backend": {
                "image": IMAGE,
                "pull_policy": "never",
                "cpus": 1,
                "mem_limit": "512m",
            },
            "publisher": {"image": IMAGE, "cpus": 0.5, "mem_limit": "256m"},
            "worker": mock_service(
                image=IMAGE, cpus=1.5 / slots, mem_limit=f"{1024 // slots}m"
            ),
        },
    ) as live:
        live.compose("up", "-d", "--scale", f"worker={slots}", "publisher", "worker")
        yield live.compose, live.base, live


def read_connection_sample(compose, live):
    data = json.loads(compose("exec", "-T", "backend", "python", "-c", SQL_SAMPLE))
    data["at"] = time()
    if live:
        data.update(
            redis_connections=live.progress_observer.info("clients")[
                "connected_clients"
            ],
            redis_memory=live.progress_observer.info("memory")["used_memory"],
        )
    return data


def resources(compose, live, groups, stop, samples):
    entries = {}
    for group in groups:
        entries.update((key, group) for key in compose("ps", "-q", group).splitlines())
    try:
        while not stop.is_set():
            raw = docker("stats", "--no-stream", "--format", "{{json .}}", *entries)
            counters = []
            for line in raw.splitlines():
                item = json.loads(line)
                role = next(
                    role for key, role in entries.items() if key.startswith(item["ID"])
                )
                counters.append(
                    {
                        "role": role,
                        "id": item["ID"],
                        "cpu": item["CPUPerc"],
                        "memory": item["MemUsage"],
                    }
                )
            samples.append(
                read_connection_sample(compose, live) | {"containers": counters}
            )
            stop.wait(1)
    except (KeyError, RuntimeError, StopIteration, ValueError) as error:
        samples.append({"at": time(), "error": str(error)})


def outcome(response):
    if response.status_code == 202:
        return "accepted"
    if response.status_code == 429:
        if response.headers.get("X-RateLimit-Scope"):
            return "rate_limit"
        return {
            "Analysis capacity is full": "execution_capacity",
            "Analysis queue is full": "queue_capacity",
        }.get(response.json().get("detail"), "unknown_429")
    return "unavailable" if response.status_code == 503 else "other_response"


def launch(api, path, user, barrier):
    barrier.wait(timeout=10)
    started, start_clock = time(), monotonic()
    try:
        response = api.post(path + "/run", headers=user.headers)
    except httpx.TransportError:
        return {
            "request_at": started,
            "request_clock": start_clock,
            "request_id": None,
            "http_status": 0,
            "outcome": "client_transport",
            "response_ms": (monotonic() - start_clock) * 1000,
        }
    return {
        "request_at": started,
        "request_clock": start_clock,
        "request_id": response.headers.get("X-Request-ID"),
        "http_status": response.status_code,
        "outcome": outcome(response),
        "response_ms": (monotonic() - start_clock) * 1000,
    }


def batch(api, users: list[Owner], *, width: int, waves: int = 1, spacing: float = 0):
    accounts = [users[index % len(users)] for index in range(width * waves)]
    keys = [task(api, account) for account in accounts]
    paths = [f"{API}/tasks/{key}" for key in keys]
    start_at = time()
    next_wave_at = monotonic()
    requests = []
    with ThreadPoolExecutor(max_workers=width) as pool:
        for offset in range(0, len(keys), width):
            sleep(max(0, next_wave_at - monotonic()))
            next_wave_at += spacing
            barrier = Barrier(width)
            work = [
                pool.submit(launch, api, paths[i], accounts[i], barrier)
                for i in range(offset, offset + width)
            ]
            requests.extend(future.result() for future in work)

    pending = set(range(len(keys)))
    deadline = monotonic() + max(70, width * waves * 2)
    while pending and monotonic() < deadline:
        for index in sorted(pending):
            response = api.get(paths[index], headers=accounts[index].headers)
            response.raise_for_status()
            state = response.json()
            status = state["status"]
            request = requests[index]
            if request["outcome"] != "accepted" or status in {"succeeded", "failed"}:
                pending.remove(index)
                request["state"] = {
                    field: state.get(field)
                    for field in (
                        "status",
                        "started_at",
                        "finished_at",
                        "queued_at",
                        "execution_started_at",
                    )
                }
                request["observed_e2e_ms"] = (
                    monotonic() - request["request_clock"]
                ) * 1000
        if pending:
            sleep(0.15)
    duration = time() - start_at
    for index, (key, account, request) in enumerate(
        zip(keys, accounts, requests, strict=True)
    ):
        request.update(
            task_id=str(key), owner_id=str(account.id), user_index=index % len(users)
        )
        if request.get("state", {}).get("status") == "succeeded":
            result = api.get(paths[index] + "/result", headers=account.headers)
            report = api.get(paths[index] + "/report", headers=account.headers)
            request["result_ok"] = (
                result.status_code == 200
                and result.json()["result_data"]["row_count"] == 2048
            )
            request["report_ok"] = report.status_code == 200 and bool(report.content)
        request.pop("request_clock")
    return {
        "width": width,
        "waves": waves,
        "at": start_at,
        "duration_seconds": duration,
        "requests": requests,
        "unfinished": sorted(pending),
    }


def finish_group(compose, live, groups, root, runs, samples, group, slots):
    logs = "\n".join(compose("logs", "--no-color", group) for group in groups)
    with (root / "service.log").open("w", encoding="utf-8") as file:
        file.write(logs)
    calls = [json.loads(match) for match in re.findall(r"R6_MOCK ({[^\n]+})", logs)]
    audit = json.loads(compose("exec", "-T", "backend", "python", "-c", AUDIT_SQL))
    audit.update(
        calls=calls, services=groups, samples=samples, group=group, slots=slots
    )
    if live:
        audit.update(
            broker_ready=live.observer.llen(
                live.deployment.config.broker_prefix + "analysis"
            ),
            broker_unacked=live.observer.hlen(
                live.deployment.config.broker_prefix + "unacked"
            ),
        )
        audit["versions"]["redis"] = live.progress_observer.info("server")[
            "redis_version"
        ]
    (root / "audit.json").write_text(json.dumps(audit, indent=2), encoding="utf-8")
    by_task = Counter(call["task_id"] for call in calls)
    results = Counter(row["task_id"] for row in audit["results"])
    files = Counter(audit["files"])
    rows = {row["id"]: row for row in audit["tasks"]}
    for run in runs:
        assert not run["unfinished"], run["unfinished"]
        for request in run["requests"]:
            key = request["task_id"]
            state = rows[key.replace("-", "")]
            assert state["remote_execution"] in (None, "null")
            if request["outcome"] == "accepted":
                assert request["state"]["status"] == state["status"] == "succeeded"
                assert (
                    request["result_ok"] and request["report_ok"] and by_task[key] == 1
                )
                assert results[state["id"]] == 1
                report_key = next(
                    result["report_path"]
                    for result in audit["results"]
                    if result["task_id"] == state["id"]
                )
                assert files[report_key] == 1
            else:
                assert live is None and request["outcome"] == "execution_capacity"
                assert (
                    state["status"] == "pending"
                    and by_task[key] == results[state["id"]] == 0
                )
    successful = sum(
        request["state"]["status"] == "succeeded"
        for run in runs
        for request in run["requests"]
    )
    assert len(calls) == len(audit["results"]) == len(audit["files"]) == successful
    assert all(row["row_count"] == 1 for row in audit["results"])
    assert (
        audit["outstanding"]
        == audit.get("broker_ready", 0)
        == audit.get("broker_unacked", 0)
        == 0
    )
    assert not any(
        row.get("remote_capacity_held") or row["status"] == "running"
        for row in rows.values()
    )
    assert any("containers" in sample for sample in samples), samples
    assert not [item for item in samples if "error" in item]
    return audit


def instant(value):
    timestamp = datetime.fromisoformat(value)
    return (
        timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)
    ).timestamp()


def check_concurrency(audit, slots, queue):
    calls = audit["calls"]
    assert max_overlap([(call["started"], call["finished"]) for call in calls]) == slots
    if queue:
        leases = [
            (instant(row["execution_started_at"]), instant(row["finished_at"]))
            for row in audit["tasks"]
            if row["execution_started_at"]
        ]
        assert max_overlap(leases) <= slots
        for owner_id in {call["owner_id"] for call in calls}:
            assert (
                max_overlap(
                    [
                        (call["started"], call["finished"])
                        for call in calls
                        if call["owner_id"] == owner_id
                    ]
                )
                == 1
            )


@pytest.mark.parametrize("group,slots", (("A", 2), ("B", 1), ("C", 2)))
def test_released_system_under_identical_mock_load(tmp_path, group, slots):
    smoke = os.getenv("R6_BENCHMARK_PROFILE", "full") == "smoke"
    rounds = 1 if smoke else 5
    widths = (2, 8) if smoke else LOADS
    deployment = (
        frozen_stack(tmp_path) if group == "A" else queue_stack(tmp_path, slots)
    )
    with (
        deployment as (compose, base, live),
        httpx.Client(base_url=base, trust_env=False, timeout=12) as api,
    ):
        accounts = [owner(api, csv=CSV) for _ in range(8)]
        groups = (
            ("backend", "db")
            if not live
            else ("backend", "db", "redis", "publisher", "worker")
        )
        samples, runs = [], []
        stop = Event()
        sampler = Thread(
            target=resources, args=(compose, live, groups, stop, samples), daemon=True
        )
        sampler.start()

        def measure(phase, number, width, **kwargs):
            run = batch(api, accounts, width=width, **kwargs) | {
                "phase": phase,
                "round": number,
            }
            runs.append(run)
            with (tmp_path / "rounds.jsonl").open("a", encoding="utf-8") as file:
                file.write(json.dumps(run) + "\n")

        try:
            measure("warmup", 0, 2)
            for number in range(rounds):
                for width in widths[number:] + widths[:number]:
                    measure("main", number + 1, width)
            if group == "C" and not smoke:
                measure("continuous", 1, 8, waves=12, spacing=4)
                sleep(5)
        finally:
            stop.set()
            sampler.join(timeout=66)
        audit = finish_group(
            compose, live, groups, tmp_path, runs, samples, group, slots
        )
        check_concurrency(audit, slots, live is not None)
