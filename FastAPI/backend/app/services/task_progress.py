"""Owner-scoped projection of the private Agent journal and committed task state."""

import json
import logging
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import Literal
from uuid import UUID

from anyio import sleep, to_thread
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from app.agents.deerflow import (
    PUBLIC_ERROR,
    DeerFlowAnalysisAgent,
    RemoteAnalysisError,
    RemoteRun,
)
from app.core.db import engine
from app.core.observability import event
from app.models import AnalysisTask
from app.schemas.tasks import TaskStatus

logger = logging.getLogger(__name__)

DONE = 1_000_003
VALIDATED = DONE - 2
PERSISTING = DONE - 1
TERMINAL = {"succeeded", "failed", "cancelled"}
STAGES = frozenset(
    {
        "skill_loaded",
        "schema_checked",
        "tool_started",
        "tool_completed",
        "results_generated",
        "model_started",
        "model_completed",
        "sandbox_acquired",
        "sandbox_released",
        "sandbox_acquire_failed",
        "sandbox_release_failed",
    }
)
TOOLS = frozenset(
    {
        "read_dataagent_skill",
        "csv_schema",
        "csv_describe",
        "csv_iqr",
        "csv_filter",
        "csv_group",
        "csv_trend",
        "present_files",
    }
)
STATES = frozenset(
    {"started", "ok", "success", "succeeded", "error", "failed", "cancelled", "denied"}
)
CODES = frozenset(PUBLIC_ERROR) | {
    "invalid_evidence",
    "skill_required",
    "unavailable",
    "tool_timeout",
    "budget_blocked",
}


class AgentEvent(BaseModel):
    seq: int = Field(ge=1, lt=VALIDATED - 1)
    stage: str = Field(max_length=48)
    at: datetime
    tool: str | None = Field(default=None, max_length=48)
    state: str | None = Field(default=None, max_length=24)
    duration_ms: float | None = Field(
        default=None, ge=0, le=86_400_000, allow_inf_nan=False
    )
    code: str | None = Field(default=None, max_length=48)

    def public(self) -> dict[str, object]:
        data: dict[str, object] = {"stage": self.stage, "at": self.at.isoformat()}
        for key, value, allowed in (
            ("tool", self.tool, TOOLS),
            ("state", self.state, STATES),
            ("code", self.code, CODES),
        ):
            if value in allowed:
                data[key] = value
        if self.duration_ms is not None:
            data["duration_ms"] = self.duration_ms
        return data


