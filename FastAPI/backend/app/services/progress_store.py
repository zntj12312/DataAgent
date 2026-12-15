"""A bounded Redis projection of allowlisted business progress."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self, cast
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from redis import Redis

from app.core.redis_config import RedisSettings
from app.services.task_progress import CODES, STAGES, STATES, TOOLS

MAXLEN = 96
MAX_STREAMS = 128
MAX_EVENT_BYTES = 1024
ACTIVE_TTL_MS = 600_000
TERMINAL_TTL_MS = 1_800_000
BATCH = 24
BUSINESS = {
    "task_queued": 1,
    "task_started": 2,
    "artifacts_validated": 4,
    "persisting": 8,
    "task_succeeded": 16,
    "task_failed": 32,
    "agent_events_unavailable": 64,
    "task_cancelled": 128,
}
TERMINAL_STAGES = {"task_succeeded", "task_failed", "task_cancelled"}
APPEND = Path(__file__).with_name("progress_append.lua").read_text(encoding="utf-8")
AppendResult = Literal["written", "duplicate", "stale", "full", "reset"]


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    task_id: UUID
    generation: int = Field(ge=1, le=1_000_000)
    source_seq: int = Field(ge=0, lt=999_998)
    stage: str = Field(max_length=48)
    at: AwareDatetime
    tool: str | None = None
    state: str | None = None
    code: str | None = None
    duration_ms: float | None = Field(
        default=None, ge=0, le=86_400_000, allow_inf_nan=False
    )

    @model_validator(mode="after")
    def allowlist(self) -> Self:
        if self.stage not in (STAGES if self.source_seq else BUSINESS):
            raise ValueError("Invalid progress stage")
        for value, allowed in (
            (self.tool, TOOLS),
            (self.state, STATES),
            (self.code, CODES),
        ):
            if value is not None and (not self.source_seq or value not in allowed):
                raise ValueError("Invalid progress field")
        if not self.source_seq and self.duration_ms is not None:
            raise ValueError("Invalid business duration")
        return self

    @property
    def key(self) -> str:
        return f"agent:{self.source_seq}" if self.source_seq else self.stage

    def public(self) -> dict[str, object]:
        data = self.model_dump(
            mode="json",
            exclude_none=True,
            exclude={"version", "task_id", "generation", "source_seq"},
        )
        return data | {"event_key": self.key}


@dataclass(frozen=True)
class Tail:
    flow: str
    generation: int
    source_seq: int


@dataclass(frozen=True)
class StreamLimits:
    maxlen: int = MAXLEN
    capacity: int = MAX_STREAMS
    active_ttl_ms: int = ACTIVE_TTL_MS
    terminal_ttl_ms: int = TERMINAL_TTL_MS


class ProgressStore:
    def __init__(
        self, redis: Redis, config: RedisSettings, limits: StreamLimits = StreamLimits()
    ) -> None:
        self.redis = redis
        self.config = config
        self.limits = limits

    def key(self, task_id: UUID) -> str:
        return stream_key(self.config, task_id)

    def tail(self, task_id: UUID) -> Tail | None:
        rows = cast(
            list[tuple[str, dict[str, str]]],
            self.redis.xrevrange(self.key(task_id), count=1),
        )
        for _, row in rows:
            return Tail(row["f"], int(row["g"]), int(row["h"]))
        return None

    def append(self, event: Event, *, expected_flow: str | None = None) -> AppendResult:
        # Validate even when a caller provides an unvalidated Pydantic model copy.
        payload = event.model_dump_json(exclude_none=True)
        Event.model_validate_json(payload)
        if len(payload.encode()) > MAX_EVENT_BYTES:
            raise ValueError("Progress event too large")
        result = self.redis.eval(
            APPEND,
            2,
            self.key(event.task_id),
            self.config.app_key("progress", "quota"),
            uuid4().hex,
            event.generation,
            event.source_seq,
            BUSINESS.get(event.stage, 0),
            payload,
            self.limits.maxlen,
            self.limits.capacity,
            self.limits.terminal_ttl_ms
            if event.stage in TERMINAL_STAGES
            else self.limits.active_ttl_ms,
            expected_flow or "",
        )
        if result not in {"written", "duplicate", "stale", "full", "reset"}:
            raise ValueError("Unrecognized progress append result")
        return cast(AppendResult, result)


def stream_key(config: RedisSettings, task_id: UUID) -> str:
    return config.app_key("progress", task_id.hex)
