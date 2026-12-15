from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

from app.services.task_progress import (
    DONE,
    GatewayProgress,
    ProgressTask,
    cursor,
    project_frames,
)


def test_reconnect_returns_only_unseen_filtered_events_and_committed_terminal():
    task_id = uuid4()
    now = datetime.now(UTC)
    task = ProgressTask(task_id, "running", None, now)
    upstream = GatewayProgress.model_validate(
        {
            "events": [
                {
                    "seq": 2,
                    "at": now,
                    "stage": "skill_loaded",
                    "private_text": "secret",
                },
                {
                    "seq": 5,
                    "at": now,
                    "stage": "tool_started",
                    "tool": "csv_group",
                    "args": {"card": "secret"},
                },
                {"seq": 6, "at": now, "stage": "model_reasoning", "tool": "secret"},
                {"seq": 7, "at": now, "stage": "task_succeeded"},
            ],
            "raw": "secret",
        }
    )
    # The client already displayed seq 2. Native seq 5 maps to business seq 6.
    frames = list(project_frames(task, upstream, 3))
    assert [frame.sequence for frame in frames] == [6]
    assert b"secret" not in frames[0].sse(task_id)
    assert b"task_succeeded" not in frames[0].sse(task_id)
    terminal = replace(task, status="succeeded", finished_at=now)
    frames = list(project_frames(terminal, upstream, 6))
    assert [frame.sequence for frame in frames] == [DONE]
    assert b"task_succeeded" in frames[0].sse(task_id)
    assert list(project_frames(terminal, upstream, DONE)) == []


def test_event_cursor_is_bound_to_a_task_and_bounded():
    task_id = uuid4()
    assert cursor(task_id, f"{task_id.hex}:42") == (42, False)
    assert cursor(task_id, None) == (0, False)
    assert cursor(task_id, f"{uuid4().hex}:42") == (0, True)
    assert cursor(task_id, f"{task_id.hex}:{DONE + 10}") == (0, True)
