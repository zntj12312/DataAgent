"""Two real offline runs must overlap, remain isolated and retain their history."""

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import UUID

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, task, until
from tests_redis.test_integration import docker
from tests_redis.test_r34_recovery import assert_record, terminal
from tests_redis.test_r43_sse import progress, read_session

pytestmark = pytest.mark.skipif(
    os.getenv("R5_DOCKER_TESTS") != "1", reason="Uses Linux Docker and AIO"
)

CONFIG = {
    "ANALYSIS_EXECUTION_LIMIT": "2",
    "ANALYSIS_USER_EXECUTION_LIMIT": "1",
    "PROGRESS_STREAM_ENABLED": "true",
}

SAMPLES = (
    b"date,category,amount\n2026-01-01,Apples,10\n2026-02-01,Pears,20\n2026-02-02,Pears,30\n",
    b"date,category,amount\n2026-01-01,Bikes,17\n2026-02-01,Boards,21\n2026-02-02,Boards,38\n",
)


def held(live) -> int:
    code = (
        "from sqlmodel import Session,select; from app.models import AnalysisTask; "
        "from app.core.db import engine; s=Session(engine); "
        "print(len(s.exec(select(AnalysisTask.id).where(AnalysisTask.remote_capacity_held==True)).all())); s.close()"
    )
    return int(live.compose("exec", "-T", "backend", "python", "-c", code))


def aio_ids(state: Path) -> list[str]:
    return docker(
        "ps",
        "--filter",
        f"name=deerflow-a3-{state.name}",
        "--filter",
        "ancestor=ghcr.io/agent-infra/sandbox:1.11.0",
        "--format",
        "{{.ID}}",
    ).splitlines()


def test_two_gateway_runs_and_aios_overlap_with_distinct_outputs(tmp_path: Path):
    with (
        gateway(tmp_path) as remote,
        stack(tmp_path, remote=remote, production_queue=True, extra_env=CONFIG) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=100) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=5) as internal,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        users = [owner(api, csv=data) for data in SAMPLES]
        tasks = [task(api, user, group=True) for user in users]
        paths = [f"{API}/tasks/{key}" for key in tasks]
        live.compose("up", "-d", "--scale", "worker=2", "worker", "publisher")
        for path, user in zip(paths, users, strict=True):
            assert api.post(path + "/run", headers=user.headers).status_code == 202
        readers = [
            pool.submit(
                read_session,
                api,
                path,
                user.headers,
                stop_at=lambda row: row["data"].get("stage") == "skill_loaded",
            )
            for path, user in zip(paths, users, strict=True)
        ]

        def active_runs():
            active = [
                internal.get(
                    f"/api/threads/{key}/runs", headers=remote.headers(user.id)
                )
                for key, user in zip(tasks, users, strict=True)
            ]
            if not all(
                response.is_success and len(response.json()) == 1 for response in active
            ):
                return None
            runs = [response.json()[0] for response in active]
            return (
                runs
                if all(run["status"] in {"pending", "running"} for run in runs)
                else None
            )

        overlap = until(active_runs, 40)
        assert len({run["run_id"] for run in overlap}) == 2
        conflict = internal.post(
            f"/api/threads/{tasks[0]}/runs",
            headers=remote.headers(users[0].id)
            | {"Idempotency-Key": "r5-same-thread-conflict"},
            json={
                "assistant_id": "dataagent",
                "input": {
                    "messages": [
                        {"role": "user", "content": "synthetic conflict check"}
                    ]
                },
            },
        )
        assert conflict.status_code == 409, conflict.text
        both = until(
            lambda: ids if len(ids := aio_ids(remote.state)) == 2 else None, 25
        )
        limits = docker(
            "inspect",
            "--format",
            "{{.Id}} {{.HostConfig.Memory}} {{.HostConfig.NanoCpus}} {{.HostConfig.PidsLimit}} {{.HostConfig.NetworkMode}}",
            *both,
        ).splitlines()
        sandbox_stats = docker("stats", "--no-stream", "--format", "{{json .}}", *both)
        assert len(limits) == 2
        networks = {line.split()[-1] for line in limits}
        assert len(networks) == 2
        assert all(
            line.split()[1:4] == ["2147483648", "2000000000", "512"] for line in limits
        )
        assert docker(
            "network", "inspect", "--format", "{{.Internal}}", *networks
        ).splitlines() == ["true", "true"]

        for index, (path, user, key, start) in enumerate(
            zip(paths, users, tasks, readers, strict=True)
        ):
            before = start.result(timeout=90)
            assert progress(before)[-1]["data"]["stage"] == "skill_loaded"
            after = read_session(
                api, path, user.headers, after=progress(before)[-1]["id"]
            )
            received = progress(before + after)
            assert received[-1]["data"]["stage"] == "task_succeeded"
            assert len({frame["id"] for frame in received}) == len(received)
            assert all(frame["id"].startswith(f"r4:{key.hex}:") for frame in received)
            artifact = api.get(path + "/artifacts/result.json", headers=user.headers)
            assert artifact.is_success
            assert artifact.json()["input_sha256"] == sha256(SAMPLES[index]).hexdigest()
            assert (
                api.get(
                    path + "/artifacts/result.json", headers=users[1 - index].headers
                ).status_code
                == 404
            )
            assert (
                api.get(path + "/events", headers=users[1 - index].headers).status_code
                == 404
            )
            assert (
                internal.get(
                    f"/api/threads/{key}/runs",
                    headers=remote.headers(users[1 - index].id),
                ).status_code
                == 404
            )
            assert (
                until(lambda path=path, user=user: terminal(api, path, user.headers))[
                    "status"
                ]
                == "succeeded"
            )
            assert_record(live, key, 1)
        until(lambda: not aio_ids(remote.state))
        until(lambda: held(live) == 0, 20)
        with sqlite3.connect(
            (remote.state / "sqlite/deerflow.db").resolve().as_uri() + "?mode=ro",
            uri=True,
        ) as db:
            integrity = db.execute("PRAGMA quick_check").fetchone()
            assert integrity == ("ok",)
            assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            tables = [
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            ]
            persisted = []
            for key, run in zip(tasks, overlap, strict=True):
                checkpoints = db.execute(
                    "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", (str(key),)
                ).fetchone()[0]
                events, unique, first, last = db.execute(
                    "SELECT COUNT(*), COUNT(DISTINCT seq), MIN(seq), MAX(seq) "
                    "FROM run_events WHERE thread_id = ? AND run_id = ?",
                    (str(key), run["run_id"]),
                ).fetchone()
                assert checkpoints > 0 and events > 0
                assert events == unique == last - first + 1
                persisted.append(
                    {
                        "thread_id": str(key),
                        "checkpoints": checkpoints,
                        "run_events": events,
                    }
                )
        (tmp_path / "concurrency.json").write_text(
            json.dumps(
                {
                    "sample_at_utc": time(),
                    "task_ids": [str(key) for key in tasks],
                    "run_ids": [str(UUID(run["run_id"])) for run in overlap],
                    "run_statuses": [run["status"] for run in overlap],
                    "simultaneous_sandboxes": limits,
                    "sandbox_stats": sandbox_stats,
                    "same_thread_conflict_status": conflict.status_code,
                    "sqlite_tables": tables,
                    "sqlite_threads": persisted,
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
