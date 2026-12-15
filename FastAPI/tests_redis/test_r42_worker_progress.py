"""A production prefork worker populates the task stream, without an SSE subscriber."""

import os
from pathlib import Path

import httpx
import pytest
from app.core.redis import create_sync_client
from app.services.progress_store import Event, ProgressStore

from tests_redis.r3_support import API, gateway, owner, stack, task, until

pytestmark = pytest.mark.skipif(
    os.getenv("R4_DOCKER_TESTS") != "1", reason="Docker acceptance only."
)


def test_worker_projects_the_gateway_once_without_subscribers(tmp_path: Path):
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            extra_env={"PROGRESS_STREAM_ENABLED": "true"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=12) as api,
        create_sync_client(live.deployment.config) as redis,
    ):
        account = owner(api)
        key = task(api, account, group=True)
        path = f"{API}/tasks/{key}"
        store = ProgressStore(redis, live.deployment.config)
        live.compose("up", "-d", "publisher")
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        until(lambda: redis.xrange(store.key(key)))
        assert [
            Event.model_validate_json(row["p"]).stage
            for _, row in redis.xrange(store.key(key))
        ] == ["task_queued"]
        live.compose("up", "-d", "worker")

        def events():
            items = [
                Event.model_validate_json(row["p"])
                for _, row in redis.xrange(store.key(key))
            ]
            return items if items and items[-1].stage == "task_succeeded" else None

        items = until(events, 100)
        stages = [event.stage for event in items]
        assert stages[:2] == ["task_queued", "task_started"]
        assert {
            "skill_loaded",
            "schema_checked",
            "tool_started",
            "artifacts_validated",
            "persisting",
        } <= set(stages)
        assert len({event.key for event in items}) == len(items)
        assert api.get(path + "/result", headers=account.headers).status_code == 200
        assert redis.pttl(store.key(key)) > 1_780_000
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
