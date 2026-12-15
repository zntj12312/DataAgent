"""Owner-scoped SSE over the bounded Redis progress projection."""

import logging
import re
from asyncio import Lock
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import cast
from uuid import UUID

from anyio import sleep, to_thread
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.core.observability import event
from app.core.redis import PROGRESS_BLOCK_MS
from app.core.redis_config import RedisSettings
from app.services.progress_store import BATCH, TERMINAL_STAGES, Event, stream_key
from app.services.task_progress import TERMINAL, Frame, ProgressTask, read_progress

logger = logging.getLogger(__name__)
CURSOR = re.compile(r"r4:([0-9a-f]{32}):([0-9a-f]{32}):([0-9]{1,19}-[0-9]{1,19})")
MAX_STREAM_TIME = 90
HEARTBEAT_SECONDS = 12
Rows = list[tuple[str, dict[str, str]]]


@dataclass(frozen=True)
class Position:
    flow: str
    entry: str
    ordinal: int = 0

    def id(self, task_id: UUID) -> str:
        return f"r4:{task_id.hex}:{self.flow}:{self.entry}"


def parse_cursor(
    task_id: UUID, value: str | None
) -> tuple[Position | None, str | None]:
    if not value:
        return None, None
    match = CURSOR.fullmatch(value) if len(value) <= 110 else None
    if match and match[1] == task_id.hex and match[3] != "0-0":
        return Position(match[2], match[3]), None
    legacy = value.partition(":")
    code = (
        "legacy_cursor"
        if legacy[0] == task_id.hex and legacy[2].isdigit()
        else "invalid_cursor"
    )
    return None, code


class ProgressStateReader:
    """Share short owner-scoped SQL reads between subscribers in one API process."""

    def __init__(
        self, read_state: Callable[[UUID, UUID], ProgressTask | None] | None = None
    ) -> None:
        self.read_state = read_state
        self.lock = Lock()
        self.cache: OrderedDict[
            tuple[UUID, UUID], tuple[float, ProgressTask | None]
        ] = OrderedDict()

    async def read(
        self,
        task_id: UUID,
        owner: UUID,
        *,
        terminal_check: bool = False,
        generation: int | None = None,
        require_owner: bool = False,
    ) -> ProgressTask | None:
        key = task_id, owner
        async with self.lock:
            cached = self.cache.get(key)
            if (
                cached
                and monotonic() < cached[0]
                and cache_covers(cached[1], terminal_check, generation, require_owner)
            ):
                return cached[1]
            result = await to_thread.run_sync(
                self.read_state or read_progress, task_id, owner
            )
            self.cache[key] = (monotonic() + 0.55, result)
            self.cache.move_to_end(key)
            if len(self.cache) > 64:
                self.cache.popitem(last=False)
            return result


def cache_covers(
    task: ProgressTask | None,
    terminal_check: bool,
    generation: int | None,
    require_owner: bool,
) -> bool:
    if task is None or task.status in TERMINAL:
        return True
    if terminal_check:
        return False
    if generation is None or task.queue_generation > generation:
        return True
    return task.queue_generation == generation and (
        not require_owner or valid_lease(task)
    )


def gap(task: ProgressTask, code: str, *, reset: bool = False) -> bytes:
    prefix = b"id:\n" if reset else b""
    return prefix + Frame("gap", task.snapshot() | {"code": code}).sse(task.task_id)


def terminal(task: ProgressTask) -> bytes:
    return Frame(
        "progress",
        task.snapshot()
        | {
            "stage": f"task_{task.status}",
            "event_key": f"task_{task.status}",
            "at": task.finished_at.isoformat() if task.finished_at else None,
        },
    ).sse(task.task_id)


def replayable(item: Event, task: ProgressTask) -> bool:
    if item.task_id != task.task_id or item.generation != task.queue_generation:
        return False
    if item.stage in TERMINAL_STAGES:
        return task.status in TERMINAL and item.stage == f"task_{task.status}"
    if item.stage == "task_queued":
        return task.queued_at is not None
    if task.status in TERMINAL:
        return task.execution_owner is not None
    return valid_lease(task)


def valid_lease(task: ProgressTask) -> bool:
    deadline = task.lease_expires_at
    if task.execution_owner is None or deadline is None:
        return False
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=UTC)
    return deadline > datetime.now(UTC)


async def anchor(
    client: Redis, key: str, position: Position
) -> tuple[Position, Event] | None:
    rows = cast(
        Rows, await client.xrange(key, min=position.entry, max=position.entry, count=1)
    )
    if not rows:
        return None
    row = rows[0][1]
    if row["f"] != position.flow:
        return None
    return Position(
        position.flow, position.entry, int(row["n"])
    ), Event.model_validate_json(row["p"])


