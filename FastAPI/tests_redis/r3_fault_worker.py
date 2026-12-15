"""Acceptance-only crash injection. It terminates a real prefork child."""

import json
import os
import signal
from pathlib import Path
from time import monotonic, sleep

from app.core.config import settings
from app.core.db import engine
from app.models import AnalysisTask
from app.services import queue_worker
from app.services.dataset_storage import DatasetFile
from app.services.progress_store import TERMINAL_STAGES, ProgressStore
from app.services.task_runner import TaskRunner
from sqlmodel import Session

app = queue_worker.app
FAULT = os.environ["R3_FAULT"]
original_claim = queue_worker.claim_execution
original_persist = queue_worker.persist_remote
original_publish = DatasetFile.publish
original_run = TaskRunner.run
original_append = ProgressStore.append


def crash(stage, task_id=None, **fields):
    if FAULT != stage:
        return
    marker = settings.REPORT_STORAGE_ROOT / (".r3-" + stage)
    try:
        with marker.open("x", encoding="utf-8") as out:
            json.dump(
                {"stage": stage, "pid": os.getpid(), "task_id": str(task_id), **fields},
                out,
            )
            out.flush()
            os.fsync(out.fileno())
    except FileExistsError:
        return
    os.kill(os.getpid(), signal.SIGKILL)


def claim(task_id, generation):
    crash("before_claim", task_id, generation=generation)
    lease = original_claim(task_id, generation)
    if lease is not None:
        crash("after_claim", task_id, generation=generation, owner=str(lease.owner))
    return lease


def persist(task_id, owner_id, progress, **kwargs):
    original_persist(task_id, owner_id, progress, **kwargs)
    if progress.phase == "remote_submission" and progress.run_id is None:
        crash("remote_uncertain", task_id)
    if (
        progress.phase == "remote_execution"
        and progress.run_id
        and progress.status in {"pending", "running"}
    ):
        crash("remote_active", task_id, run_id=str(progress.run_id))


def publish(self, temporary: Path):
    original_publish(self, temporary)
    crash("after_file", file=self.live.name)


def execute(self, task_id):
    if FAULT in {"hold", "r4_hold", "r5_probe_hold"}:
        root = settings.REPORT_STORAGE_ROOT
        if FAULT == "r5_probe_hold":
            from socket import gethostname

            from app.core.redis import create_sync_client
            from sqlalchemy import text

            with engine.connect() as connection, create_sync_client(settings) as redis:
                sample = {
                    "node": gethostname(),
                    "pid": os.getpid(),
                    "mysql_connection_id": connection.scalar(
                        text("SELECT CONNECTION_ID()")
                    ),
                    "redis_connection_id": redis.client_id(),
                }
            (root / f".r5-pool-{task_id}").write_text(
                json.dumps(sample), encoding="utf-8"
            )
        (root / ".r3-hold").touch()
        end = monotonic() + (75 if FAULT == "r4_hold" else 45)
        while not (root / ".r3-release").is_file() and monotonic() < end:
            sleep(0.1)
    original_run(self, task_id)
    with Session(engine) as session:
        task = session.get(AnalysisTask, task_id)
        if task is not None and task.status == "succeeded":
            crash("r4_after_commit", task_id, generation=task.queue_generation)
            crash("after_commit", task_id, generation=task.queue_generation)


def append(self, progress, **kwargs):
    # Hold the final projection in this crash fixture until the real child dies.
    if FAULT == "r4_after_commit" and progress.stage in TERMINAL_STAGES:
        return "full"
    result = original_append(self, progress, **kwargs)
    if (
        FAULT == "r4_remote"
        and result == "written"
        and progress.stage == "skill_loaded"
    ):
        with Session(engine) as session:
            task = session.get(AnalysisTask, progress.task_id)
            tracking = task.remote_execution if task else None
        if tracking and tracking.get("run_id"):
            crash("r4_remote", progress.task_id, run_id=tracking["run_id"])
    return result


queue_worker.claim_execution = claim
queue_worker.persist_remote = persist
DatasetFile.publish = publish
TaskRunner.run = execute
ProgressStore.append = append
