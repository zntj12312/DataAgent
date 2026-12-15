
"""Durable, owner-thread-local records for a single native analysis run."""

from contextlib import closing, contextmanager
import json
from math import ceil
from pathlib import Path
import sqlite3
import stat
from time import time

from .agent_contracts import canonical


class JournalUnavailable(ValueError):
    pass


def for_thread(thread_id, owner, *, create=False):
    from documents.extraction import _thread_path

    directory = _thread_path(thread_id, owner, create=create).parent
    path = directory / "p3-analysis.sqlite3"
    try:
        entry = path.lstat()
    except FileNotFoundError:
        if not create:
            raise JournalUnavailable("analysis_preparation_unavailable") from None
    else:
        reparse = getattr(entry, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if reparse or not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
            raise JournalUnavailable("analysis_storage_invalid")
    return Journal(path)


def failure(message):
    return {"status": message}


def elapsed(state):
    return max(0.0, time() - state["started_at"]) if state["started_at"] else 0.0


def _fresh_state():
    return {
        "run_id": None, "started_at": None, "finished_at": None, "retired_at": None, "plans": [],
        "codes": {}, "attempts": {}, "claims": {}, "operations": {}, "model_turns": {},
        "outer_sandbox_blocks": 0, "stopped_reason": None,
        "usage": {"executions": 0, "submissions": 0, "model_calls": 0, "tokens": 0},
    }


def _status(state, run_id):
    if state["run_id"] not in (None, run_id):
        return "analysis_run_mismatch"
    if state["retired_at"] is not None or state["finished_at"] is not None:
        return "analysis_retired"
    return None


def _remaining(state, snapshot, kind):
    # Zero disables the cumulative token ceiling. Usage is still recorded.
    if kind == "tokens" and snapshot["budget"][kind] == 0:
        return float("inf")
    used = elapsed(state) if kind == "seconds" else state["usage"][kind]
    return max(0, snapshot["budget"][kind] - used)


class Journal:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def transaction(self, *, read_only=False):
        uri = self.path.as_uri() + ("?mode=ro" if read_only else "?mode=rwc")
        with closing(sqlite3.connect(uri, uri=True, timeout=2, isolation_level=None)) as db:
            try:
                db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
                if not read_only:
                    db.execute("""
                        CREATE TABLE IF NOT EXISTS analysis (
                            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                            snapshot BLOB,
                            state BLOB NOT NULL
                        )
                    """)
                    db.execute("INSERT OR IGNORE INTO analysis VALUES (1, NULL, ?)", (canonical(_fresh_state()),))
                record = db.execute("SELECT snapshot, state FROM analysis WHERE singleton = 1").fetchone()
                if not record:
                    raise JournalUnavailable("analysis_preparation_unavailable")
                snapshot = None if record[0] is None else json.loads(record[0])
                state = json.loads(record[1])
                data = [snapshot, state]
                yield data
                if not read_only:
                    encoded = None if data[0] is None else canonical(data[0])
                    if encoded != record[0]:
                        db.execute("UPDATE analysis SET snapshot = ? WHERE singleton = 1", (encoded,))
                    db.execute("UPDATE analysis SET state = ? WHERE singleton = 1", (canonical(state),))
                    db.commit()
            except BaseException:
                db.rollback()
                raise

    def prepare(self, snapshot):
        with self.transaction() as data:
            old, state = data
            if state["retired_at"] is not None or (old is not None and old != snapshot):
                return False
            data[0] = snapshot
            return True

    def active(self, snapshot, state, run_id):
        if (status := _status(state, run_id)) is not None:
            return status
        if snapshot is None or state["run_id"] != run_id:
            return "analysis_preparation_unavailable"
        if state["stopped_reason"] is not None:
            return state["stopped_reason"]
        if not _remaining(state, snapshot, "seconds"):
            state["stopped_reason"] = "analysis_deadline_exceeded"
            return state["stopped_reason"]
        return None

    def model_start(self, run_id, key, input_tokens, *, progress=None):
        with self.transaction() as (snapshot, state):
            if (status := _status(state, run_id)) is not None:
                return status
            if snapshot is None:
                return "analysis_preparation_unavailable"
            if state["run_id"] is None:
                state["run_id"] = run_id
                state["started_at"] = time()
            if state["stopped_reason"] is not None:
                return state["stopped_reason"]
            if key in state["model_turns"] or "started" in state["model_turns"].values():
                state["stopped_reason"] = "model_call_uncertain"
                return state["stopped_reason"]
            if not _remaining(state, snapshot, "seconds"):
                state["stopped_reason"] = "analysis_deadline_exceeded"
            elif (
                not _remaining(state, snapshot, "model_calls")
                or input_tokens >= _remaining(state, snapshot, "tokens")
            ):
                state["stopped_reason"] = "model_budget_exhausted"
            if state["stopped_reason"] is not None:
                return state["stopped_reason"]
            # Compare individual receipts, not the order or grouping of tools.
            # Persist the decision atomically with the model turn reservation.
            if progress is not None:
                seen = state.setdefault("tool_outcomes", [])
                outcomes = {progress} if isinstance(progress, str) else set(progress)
                fresh = outcomes.difference(seen)
                if fresh:
                    state["idle_turns"] = 0
                    seen.extend(sorted(fresh))
                else:
                    state["idle_turns"] = state.get("idle_turns", 0) + 1
                    if state["idle_turns"] >= 3:
                        state["stopped_reason"] = "analysis_no_progress"
                        return state["stopped_reason"]
            state["usage"]["model_calls"] += 1
            state["usage"]["tokens"] += input_tokens
            state["model_turns"][key] = "started"
            return "ok"

    def transport_failure(self, run_id, key, exc):
        from model_client.recovery import failure_code

        reason = failure_code(exc)
        if reason is None:
            return None
        outcome = "not_sent" if reason == "model_connect_failed" else "uncertain"
        return self._stop_turn(run_id, key, reason, outcome)

    def reject_oversize(self, run_id, key):
        return self._stop_turn(run_id, key, "model_request_too_large", "rejected")

    def _stop_turn(self, run_id, key, reason, outcome):
        with self.transaction() as (snapshot, state):
            if (status := self.active(snapshot, state, run_id)) is not None:
                return status
            if state["model_turns"].get(key) != "started":
                return "model_call_uncertain"
            state["model_turns"][key] = outcome
            state["stopped_reason"] = reason
            return state["stopped_reason"]

    def model_finish(self, run_id, key, output_tokens):
        with self.transaction() as (snapshot, state):
            if (status := self.active(snapshot, state, run_id)) is not None:
                return status
            if state["model_turns"].get(key) != "started":
                return "model_call_uncertain"
            available = _remaining(state, snapshot, "tokens")
            state["model_turns"][key] = "recorded"
            state["usage"]["tokens"] += output_tokens
            if output_tokens > available:
                state["stopped_reason"] = "model_budget_exhausted"
                return state["stopped_reason"]
            return "ok"

    def reserve(self, snapshot, state, kind, resource_id):
        if not _remaining(state, snapshot, kind):
            return "analysis_" + kind + "_exhausted"
        # Only one isolated phase can be in flight per owner thread. Rejecting
        # a parallel or unknown phase prevents a single workflow taking two slots.
        if any(action["finished_at"] is None for action in state["operations"].values()):
            return "analysis_phase_unconfirmed"
        state["usage"][kind] += 1
        state["operations"][resource_id] = {"started_at": time(), "finished_at": None, "kind": kind}
        return None

    def retire(self):
        with self.transaction() as (_, state):
            if state["retired_at"] is None:
                state["retired_at"] = time()
            return list(state["operations"].items())

    def export(self, run_id, *, successful):
        with self.transaction() as (snapshot, state):
            if snapshot is None or run_id != state["run_id"]:
                raise JournalUnavailable("analysis_run_mismatch")
            if state["finished_at"] is None:
                state["finished_at"] = time()
            from .markdown_plan import approved
            plans = state["plans"]
            attempts = _ordered(state["attempts"])
            claims = _ordered(state["claims"])
            for attempt in attempts:
                if attempt["status"] == "running":
                    attempt["status"] = "execution_uncertain"
            seconds = max(0, state["finished_at"] - state["started_at"])
            used_seconds = ceil(seconds)
            usage = state["usage"] | {
                "wall_ms": round(seconds * 1000),
                "outer_sandbox_blocks": state["outer_sandbox_blocks"], "token_accounting": "estimated_context_tokens",
                "stopped_reason": state["stopped_reason"],
            }
            if state["stopped_reason"] == "review_needs_clarification":
                drafts = state.get("markdown_plans", [])
                review = drafts[-1].get("review", {}) if drafts else {}
                if (review.get("decision") == "needs_review" and not review.get("error_code")
                        and review.get("plan_version_id") == drafts[-1]["plan_version_id"]
                        and review.get("notes")):
                    usage["clarification"] = review["notes"]
            remaining = {
                key: max(0, ceiling - (used_seconds if key == "seconds" else usage[key]))
                for key, ceiling in snapshot["budget"].items()
                if key != "tokens" or ceiling != 0
            }
            return {
                key: snapshot[key]
                for key in ("workflow_id", "job_id", "source_data_version_id", "input_sha256")
            } | {
                "run_id": run_id, "plans": plans, "attempts": attempts, "claims": claims,
                "complete": (successful and approved(state) and not state.get("pending_parts") and not state["stopped_reason"]
                             and _has_submitted_outputs(snapshot, plans, claims, state["attempts"])),
                "remaining_budget": remaining, "usage": usage,
            }


def _ordered(entries):
    return [{k: v for k, v in item.items() if k != "sequence"} for item in
            sorted(entries.values(), key=lambda item: item["sequence"])]


def _has_submitted_outputs(snapshot, plans, claims, attempts=None):
    if not plans:
        return False
    current = plans[-1]
    if not current["definition"].get("metric_definitions") and current["definition"].get("verification_mode"):
        return False
    if snapshot.get("review_context"):
        from .plan_review import review_ok
        if not review_ok(snapshot,current):
            return False
    if batches := current["definition"].get("metric_batches"):
        latest = {
            row["claim"]["metric_id"]: row for row in claims
            if row["plan_version_id"] == current["plan_version_id"] and row["claim"]["claim_type"] != "fact"
        }
        for index, ids in enumerate(batches):
            latest_attempt = None
            if current["definition"].get("result_tables") or current["definition"].get("verification_mode"):
                latest_attempt = max(
                    (a for a in (attempts or {}).values() if a["plan_version_id"] == current["plan_version_id"]
                     and a["batch_index"] == index), key=lambda a: a["sequence"], default=None,
                )
                if not latest_attempt:
                    return False
            for mid in ids:
                row = latest.get(mid)
                if not row or row["receipt"]["status"] != "submitted":
                    return False
                aid = row["attempt_id"]
                if latest_attempt and latest_attempt["attempt_id"] != aid:
                    return False
                attempt = (attempts or {}).get(aid)
                if (not attempt or attempt.get("batch_index") != index or attempt["status"] != "succeeded"
                        or attempt["plan_version_id"] != current["plan_version_id"]
                        or row["claim"]["evidence_refs"] != [aid]
                        or set(attempt["candidate"]["results"]) != set(ids)):
                    return False
    submitted = [
        item for item in claims if item["plan_version_id"] == current["plan_version_id"]
        and item["receipt"].get("status") == "submitted"
    ]
    metrics = {item["claim"].get("metric_id") for item in submitted if item["claim"]["claim_type"] != "fact"}
    fact_status = {
        ref: item["receipt"].get("status") for item in claims
        if item["plan_version_id"] == current["plan_version_id"] and item["claim"]["claim_type"] == "fact"
        for ref in item["claim"]["evidence_refs"]
    }
    facts = {ref for ref, status in fact_status.items() if status == "submitted"}
    return (
        {metric["id"] for metric in current["definition"]["metric_definitions"]} <= metrics
        and set(snapshot["scope"]["fact_refs"]) <= facts
    )