async def stream(
    client: Redis,
    reader: ProgressStateReader,
    config: RedisSettings,
    initial: ProgressTask,
    owner: UUID,
    last_id: str | None,
) -> AsyncIterator[bytes]:
    task = initial
    task_id = task.task_id
    key = stream_key(config, task_id)
    position, error = parse_cursor(task_id, last_id)
    if error:
        yield gap(task, error, reset=True)
    yield Frame("snapshot", task.snapshot()).sse(task_id)
    if task.status == "pending":
        return

    end = monotonic() + MAX_STREAM_TIME
    heartbeat = monotonic() + HEARTBEAT_SECONDS
    outage = False
    gap_sent = False
    terminal_wait_until: float | None = None
    last_generation = task.queue_generation
    while monotonic() < end:
        try:
            if position is not None and position.ordinal == 0:
                resumed = await anchor(client, key, position)
                if resumed is None:
                    position = None
                    gap_sent = True
                    yield gap(task, "history_unavailable", reset=True)
                    yield Frame("snapshot", task.snapshot()).sse(task_id)
                else:
                    position, prior = resumed
                    if prior.stage in TERMINAL_STAGES and replayable(prior, task):
                        return

            rows = cast(
                list[tuple[str, Rows]],
                await client.xread(
                    {key: position.entry if position else "0-0"},
                    count=BATCH,
                    block=180 if task.status in TERMINAL else PROGRESS_BLOCK_MS,
                ),
            )
            if (
                position is not None
                and not rows
                and await anchor(client, key, position) is None
            ):
                position = None
                gap_sent = True
                yield gap(task, "history_unavailable", reset=True)
                yield Frame("snapshot", task.snapshot()).sse(task_id)
            if outage:
                outage = False
                yield Frame("snapshot", task.snapshot()).sse(task_id)
            batch = [
                (
                    Position(row["f"], entry, int(row["n"])),
                    Event.model_validate_json(row["p"]),
                )
                for _, entries in rows
                for entry, row in entries
            ]
        except (RedisError, ValueError, KeyError) as error:
            batch = []
            if not outage:
                yield gap(task, "progress_store_unavailable")
                outage = True
                event(
                    logger,
                    "sse_progress_unavailable",
                    task_id=task_id,
                    category=type(error).__name__,
                )

        try:
            confirmed = await reader.read(
                task_id,
                owner,
                terminal_check=any(item.stage in TERMINAL_STAGES for _, item in batch),
                generation=max((item.generation for _, item in batch), default=None),
                require_owner=any(item.stage != "task_queued" for _, item in batch),
            )
        except SQLAlchemyError:
            yield gap(task, "business_state_unavailable")
            return
        if confirmed is None:
            yield Frame(
                "gap",
                {
                    "status": "unavailable",
                    "trace_id": str(task_id),
                    "code": "task_unavailable",
                },
            ).sse(task_id)
            return
        task = confirmed
        if task.queue_generation != last_generation:
            last_generation = task.queue_generation
            yield gap(task, "execution_recovered")
            yield Frame("snapshot", task.snapshot()).sse(task_id)

        if batch:
            head = batch[0][0]
            if position and (
                head.flow != position.flow or head.ordinal != position.ordinal + 1
            ):
                position = None
                gap_sent = True
                yield gap(task, "history_unavailable", reset=True)
                yield Frame("snapshot", task.snapshot()).sse(task_id)
                # Re-read at 0-0. On a new incarnation the first XREAD may have
                # skipped entries whose Redis IDs predate the old cursor.
                continue
            if position is None and head.ordinal > 1 and not gap_sent:
                gap_sent = True
                yield gap(task, "history_trimmed", reset=True)
                yield Frame("snapshot", task.snapshot()).sse(task_id)
        for current, item in batch:
            position = current
            if not replayable(item, task):
                continue
            if item.stage == "agent_events_unavailable":
                yield gap(task, "agent_events_unavailable")
                continue
            data = item.public()
            if item.stage in {"task_queued", "task_started"}:
                data["status"] = "running"
            if item.stage in TERMINAL_STAGES:
                data |= task.snapshot()
            yield f"id: {current.id(task_id)}\n".encode() + Frame("progress", data).sse(
                task_id
            )
            if item.stage in TERMINAL_STAGES:
                return

        if task.status in TERMINAL and len(batch) < BATCH:
            if not outage:
                if terminal_wait_until is None:
                    terminal_wait_until = monotonic() + 0.55
                if monotonic() < terminal_wait_until:
                    continue
            if not batch and not outage and position is None and not gap_sent:
                yield gap(task, "history_unavailable")
            elif not outage and not gap_sent:
                yield gap(task, "terminal_projection_unavailable")
            yield terminal(task)
            return
        if monotonic() >= heartbeat:
            yield b": keep-alive\n\n"
            heartbeat = monotonic() + HEARTBEAT_SECONDS
        if outage:
            await sleep(1)
