"""Outbox proof with real API, MySQL, Redis and terminated publisher processes."""

import os
from pathlib import Path
from time import sleep

import httpx
import pytest

from tests_redis.r3_support import API, owner, stack, task

pytestmark = pytest.mark.skipif(
    os.getenv("R3_DOCKER_TESTS") != "1", reason="Opt in to the disposable Docker stack."
)

PRODUCER = """
import os, signal, sys
from app.core.config import settings
from app.core.task_queue import create_celery
from app.services import outbox

def kill(*_args, **_kwargs):
    os.kill(os.getpid(), signal.SIGKILL)

mode = sys.argv[1]
if mode == "before":
    outbox.publish_analysis = kill
if mode == "after":
    outbox.confirm_publication = kill
with create_celery(settings) as app:
    assert outbox.publish_next(app)
"""


def test_atomic_admission_and_two_publication_crash_windows(tmp_path: Path) -> None:
    with (
        stack(
            tmp_path,
            extra_env={"ANALYSIS_EXECUTION": "celery", "ANALYSIS_QUEUE_LIMIT": "2"},
            worker_override={"command": ["sleep", "60"]},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=12) as api,
    ):
        account = owner(api)
        first, second, third = (task(api, account) for _ in range(3))
        for target in (first, second):
            accepted = api.post(f"{API}/tasks/{target}/run", headers=account.headers)
            assert accepted.status_code == 202, accepted.text
            assert accepted.json()["status"] == "running"
            assert accepted.json()["queued_at"]
            assert "execution_started_at" not in accepted.json()
        refused = api.post(f"{API}/tasks/{third}/run", headers=account.headers)
        assert refused.status_code == 429
        assert (
            api.get(f"{API}/tasks/{third}", headers=account.headers).json()["status"]
            == "pending"
        )
        assert (
            api.post(f"{API}/tasks/{first}/run", headers=account.headers).status_code
            == 409
        )
        key = live.deployment.config.broker_prefix + "analysis"
        assert live.observer.llen(key) == 0
        live.compose("kill", "backend")
        live.compose("up", "-d", "--wait", "--wait-timeout", "35", "backend")
        code = (
            "from app.core.db import engine; from app.models import AnalysisOutbox; "
            "from sqlmodel import Session, select; "
            "s=Session(engine); print(len(s.exec(select(AnalysisOutbox)).all())); s.close()"
        )
        assert live.compose("exec", "-T", "backend", "python", "-c", code) == "2"

        def producer(mode: str) -> None:
            live.compose(
                "run", "--rm", "--no-deps", "worker", "python", "-c", PRODUCER, mode
            )

        with pytest.raises(RuntimeError, match="exit 137"):
            producer("before")
        assert live.observer.llen(key) == 0
        with pytest.raises(RuntimeError, match="exit 137"):
            producer("after")
        assert live.observer.llen(key) == 1
        sleep(12.2)
        producer("normal")
        producer("normal")
        assert live.observer.llen(key) == 3
        code = (
            "from app.core.db import engine; from app.models import AnalysisOutbox; "
            "from sqlmodel import Session, select; s=Session(engine); "
            "print(sorted((r.attempts, r.published_at is not None, r.claim_token is None) for r in "
            "s.exec(select(AnalysisOutbox)).all())); s.close()"
        )
        assert (
            live.compose("exec", "-T", "backend", "python", "-c", code)
            == "[(2, True, True), (2, True, True)]"
        )
