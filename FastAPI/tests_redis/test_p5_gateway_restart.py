"""Kill only the offline Gateway during a real native P3 execution."""

import os
import re
import signal
import sqlite3
import subprocess
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from app.core.redis import create_sync_client
from app.services.progress_store import Event, ProgressStore

from tests_redis import r3_support
from tests_redis.r3_support import GATEWAY_URL, gateway, owner, stack, until
from tests_redis.test_integration import docker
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
    os.getenv("P5_DOCKER_TESTS") != "1",
    reason="Requires isolated Linux Docker services and offline DeerFlow",
)

# Lengthen the synthetic candidate to 3.5 seconds within the real operator's
# four-second limit so the host can observe the Linux container before the kill.
OFFLINE_MODEL = '''
from analysis.agent_contracts import STAGE
from analysis.offline import OfflineAnalysisModel

DELAY = """
from datetime import datetime, timedelta
until = datetime.now() + timedelta(seconds=3.5)
while datetime.now() < until:
    pass
"""

class SlowAnalysisModel(OfflineAnalysisModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        result = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        for call in result.generations[0].message.tool_calls:
            if call["name"] == STAGE:
                call["args"]["source"] = DELAY + call["args"]["source"]
        return result
'''


def configure_offline_probe(tmp_path, monkeypatch):
    monkeypatch.setenv("R3_P4_REPORTS", "1")
    (tmp_path / "p5_gateway_probe.py").write_text(OFFLINE_MODEL, encoding="utf-8")
    marker = 'body["sandbox"]["port"] = int(sys.argv[3])'
    assert marker in r3_support.GATEWAY_CODE
    monkeypatch.setattr(
        r3_support,
        "GATEWAY_CODE",
        r3_support.GATEWAY_CODE.replace(
            marker,
            marker
            + f"\nenv['PYTHONPATH'] = {str(tmp_path)!r} + os.pathsep + env['PYTHONPATH']"
            + """
for model in body["models"]:
    if model["use"] == "analysis.offline:OfflineAnalysisModel":
        model["use"] = "p5_gateway_probe:SlowAnalysisModel"
        break
else:
    raise RuntimeError("P3 offline fixture missing")
""",
            1,
        ),
    )


def process_id(logfile: Path) -> int:
    match = re.search(
        r"Started server process \[(\d+)\]", logfile.read_text(encoding="utf-8")
    )
    assert match is not None
    return int(match[1])


def checkpoint_snapshot(remote, job_id):
    database = remote.state / "sqlite/deerflow.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        runs = db.execute(
            "SELECT run_id, status FROM runs WHERE thread_id = ?", (job_id,)
        ).fetchall()
        checkpoints = {
            checkpoint: sha256(blob).hexdigest()
            for checkpoint, blob in db.execute(
                "SELECT checkpoint_id, checkpoint FROM checkpoints "
                "WHERE thread_id = ? AND checkpoint_ns = '' ORDER BY checkpoint_id",
                (job_id,),
            )
        }
        return runs, checkpoints


def attempt_container(attempt_id, *, include_stopped=False):
    scope = ["--all"] if include_stopped else []
    return docker(
        "container",
        "ls",
        *scope,
        "--no-trunc",
        "--filter",
        f"label=io.dataagent.p2.attempt={UUID(attempt_id).hex}",
        "--filter",
        "label=io.dataagent.p2.mode=operator",
        "--format",
        "{{.ID}}",
    ).splitlines()


