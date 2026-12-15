"""Exercise the R3 fences and durable queue with multiple Worker replicas."""

import json
import os
import re
import signal
import subprocess
from pathlib import Path
from shutil import copyfile
from time import monotonic, sleep
from uuid import UUID

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, task, until
from tests_redis.test_integration import docker
from tests_redis.test_r34_recovery import assert_record, fault_worker, terminal
from tests_redis.test_r43_sse import progress, read_session
from tests_redis.test_r53_parallel import CONFIG, aio_ids, held

pytestmark = pytest.mark.skipif(
    os.getenv("R5_DOCKER_TESTS") != "1", reason="Uses real containers"
)


def container_for(live, key: UUID) -> str:
    def claimed():
        match = re.search(
            rf"event=analysis_claimed [^\n]+task_id={key} [^\n]+worker_node=(\S+)",
            live.logs("worker"),
        )
        return match[1] if match else None

    hostname = until(claimed, 35)
    ids = live.compose("ps", "-q", "worker").splitlines()
    matches = [
        cid
        for cid in ids
        if docker("inspect", "--format", "{{.Config.Hostname}}", cid) == hostname
    ]
    return matches[0]


def queue_all(api, accounts, *, grouped=False):
    keys = [task(api, account, group=grouped) for account in accounts]
    for key, account in zip(keys, accounts, strict=True):
        assert (
            api.post(f"{API}/tasks/{key}/run", headers=account.headers).status_code
            == 202
        )
    return keys


def wait_result(api, key, account):
    row = until(lambda: terminal(api, f"{API}/tasks/{key}", account.headers), 110)
    assert row["status"] == "succeeded", row
    return row


def send_duplicate(live, key, generation=1):
    code = (
        "from uuid import UUID; from app.core.config import settings;"
        "from app.core.task_queue import create_celery,publish_analysis;"
        f"app=create_celery(settings); key=UUID('{key}'); "
        f"publish_analysis(app,key,{generation}); publish_analysis(app,key,{generation}); app.close()"
    )
    live.compose("exec", "-T", "worker", "python", "-c", code)


def test_worker_broker_publisher_and_api_exit_preserve_other_workers(tmp_path: Path):
    with (
        stack(
            tmp_path,
            production_queue=True,
            worker_override=fault_worker(),
            extra_env=CONFIG | {"ANALYSIS_LEASE_SECONDS": "6", "R3_FAULT": "r4_hold"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=15) as api,
    ):
        users = [owner(api) for _ in range(3)]
        live.compose("up", "-d", "--scale", "worker=3", "worker")
        keys = queue_all(api, users)
        send_duplicate(live, keys[0])
        worker = container_for(live, keys[0])
        until(lambda: "event=analysis_message_skipped" in live.logs("worker"))
        live.compose("up", "-d", "publisher")

        def peers():
            log = live.logs("worker")
            return [
                index
                for index in (1, 2)
                if re.search(
                    rf"event=analysis_claimed [^\n]+task_id={keys[index]}", log
                )
            ]

        try:
            (peer,) = until(peers, 35)
            survivor = container_for(live, keys[peer])
            assert survivor != worker
            pending = 3 - peer
            waiting = api.get(
                f"{API}/tasks/{keys[pending]}", headers=users[pending].headers
            ).json()
            assert (
                waiting["status"] == "running" and "execution_started_at" not in waiting
            )
        finally:
            (tmp_path / "before-outage-worker.log").write_text(
                live.logs("worker"), encoding="utf-8"
            )
            (tmp_path / "before-outage-publisher.log").write_text(
                live.logs("publisher"), encoding="utf-8"
            )
        (tmp_path / "claimed-order.json").write_text(
            json.dumps({"accepted_order": [str(key) for key in keys], "peer": peer}),
            encoding="utf-8",
        )

        docker("kill", worker)
        live.compose("kill", "publisher", "redis", "backend")
        live.compose("up", "-d", "--wait", "backend", "redis")
        api.base_url = "http://" + live.compose("port", "backend", "8000")
        survived = api.get(
            f"{API}/tasks/{keys[peer]}", headers=users[peer].headers
        ).json()
        assert survived["status"] == "running" and survived["execution_started_at"]
        live.compose("up", "-d", "publisher")
        live.compose(
            "exec", "-T", "backend", "touch", "/app/storage/reports/.r3-release"
        )
        for key, user, generation in zip(keys, users, (2, 1, 1), strict=True):
            wait_result(api, key, user)
            assert_record(live, key, generation)
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")


def test_remote_queue_drains_while_api_is_stopped(tmp_path: Path):
    state = """
import json, sys
from uuid import UUID
from sqlmodel import Session
from app.core.db import engine
from app.models import AnalysisTask

with Session(engine) as session:
    rows = [session.get(AnalysisTask, UUID(key)) for key in sys.argv[1:]]
    print(json.dumps([(row.status, row.remote_capacity_held) for row in rows]))
"""
    with (
        gateway(tmp_path) as remote,
        stack(tmp_path, remote=remote, production_queue=True, extra_env=CONFIG) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=12) as api,
    ):
        first, second = owner(api), owner(api)
        users = (first, second, first)
        keys = queue_all(api, users, grouped=True)
        live.compose("kill", "backend")
        live.compose("up", "-d", "--scale", "worker=2", "publisher", "worker")

        def database_snapshot():
            return json.loads(
                live.compose(
                    "exec", "-T", "worker", "python", "-c", state, *map(str, keys)
                )
            )

        def finished():
            current = database_snapshot()
            return current if current == [["succeeded", False]] * len(keys) else None

        try:
            snapshot = until(finished, 65)
        finally:
            (tmp_path / "api-outage-capacity.json").write_text(
                json.dumps(database_snapshot()), encoding="utf-8"
            )
            (tmp_path / "publisher.log").write_text(
                live.logs("publisher"), encoding="utf-8"
            )
        assert len(snapshot) == 3
        live.compose("up", "-d", "--wait", "backend")
        api.base_url = "http://" + live.compose("port", "backend", "8000")
        for user, key in zip(users, keys, strict=True):
            assert_record(live, key, 1)
            assert api.get(
                f"{API}/tasks/{key}/artifacts/result.json", headers=user.headers
            ).is_success


