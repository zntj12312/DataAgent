import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.services import progress_sse
from app.services.task_progress import ProgressTask


def test_first_worker_event_refreshes_a_cached_queue_snapshot(monkeypatch):
    task_id, owner_id = uuid4(), uuid4()
    now = datetime.now(UTC)
    queued = ProgressTask(
        task_id, "running", None, now, queue_generation=1, queued_at=now
    )
    started = replace(
        queued, execution_owner=uuid4(), lease_expires_at=now + timedelta(seconds=45)
    )
    finished = replace(started, status="succeeded", finished_at=now)
    current = iter([queued, started, finished])
    monkeypatch.setattr(progress_sse, "read_progress", lambda *_: next(current))

    async def check():
        reader = progress_sse.ProgressStateReader()
        assert await reader.read(task_id, owner_id) == queued
        assert (
            await reader.read(task_id, owner_id, generation=1, require_owner=True)
            == started
        )
        assert (
            await reader.read(task_id, owner_id, generation=1, require_owner=True)
            == started
        )
        assert await reader.read(task_id, owner_id, terminal_check=True) == finished

    asyncio.run(check())