def test_gateway_only_hard_kill_during_native_analysis(tmp_path, monkeypatch):
    configure_offline_probe(tmp_path, monkeypatch)
    record = tmp_path / "gateway-restart.json"
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            extra_env=CONFIG | {"WORKER_DATASET_MODE": "rw"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=35) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=3) as internal,
        create_sync_client(live.deployment.config) as redis,
    ):
        account = owner(api)
        live.compose("up", "-d", "publisher", "worker")
        worker = live.compose("ps", "-q", "worker")
        assert worker
        source = prepared(api, account)
        old_pid = process_id(remote.state / "gateway.log")
        receipt = analyze(api, account, source)
        job_id = receipt["job_id"]

        def active_attempt():
            try:
                journal = journal_state(remote, account, receipt)
            except sqlite3.OperationalError as error:
                if str(error) == "no such table: analysis":
                    return None
                raise
            if not journal or not journal["attempts"]:
                return None
            (attempt_id,) = journal["attempts"]
            status = journal["attempts"][attempt_id]["status"]
            assert status == "running", f"Attempt finished before the kill ({status})"
            runs, checkpoints = checkpoint_snapshot(remote, job_id)
            assert runs == [(journal["run_id"], "running")] and checkpoints
            containers = attempt_container(attempt_id)
            if containers:
                (container_id,) = containers
                return attempt_id, journal, checkpoints, container_id
            return None

        attempt_id, before, checkpoints, container_id = until(active_attempt, 45)
        if os.name == "nt":
            subprocess.run(
                ["taskkill.exe", "/F", "/PID", str(old_pid)],
                check=True,
                capture_output=True,
                timeout=10,
            )
        else:
            os.kill(old_pid, signal.SIGKILL)

        def listener_closed():
            try:
                internal.get("/health/ready")
            except httpx.TransportError:
                return True
            return False

        until(listener_closed, 10)
        run_id = before["run_id"]
        assert before["usage"]["executions"] == 1
        assert before["usage"]["submissions"] == 0 and not before["claims"]
        assert before["usage"]["model_calls"] == len(before["model_turns"]) > 0
        assert before["operations"][attempt_id]["finished_at"] is None
        details = {
            "fault": {
                "gateway_pid": old_pid,
                "attempt_id": attempt_id,
                "container_id": container_id,
            },
            "job_id": job_id,
            "run_id": run_id,
            "before": {
                "checkpoint_hashes": checkpoints,
                "attempt_status": before["attempts"][attempt_id]["status"],
                "attempt_operation": before["operations"][attempt_id],
                "journal": before["usage"],
            },
        }
        evidence(record, details)

        failed = completed(api, account, receipt, "failed")
        assert failed["failure_code"] == "gateway_unavailable"
        (offline,) = audit(live, receipt)["jobs"]
        assert offline["held"] is True and offline["run"] == run_id
        assert offline["status"] == "failed" and offline["generation"] == 1
        assert not any(
            offline[key]
            for key in ("plans", "attempts", "codes", "checks", "artifacts", "reports")
        )
        store = ProgressStore(redis, live.deployment.config)
        progress_key = store.key(UUID(job_id))

        def stream_stages():
            events = (
                Event.model_validate_json(value["p"])
                for _, value in redis.xrange(progress_key)
            )
            return [(event.generation, event.stage) for event in events]

        def redis_terminal():
            events = stream_stages()
            return events if (1, "task_failed") in events else None

        terminal_events = until(redis_terminal, 10)
        assert terminal_events in (
            [(1, "task_started"), (1, "task_failed")],
            [(1, "task_queued"), (1, "task_started"), (1, "task_failed")],
        )
        details["offline"] = {
            "job": failed,
            "database": offline,
            "redis": terminal_events,
        }
        evidence(record, details)

        with gateway(tmp_path, prior=remote):
            new_pid = process_id(remote.state / "gateway-restart.log")
            assert old_pid != new_pid
            (run,) = native_runs(internal, remote, account, receipt)
            assert run["run_id"] == run_id and run["status"] == "error"
            assert run["stop_reason"] == "orphan_recovered"

            def released():
                (job,) = audit(live, receipt)["jobs"]
                return job if job["held"] is False else None

            recovered = until(released, 45)
            assert recovered == offline | {"held": False}
            assert not attempt_container(attempt_id, include_stopped=True)
            assert not aio_ids(remote.state)
            after = journal_state(remote, account, receipt)
            assert after["retired_at"] is not None
            for key in (
                "run_id",
                "usage",
                "model_turns",
                "attempts",
                "operations",
                "claims",
            ):
                assert before[key] == after[key], key
            runs, after_checkpoints = checkpoint_snapshot(remote, job_id)
            assert runs == [(run_id, "error")]
            assert after_checkpoints == checkpoints
            assert stream_stages() == terminal_events
            assert live.compose("ps", "-q", "worker") == worker
            details["after"] = {
                "gateway_pid": new_pid,
                "run": {key: run[key] for key in ("run_id", "status", "stop_reason")},
                "database": recovered,
                "checkpoint_hashes": after_checkpoints,
                "attempt_status": after["attempts"][attempt_id]["status"],
                "attempt_operation": after["operations"][attempt_id],
                "journal": after["usage"],
                "retired": after["retired_at"],
                "isolated_container_removed": True,
            }
            evidence(record, details)
