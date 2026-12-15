"""Local operator command to expire terminal DeerFlow threads after a grace period."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from uuid import UUID

from sqlmodel import Session, col, select

from app.agents.deerflow import ACTIVE, DeerFlowAnalysisAgent, RemoteAnalysisError
from app.core.config import settings
from app.core.db import engine
from app.models import AnalysisTask, User


def retention(
    agent: DeerFlowAnalysisAgent, cutoff: datetime, apply: bool
) -> dict[str, object]:
    with Session(engine) as session:
        if session.exec(
            select(AnalysisTask.id)
            .where(col(AnalysisTask.status) == "running")
            .limit(1)
        ).first():
            raise RuntimeError("Run retention when analysis tasks are idle")
        owners = session.exec(select(User.id).order_by(col(User.id)).limit(101)).all()
    if len(owners) > 100:
        raise RuntimeError("This local retention command supports at most 100 owners")
    counts = {
        "candidates": 0,
        "deleted": 0,
        "unavailable": 0,
        "retained_active": 0,
        "truncated_owners": 0,
    }
    with agent.client() as client:
        for owner in owners:
            headers = agent.headers(owner)
            history = []
            for offset in range(0, 500, 100):
                try:
                    threads = agent.request(
                        client,
                        "POST",
                        "/api/threads/search",
                        monotonic() + 3,
                        headers=headers,
                        json={"offset": offset, "limit": 100},
                    )
                except RemoteAnalysisError:
                    counts["unavailable"] += 1
                    break
                history.extend(threads)
                if len(threads) < 100:
                    break
            else:
                counts["truncated_owners"] += 1
            for record in history:
                try:
                    task_id = UUID(record["thread_id"])
                    updated = datetime.fromisoformat(
                        record["updated_at"] or record["created_at"]
                    )
                    updated = (
                        updated.replace(tzinfo=UTC)
                        if updated.tzinfo is None
                        else updated
                    )
                except ValueError, TypeError, KeyError:
                    continue
                if updated >= cutoff:
                    continue
                with Session(engine) as session:
                    task = session.get(AnalysisTask, task_id)
                    if task and (
                        task.user_id != owner
                        or task.status in {"pending", "running"}
                        or task.remote_capacity_held
                        or not task.finished_at
                        or task.finished_at >= cutoff
                    ):
                        counts["retained_active"] += 1
                        continue
                thread = f"/api/threads/{task_id}"
                try:
                    runs = agent.request(
                        client,
                        "GET",
                        thread + "/runs",
                        monotonic() + 3,
                        headers=headers,
                    )
                    if any(run.get("status") in ACTIVE for run in runs):
                        counts["retained_active"] += 1
                        continue
                    counts["candidates"] += 1
                    if apply:
                        # Upstream reserves the thread and rejects deletion if a run is active.
                        agent.request(
                            client, "DELETE", thread, monotonic() + 5, headers=headers
                        )
                        counts["deleted"] += 1
                except RemoteAnalysisError:
                    counts["unavailable"] += 1
    return {"applied": apply, "cutoff": cutoff.isoformat(), **counts}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--days", type=int, default=30, choices=range(0, 366), metavar="0..365"
    )
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    token = settings.DEERFLOW_INTERNAL_TOKEN
    if not token:
        raise RuntimeError(
            "Gateway credentials are unavailable to the retention command"
        )
    agent = DeerFlowAnalysisAgent(
        settings.DEERFLOW_ENDPOINT, token.get_secret_value(), 5, lambda *_: None
    )
    result = retention(agent, datetime.now(UTC) - timedelta(days=args.days), args.apply)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
