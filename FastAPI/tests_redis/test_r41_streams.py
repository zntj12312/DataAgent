import asyncio
import os
from datetime import UTC, datetime
from time import sleep
from uuid import uuid4

import pytest
from app.core.redis import create_sync_client, progress_read_pool
from app.services.progress_store import Event, ProgressStore, StreamLimits
from redis.exceptions import NoPermissionError

from scripts.init_dataagent_redis import (
    create_profile,
    progress_selector,
    upgrade_progress_acl,
)
from tests_redis.test_integration import start_redis


def test_event_enforces_gateway_whitelist_and_payload_limit():
    task = uuid4()
    now = datetime.now(UTC)
    item = Event(task_id=task, generation=1, source_seq=9, stage="tool_started", at=now)
    assert item.key == "agent:9"
    with pytest.raises(ValueError):
        Event(task_id=task, generation=1, source_seq=10, stage="raw_prompt", at=now)
    with pytest.raises(ValueError):
        Event(
            task_id=task,
            generation=1,
            source_seq=10,
            stage="tool_started",
            at=now,
            tool="/host/secret",
        )
    with pytest.raises(ValueError):
        Event(task_id=task, generation=1, source_seq=2, stage="task_succeeded", at=now)


def test_progress_acl_upgrade_preserves_the_latest_profile(tmp_path):
    directory = tmp_path / "local"
    create_profile(directory, "local")
    original = directory / "users.acl"
    selector = " " + progress_selector("local")
    content = original.read_text(encoding="utf-8").replace(selector, "")
    latest = directory / "users-r3.acl"
    latest.write_text(content, encoding="utf-8")
    upgraded = upgrade_progress_acl(directory, "local")
    assert upgraded.name == "users-r4.acl"
    assert upgraded.read_text(encoding="utf-8").replace(selector, "") == content
    assert latest.read_text(encoding="utf-8") == content


@pytest.mark.skipif(os.getenv("R4_DOCKER_TESTS") != "1", reason="Redis Docker fixture")
def test_real_stream_dedup_replay_generations_and_acl(tmp_path):
    task = uuid4()
    now = datetime.now(UTC)
    with start_redis(tmp_path) as live:
        with create_sync_client(live.config) as redis:
            store = ProgressStore(redis, live.config)
            first = Event(
                task_id=task, generation=1, source_seq=0, stage="task_queued", at=now
            )
            assert store.append(first) == "written"
            assert store.append(first) == "duplicate"
            agent = Event(
                task_id=task, generation=1, source_seq=1, stage="skill_loaded", at=now
            )
            assert store.append(agent) == "written"
            assert store.append(agent) == "duplicate"
            assert store.append(agent.model_copy(update={"generation": 2})) == "written"
            assert store.append(agent.model_copy(update={"source_seq": 2})) == "stale"
            assert store.tail(task).source_seq == 1
            assert 0 < redis.pttl(store.key(task)) <= 600_000
            assert redis.xrange(store.key(task))[0][1]["g"] == "1"
            with pytest.raises(NoPermissionError):
                redis.xadd(live.config.app_key("infra", "bad"), {"x": "1"})
            with (
                create_sync_client(live.config, broker=True) as broker,
                pytest.raises(NoPermissionError),
            ):
                broker.xrange(store.key(task))

        async def read():
            async with progress_read_pool(live.config) as client:
                rows = await client.xread({store.key(task): "0-0"}, count=2, block=100)
                assert len(rows[0][1]) == 2

        asyncio.run(read())


@pytest.mark.skipif(os.getenv("R4_DOCKER_TESTS") != "1", reason="Redis Docker fixture")
def test_real_stream_bounds_and_restarts_with_a_new_flow(tmp_path):
    task, second = uuid4(), uuid4()
    now = datetime.now(UTC)
    with start_redis(tmp_path) as live, create_sync_client(live.config) as redis:
        store = ProgressStore(redis, live.config, StreamLimits(2, 1, 160, 500))
        first = Event(
            task_id=task, generation=1, source_seq=1, stage="skill_loaded", at=now
        )
        for seq in (1, 2, 3):
            assert (
                store.append(first.model_copy(update={"source_seq": seq})) == "written"
            )
        assert len(redis.xrange(store.key(task))) == 2
        original = store.tail(task)
        assert original is not None
        other = first.model_copy(update={"task_id": second})
        assert store.append(other) == "full"
        sleep(0.22)
        assert store.tail(task) is None
        assert store.append(other) == "written"
        redis.delete(store.key(second))
        sleep(0.22)
        terminal = Event(
            task_id=task, generation=2, source_seq=0, stage="task_failed", at=now
        )
        assert store.append(terminal) == "written"
        rebuilt = store.tail(task)
        assert rebuilt is not None and rebuilt.flow != original.flow
        assert 160 < redis.pttl(store.key(task)) <= 500
