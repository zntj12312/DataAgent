"""R4 business consistency across real Redis and worker failure windows."""

import json
import os
import re
import signal
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from time import sleep

import httpx
import pytest
from app.core.redis import create_sync_client
from app.services.progress_store import MAXLEN, Event, ProgressStore

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, task, until
from tests_redis.test_integration import docker
from tests_redis.test_r34_recovery import assert_record, fault_worker, marker
from tests_redis.test_r43_sse import frames, progress, read_session

pytestmark = pytest.mark.skipif(
    os.getenv("R4_DOCKER_TESTS") != "1", reason="Docker acceptance only."
)
ENABLED = {"PROGRESS_STREAM_ENABLED": "true"}


def matches(stage):
    return lambda row: row["data"].get("stage") == stage


def parsed(redis, store, key):
    return [
        Event.model_validate_json(data["p"]) for _, data in redis.xrange(store.key(key))
    ]


def has_gap(items, code):
    return any(
        item["event"] == "gap" and item["data"]["code"] == code for item in items
    )


def test_mysql_terminal_survives_sigkill_and_progress_write_rejection(tmp_path: Path):
    with (
        stack(
            tmp_path,
            production_queue=True,
            worker_override=fault_worker(),
            extra_env=ENABLED | {"R3_FAULT": "r4_after_commit"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=35) as api,
        create_sync_client(live.deployment.config) as redis,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        account = owner(api)
        store = ProgressStore(redis, live.deployment.config)
        live.compose("up", "-d", "publisher", "worker")
        key = task(api, account)
        path = f"{API}/tasks/{key}"
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        consumer = pool.submit(read_session, api, path, account.headers)
        until(lambda: _file_present(live, ".r3-r4_after_commit"))
        assert marker(live, "r4_after_commit")["task_id"] == str(key)
        ending = progress(consumer.result(timeout=25))[-1]
        assert ending["data"]["stage"] == "task_succeeded" and "id" not in ending
        assert "task_succeeded" not in {
            event.stage for event in parsed(redis, store, key)
        }
        assert_record(live, key, 1)
        assert api.get(path + "/report", headers=account.headers).status_code == 200

        failed_projection = task(api, account)
        next_path = f"{API}/tasks/{failed_projection}"
        # Force actual Redis WRONGTYPE for stream operations. The Broker keys remain valid.
        redis.set(store.key(failed_projection), "test-only fault", ex=90)
        assert api.post(next_path + "/run", headers=account.headers).status_code == 202
        result = read_session(api, next_path, account.headers)
        assert has_gap(result, "progress_store_unavailable")
        assert progress(result)[-1]["data"]["stage"] == "task_succeeded"
        assert (
            api.get(next_path + "/result", headers=account.headers).status_code == 200
        )
        assert_record(live, failed_projection, 1)
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")


def test_gateway_process_loss_keeps_stream_and_persisted_source_replay(tmp_path: Path):
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path, remote=remote, production_queue=True, extra_env=ENABLED
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=40) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=3) as gateway_api,
    ):
        account = owner(api)
        key = task(api, account, group=True)
        path = f"{API}/tasks/{key}"
        live.compose("up", "-d", "worker", "publisher")
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        first = read_session(
            api, path, account.headers, stop_at=matches("skill_loaded")
        )
        previous = progress(first)[-1]["id"]
        diag = api.get(path + "/diagnostics", headers=account.headers).json()
        run_id = diag["run_id"]
        assert run_id

        startup = (remote.state / "gateway.log").read_text(encoding="utf-8")
        match = re.search(r"Started server process \[(\d+)\]", startup)
        assert match is not None
        pid = int(match[1])
        if os.name == "nt":
            subprocess.run(
                ["taskkill.exe", "/F", "/PID", str(pid)],
                check=True,
                capture_output=True,
                timeout=15,
            )
        else:
            os.kill(pid, signal.SIGKILL)

        def listener_closed():
            try:
                gateway_api.get("/health/ready")
            except httpx.TransportError:
                return True
            return False

        until(listener_closed, 10)
        remaining = read_session(api, path, account.headers, after=previous)
        assert progress(remaining)[-1]["data"]["stage"] == "task_failed"
        offline = read_session(api, path, account.headers)
        assert any(
            frame["data"]["stage"] == "skill_loaded" for frame in progress(offline)
        )
        assert api.get(path + "/result", headers=account.headers).status_code == 409

        with gateway(tmp_path, prior=remote):
            persisted = gateway_api.get(
                f"/api/dataagent/v1/threads/{key}/runs/{run_id}/progress",
                headers=remote.headers(account.id),
            )
            assert persisted.status_code == 200
            assert any(
                event["stage"] == "skill_loaded" for event in persisted.json()["events"]
            )
            runs = gateway_api.get(
                f"/api/threads/{key}/runs", headers=remote.headers(account.id)
            )
            assert runs.status_code == 200
            assert [run["run_id"] for run in runs.json()] == [run_id]
        (tmp_path / "gateway-outage.json").write_text(
            json.dumps({"run_id": run_id, "sse_before": first, "sse_after": remaining}),
            encoding="utf-8",
        )


def _file_present(live, file):
    try:
        live.compose(
            "exec", "-T", "backend", "test", "-f", f"/app/storage/reports/{file}"
        )
    except RuntimeError:
        return False
    return True