class Counts(BaseModel):
    calls: int | None = Field(default=None, ge=0)
    completed: int | None = Field(default=None, ge=0)
    failed: int | None = Field(default=None, ge=0)
    duration_ms: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class ModelUsage(Counts):
    provider_usage_status: Literal["offline", "available", "unavailable"] | None = None
    provider_attempts: int | None = Field(default=None, ge=0)
    usage_missing_attempts: int | None = Field(default=None, ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cache_hit_tokens: int | None = Field(default=None, ge=0)
    confirmed_peak_cny: str | None = Field(default=None, pattern=r"^\d{1,8}\.\d{6}$")
    unconfirmed_hold_cny: str | None = Field(default=None, pattern=r"^\d{1,8}\.\d{6}$")


class SandboxUsage(BaseModel):
    acquired: int | None = Field(default=None, ge=0)
    released: int | None = Field(default=None, ge=0)
    failed: int | None = Field(default=None, ge=0)
    duration_ms: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class Usage(BaseModel):
    model: ModelUsage | None = None
    tools: Counts | None = None
    sandbox: SandboxUsage | None = None


class GatewayProgress(BaseModel):
    events: list[AgentEvent] = Field(default_factory=list, max_length=240)
    metrics: Usage = Field(default_factory=Usage)
    gap: bool = False


@dataclass(frozen=True)
class ProgressTask:
    task_id: UUID
    status: TaskStatus | str
    error_message: str | None
    started_at: datetime | None
    finished_at: datetime | None = None
    tracking: RemoteRun | None = None
    request_id: UUID | None = None
    failure_stage: str | None = None
    failure_code: str | None = None
    queue_generation: int = 0
    queued_at: datetime | None = None
    execution_started_at: datetime | None = None
    execution_owner: UUID | None = None
    lease_expires_at: datetime | None = None

    def snapshot(self) -> dict[str, object]:
        return {
            "status": self.status,
            "trace_id": str(self.task_id),
            "error_message": self.error_message,
        }


@dataclass(frozen=True)
class Frame:
    kind: str
    data: dict[str, object]
    sequence: int | None = None

    def sse(self, task_id: UUID) -> bytes:
        fields = (
            [f"id: {task_id.hex}:{self.sequence}"] if self.sequence is not None else []
        )
        fields += [
            f"event: {self.kind}",
            "data: " + json.dumps(self.data, ensure_ascii=False),
            "",
            "",
        ]
        return "\n".join(fields).encode()


def cursor(task_id: UUID, last_event_id: str | None) -> tuple[int, bool]:
    if not last_event_id:
        return 0, False
    prefix, _, suffix = last_event_id.partition(":")
    if (
        prefix == task_id.hex
        and len(suffix) <= 7
        and suffix.isascii()
        and suffix.isdecimal()
    ):
        sequence = int(suffix)
        if 0 < sequence <= DONE:
            return sequence, False
    return 0, True


def project_frames(
    task: ProgressTask, upstream: GatewayProgress | None, after: int
) -> Iterator[Frame]:
    if after >= DONE:
        return
    if after == 0 and task.started_at:
        yield Frame(
            "progress",
            {
                "stage": "task_started",
                "at": task.started_at.isoformat(),
                "status": "running",
            },
            1,
        )
    if upstream:
        seen = after
        for item in sorted(upstream.events, key=lambda event: event.seq):
            sequence = item.seq + 1
            if sequence > seen and item.stage in STAGES:
                seen = sequence
                yield Frame("progress", item.public(), sequence)
    tracking = task.tracking
    if (
        tracking
        and tracking.status == "validated"
        and (at := tracking.validated_at or task.finished_at)
    ):
        if after < VALIDATED:
            yield Frame(
                "progress",
                {"stage": "artifacts_validated", "at": at.isoformat()},
                VALIDATED,
            )
        if after < PERSISTING:
            yield Frame(
                "progress", {"stage": "persisting", "at": at.isoformat()}, PERSISTING
            )
    if task.status in TERMINAL and task.finished_at:
        data = task.snapshot() | {
            "stage": f"task_{task.status}",
            "at": task.finished_at.isoformat(),
        }
        yield Frame("progress", data, DONE)


def task_progress(row: AnalysisTask) -> ProgressTask:
    tracking = None
    if row.remote_execution:
        try:
            candidate = RemoteRun.model_validate(row.remote_execution)
            if candidate.thread_id == row.id:
                tracking = candidate
        except ValidationError:
            pass
    return ProgressTask(
        row.id,
        row.status,
        row.error_message,
        row.started_at,
        row.finished_at,
        tracking,
        row.run_request_id,
        row.failure_stage,
        row.failure_code,
        row.queue_generation,
        row.queued_at,
        row.execution_started_at,
        row.execution_owner,
        row.lease_expires_at,
    )


def read_progress(task_id: UUID, owner: UUID) -> ProgressTask | None:
    event(logger, "sse_mysql_read", task_id=task_id)
    with Session(engine) as session:
        row = session.exec(
            select(AnalysisTask).where(
                AnalysisTask.id == task_id, AnalysisTask.user_id == owner
            )
        ).first()
        return task_progress(row) if row else None


def gateway_progress(
    agent: object, task: ProgressTask, owner: UUID, after: int
) -> GatewayProgress | None:
    if (
        not isinstance(agent, DeerFlowAnalysisAgent)
        or not task.tracking
        or not task.tracking.run_id
    ):
        return None
    run = task.tracking
    try:
        with agent.client() as client:
            body = agent.request(
                client,
                "GET",
                f"/api/dataagent/v1/threads/{run.thread_id}/runs/{run.run_id}/progress",
                monotonic() + 1.5,
                headers=agent.headers(owner),
                limit=64 * 1024,
                params={"after_seq": max(0, after - 1)},
            )
        return GatewayProgress.model_validate(body)
    except RemoteAnalysisError, ValidationError:
        return None


async def stream(
    agent: object, initial: ProgressTask, owner: UUID, last_event_id: str | None
) -> AsyncIterator[bytes]:
    task = initial
    after, invalid = cursor(task.task_id, last_event_id)
    if invalid:
        # An empty SSE id instructs the browser to reset its replay cursor.
        yield b"id:\n" + Frame("gap", task.snapshot() | {"code": "invalid_cursor"}).sse(
            task.task_id
        )
    yield Frame("snapshot", task.snapshot()).sse(task.task_id)
    next_heartbeat = monotonic() + 12
    end = monotonic() + 90
    unavailable_sent = False
    while monotonic() < end:
        if task.status == "pending" or after == DONE:
            return
        upstream = None
        if task.tracking and task.tracking.run_id and after < VALIDATED:
            upstream = await to_thread.run_sync(
                gateway_progress, agent, task, owner, after
            )
            if upstream is None or upstream.gap:
                if not unavailable_sent:
                    yield Frame(
                        "gap", task.snapshot() | {"code": "agent_events_unavailable"}
                    ).sse(task.task_id)
                    unavailable_sent = True
            else:
                unavailable_sent = False
        for frame in project_frames(task, upstream, after):
            if frame.sequence is not None:
                after = frame.sequence
            yield frame.sse(task.task_id)
        if task.status in TERMINAL:
            return
        if monotonic() >= next_heartbeat:
            yield b": keep-alive\n\n"
            next_heartbeat = monotonic() + 12
        await sleep(0.7)
        try:
            refreshed = await to_thread.run_sync(read_progress, task.task_id, owner)
        except SQLAlchemyError:
            yield Frame(
                "gap", task.snapshot() | {"code": "business_state_unavailable"}
            ).sse(task.task_id)
            return
        if not refreshed:
            yield Frame(
                "gap",
                {
                    "trace_id": str(task.task_id),
                    "status": "unavailable",
                    "code": "task_unavailable",
                },
            ).sse(task.task_id)
            return
        task = refreshed


def diagnostics(agent: object, task: ProgressTask, owner: UUID) -> dict[str, object]:
    progress = gateway_progress(agent, task, owner, 0)
    tracking = task.tracking
    return task.snapshot() | {
        "task_id": task.task_id,
        "request_id": task.request_id,
        "thread_id": tracking.thread_id if tracking else None,
        "run_id": tracking.run_id if tracking else None,
        "remote_status": tracking.status if tracking else None,
        "remote_available": progress is not None
        if tracking and tracking.run_id
        else None,
        "failure_stage": (
            tracking.phase if task.failure_stage == "agent" and tracking else None
        )
        or task.failure_stage,
        "failure_code": task.failure_code
        or (tracking.failure_code if tracking else None),
        "metrics": progress.metrics.model_dump(exclude_none=True) if progress else {},
        "events": [frame.data for frame in project_frames(task, progress, 0)],
    }