def test_gateway_crash_keeps_uncertain_reservations_across_workers(tmp_path: Path):
    with (
        gateway(tmp_path) as remote,
        stack(tmp_path, remote=remote, production_queue=True, extra_env=CONFIG) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=15) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=3) as internal,
    ):
        users = [owner(api) for _ in range(3)]
        live.compose("up", "-d", "--scale", "worker=3", "worker", "publisher")
        keys = queue_all(api, users[:2], grouped=True)

        def active():
            statuses = [
                internal.get(
                    f"/api/threads/{key}/runs", headers=remote.headers(user.id)
                )
                for key, user in zip(keys, users, strict=False)
            ]
            if any(not res.is_success for res in statuses):
                return None
            runs = [run for res in statuses for run in res.json()]
            return (
                runs
                if len(runs) == 2
                and all(run["status"] in {"pending", "running"} for run in runs)
                else None
            )

        original = until(active, 35)
        verify_operations = os.getenv("R6_RECOVERY_OPS") == "1"
        if verify_operations:
            scoped = until(
                lambda: ids if len(ids := aio_ids(remote.state)) == 2 else None,
                25,
            )
            networks = docker(
                "inspect", "--format", "{{.HostConfig.NetworkMode}}", *scoped
            ).splitlines()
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
        for key, user in zip(keys, users, strict=False):
            row = until(
                lambda key=key, user=user: terminal(
                    api, f"{API}/tasks/{key}", user.headers
                ),
                40,
            )
            assert row["status"] == "failed"
        assert held(live) == 2
        (waiting,) = queue_all(api, users[2:], grouped=True)
        with gateway(tmp_path, prior=remote):
            for key, user, run in zip(keys, users[:2], original, strict=True):
                result = internal.get(
                    f"/api/threads/{key}/runs", headers=remote.headers(user.id)
                )
                assert result.is_success and [
                    item["run_id"] for item in result.json()
                ] == [run["run_id"]]
            if verify_operations:
                # A restarted provider may adopt orphaned containers into its warm pool.
                warm_pool_aio = len(aio_ids(remote.state))
            else:
                until(lambda: not aio_ids(remote.state))
            row = api.get(f"{API}/tasks/{waiting}", headers=users[2].headers).json()
            assert row["status"] == "running" and "execution_started_at" not in row
            assert held(live) == 2
        recovered = {}
        if verify_operations:
            copyfile(
                remote.state / "gateway-restart.log",
                tmp_path / "gateway-after-crash.log",
            )
            live.compose("stop", "worker", "publisher")
            with pytest.raises(httpx.TransportError):
                internal.get("/health/ready")
            assert not aio_ids(remote.state)
            current_networks = docker("network", "ls", "--format", "{{.Name}}")
            assert all(
                network not in current_networks.splitlines() for network in networks
            )
            repair = """
import json, sys
from uuid import UUID
from sqlmodel import Session
from app.core.db import engine
from app.models import AnalysisTask

with Session(engine) as session:
    cleared = []
    for key in sorted(sys.argv[1:]):
        row = session.get(AnalysisTask, UUID(key), with_for_update=True)
        assert row.status == 'failed' and row.queue_generation == 1 and row.remote_capacity_held
        row.remote_capacity_held = False
        cleared.append(key)
    session.commit()
    print(json.dumps(cleared))
"""
            cleared = json.loads(
                live.compose(
                    "exec", "-T", "backend", "python", "-c", repair, *map(str, keys)
                )
            )
            assert set(cleared) == {str(key) for key in keys}
            assert held(live) == 0
            with gateway(tmp_path, prior=remote):
                live.compose("up", "-d", "--scale", "worker=2", "worker", "publisher")
                wait_result(api, waiting, users[2])
                assert_record(live, waiting, 1)
                until(lambda: held(live) == 0, 20)
                for key, user, run in zip(keys, users[:2], original, strict=True):
                    assert (
                        api.get(f"{API}/tasks/{key}", headers=user.headers).json()[
                            "status"
                        ]
                        == "failed"
                    )
                    persisted = internal.get(
                        f"/api/threads/{key}/runs", headers=remote.headers(user.id)
                    )
                    assert persisted.is_success and [
                        item["run_id"] for item in persisted.json()
                    ] == [run["run_id"]]
                resumed = internal.get(
                    f"/api/threads/{waiting}/runs", headers=remote.headers(users[2].id)
                )
                (new_run,) = resumed.json()
                recovered = {
                    "released_by_operator": cleared,
                    "new_run": new_run["run_id"],
                    "final_remote_holds": held(live),
                    "aio_after_gateway_restart": warm_pool_aio,
                    "scoped_aio_and_networks_absent_before_release": True,
                }
        (tmp_path / "gateway-outage.json").write_text(
            json.dumps(
                {
                    "original_runs": [run["run_id"] for run in original],
                    "waiting": str(waiting),
                    "retained_reservations": 2,
                    "operator_recovery": recovered,
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / "publisher.log").write_text(
            live.logs("publisher"), encoding="utf-8"
        )


def test_expired_live_worker_cannot_replace_remote_run_or_write_artifacts(
    tmp_path: Path,
):
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            extra_env=CONFIG | {"ANALYSIS_LEASE_SECONDS": "6"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=105) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=6) as internal,
    ):
        users = [owner(api) for _ in range(3)]
        live.compose("up", "-d", "--scale", "worker=3", "worker", "publisher")
        (initial,) = queue_all(api, users[:1], grouped=True)
        path = f"{API}/tasks/{initial}"
        old = container_for(live, initial)
        old_frames = read_session(
            api,
            path,
            users[0].headers,
            stop_at=lambda row: row["data"].get("stage") == "skill_loaded",
        )
        previous = progress(old_frames)[-1]["id"]
        original = internal.get(
            f"/api/threads/{initial}/runs", headers=remote.headers(users[0].id)
        ).json()[0]
        assert original["status"] == "running"

        docker("pause", old)
        snapshots = []
        try:
            other = queue_all(api, users[1:], grouped=True)
            end = monotonic() + 55
            while monotonic() < end:
                active = aio_ids(remote.state)
                snapshots.append(len(active))
                assert len(active) <= 2, active
                current = terminal(api, path, users[0].headers)
                if current is not None:
                    assert current["status"] == "succeeded"
                    break
                sleep(0.22)
            else:
                pytest.fail("replacement Worker did not complete the original Run")
            assert_record(live, initial, 2)
            (recovered,) = internal.get(
                f"/api/threads/{initial}/runs", headers=remote.headers(users[0].id)
            ).json()
            assert recovered["run_id"] == original["run_id"]
            before = api.get(path + "/artifacts/result.json", headers=users[0].headers)
            assert before.is_success
        finally:
            docker("unpause", old)
        until(lambda: "analysis_stale_execution_discarded" in live.logs("worker"), 25)
        assert (
            api.get(path + "/artifacts/result.json", headers=users[0].headers).content
            == before.content
        )
        assert_record(live, initial, 2)
        resumed = read_session(api, path, users[0].headers, after=previous)
        assert progress(resumed)[-1]["data"]["stage"] == "task_succeeded"
        for key, user in zip(other, users[1:], strict=True):
            wait_result(api, key, user)
            assert_record(live, key, 1)
        until(lambda: not aio_ids(remote.state))
        (tmp_path / "recovery.json").write_text(
            json.dumps(
                {
                    "run_id": original["run_id"],
                    "stale_container": old,
                    "active_aio_samples": snapshots,
                    "before_disconnect": old_frames,
                    "after_reconnect": resumed,
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