def test_redis_connection_pool_pause_network_restart_trim_and_expiry(tmp_path: Path):
    with (
        stack(
            tmp_path,
            production_queue=True,
            worker_override=fault_worker(),
            extra_env=ENABLED
            | {"PROGRESS_STREAM_CONNECTIONS": "1", "R3_FAULT": "r4_hold"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=30) as api,
        create_sync_client(live.deployment.config) as redis,
    ):
        account = owner(api)
        key = task(api, account)
        path = f"{API}/tasks/{key}"
        store = ProgressStore(redis, live.deployment.config)
        live.compose("up", "-d", "publisher", "worker")
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        ready = read_session(
            api, path, account.headers, stop_at=matches("task_started")
        )
        previous = progress(ready)[-1]["id"]
        h = account.headers | {"Last-Event-ID": previous}

        with api.stream("GET", path + "/events", headers=h) as slow:
            assert slow.status_code == 200
            iterator = frames(slow.iter_lines())
            assert next(iterator)["event"] == "snapshot"
            until(
                lambda: any(
                    "b" in entry["flags"] and entry["cmd"] == "xread"
                    for entry in live.observer.client_list()
                ),
                5,
            )
            excess = read_session(
                api,
                path,
                account.headers,
                after=previous,
                stop_at=lambda row: row["event"] == "gap",
            )
            assert has_gap(excess, "progress_store_unavailable"), ("pool", excess)
        sleep(0.2)

        live.compose("pause", "redis")
        try:
            interrupted = read_session(
                api,
                path,
                account.headers,
                after=previous,
                stop_at=lambda row: row["event"] == "gap",
            )
            assert has_gap(interrupted, "progress_store_unavailable"), (
                "pause",
                interrupted,
            )
        finally:
            live.compose("unpause", "redis")
        until(lambda: redis.ping(), 5)
        assert len(parsed(redis, store, key)) == 2

        network = live.deployment.project + "_redis-private"
        container = live.deployment.container
        docker("network", "disconnect", network, container)
        try:
            interrupted = read_session(
                api,
                path,
                account.headers,
                after=previous,
                stop_at=lambda row: row["event"] == "gap",
            )
            assert has_gap(interrupted, "progress_store_unavailable"), (
                "network",
                interrupted,
            )
            assert api.get(path, headers=account.headers).json()["status"] == "running"
        finally:
            docker("network", "connect", "--alias", "redis", network, container)
        live.compose("kill", "redis")
        live.compose("up", "-d", "--wait", "redis")
        assert redis.ping()

        for seq in range(1, MAXLEN + 6):
            assert (
                store.append(
                    Event(
                        task_id=key,
                        generation=1,
                        source_seq=seq,
                        stage="skill_loaded",
                        at=datetime.now(UTC),
                    )
                )
                == "written"
            )
        assert len(redis.xrange(store.key(key))) == MAXLEN
        trimmed = read_session(
            api,
            path,
            account.headers,
            after=previous,
            stop_at=lambda row: row["event"] == "gap",
        )
        assert has_gap(trimmed, "history_unavailable") and trimmed[-1]["id"] == ""
        legacy = read_session(
            api,
            path,
            account.headers,
            after=f"{key.hex}:1",
            stop_at=lambda row: row["event"] == "gap",
        )
        assert has_gap(legacy, "legacy_cursor")

        last = redis.xrevrange(store.key(key), count=1)[0][0]
        original_flow = store.tail(key).flow
        redis.pexpire(store.key(key), 80)
        sleep(0.15)
        expired = read_session(
            api,
            path,
            account.headers,
            after=f"r4:{key.hex}:{original_flow}:{last}",
            stop_at=lambda row: row["event"] == "gap",
        )
        assert has_gap(expired, "history_unavailable")
        until(lambda: store.tail(key) and store.tail(key).flow != original_flow)
        live.compose(
            "exec", "-T", "backend", "touch", "/app/storage/reports/.r3-release"
        )
        tail = read_session(api, path, account.headers)
        assert progress(tail)[-1]["data"]["stage"] == "task_succeeded"
        assert_record(live, key, 1)
        (tmp_path / "backend.log").write_text(live.logs("backend"), encoding="utf-8")


def test_worker_exit_replays_same_gateway_run_in_new_generation(tmp_path: Path):
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            worker_override=fault_worker(),
            extra_env=ENABLED
            | {"R3_FAULT": "r4_remote", "ANALYSIS_LEASE_SECONDS": "6"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=90) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=10) as gateway_api,
        create_sync_client(live.deployment.config) as redis,
    ):
        account = owner(api)
        key = task(api, account, group=True)
        path = f"{API}/tasks/{key}"
        store = ProgressStore(redis, live.deployment.config)
        live.compose("up", "-d", "publisher", "worker")
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        first = read_session(
            api, path, account.headers, stop_at=matches("skill_loaded")
        )
        previous = progress(first)[-1]["id"]
        assert previous.startswith("r4:")
        rest = read_session(api, path, account.headers, after=previous)
        assert has_gap(rest, "execution_recovered")
        assert progress(rest)[-1]["data"]["stage"] == "task_succeeded"
        restarted = marker(live, "r4_remote")
        runs = gateway_api.get(
            f"/api/threads/{key}/runs", headers=remote.headers(account.id)
        )
        assert runs.status_code == 200
        (run,) = runs.json()
        assert run["run_id"] == restarted["run_id"]
        series = parsed(redis, store, key)
        assert {event.generation for event in series} == {1, 2}
        replayed = [event for event in series if event.generation == 2]
        assert {
            "skill_loaded",
            "schema_checked",
            "artifacts_validated",
            "task_succeeded",
        } <= {e.stage for e in replayed}
        assert len({event.key for event in replayed}) == len(replayed)
        stale = Event(
            task_id=key,
            generation=1,
            source_seq=200,
            stage="tool_started",
            at=datetime.now(UTC),
        )
        assert store.append(stale) == "stale"
        assert_record(live, key, 2)
        (tmp_path / "recovery.json").write_text(
            json.dumps({"first": first, "rest": rest, "run_id": run["run_id"]}),
            encoding="utf-8",
        )
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
