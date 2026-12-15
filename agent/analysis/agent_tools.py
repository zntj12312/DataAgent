
"""Native tools for plans, sandboxed candidate execution and execution-bound claims."""

import asyncio
import base64
from functools import wraps
from hashlib import sha256
import re
import sqlite3
from time import time
from typing import Literal
import os
from uuid import UUID, uuid5

from langchain.tools import ToolRuntime
from langchain_core.tools import StructuredTool
from pydantic import ConfigDict, Field

from sandbox_runtime.tools import RuntimeArgs
from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.sandbox.overwrite import unwrap_sandbox
from cleaning import workspace
from cleaning.isolation import IsolationCleanupUncertain, IsolationError

from . import runner, intent, markdown_plan, executed, script_feedback
from .agent_contracts import (
    ASSISTANT, CONTEXT, EXECUTE, MAX_FEEDBACK_BYTES, MAX_SOURCE_BYTES, PROPOSE,
    STAGE, STATISTICAL, SUBMIT, Claim, Plan, ScopeFields,
    batch_plan, bind_metric_view, bind_plan, canonical, digest, is_autonomous,
    make_batches, metric_scope, plan_preserves_scope,
)
from .agent_journal import JournalUnavailable, _remaining, failure, for_thread

IN_FLIGHT: dict[UUID, asyncio.Task] = {}
OWNER = re.compile(r"fastapi-[a-f0-9]{32}")
IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
CONTROL_ERRORS = (OSError, ValueError, sqlite3.Error)


def identity(runtime):
    context = runtime.context or {}
    if context.get("agent_name") != ASSISTANT or context.get("is_internal") is not True:
        raise JournalUnavailable("analysis_run_unauthorized")
    owner = resolve_runtime_user_id(runtime)
    if not OWNER.fullmatch(owner):
        raise JournalUnavailable("analysis_run_unauthorized")
    return owner, UUID(str(context["thread_id"])), UUID(str(context["run_id"]))


def _open_run(runtime):
    owner, thread, run = identity(runtime)
    return for_thread(thread, owner), run


def has_outer_sandbox(state, context) -> bool:
    """ModelRequest and ToolRuntime carry graph state in different places."""
    sandbox, _ = unwrap_sandbox(state.get("sandbox"))
    return bool((sandbox and sandbox.get("sandbox_id")) or (context or {}).get("sandbox_id"))


def _current_plan(state, plan_version_id):
    if (not markdown_plan.approved(state) or not state["plans"]
            or state["plans"][-1]["plan_version_id"] != str(plan_version_id)):
        return None
    return state["plans"][-1]


def _record_plan(snapshot, state, plan, run, *, narrative=None):
    approved = ScopeFields.model_validate({
        key: snapshot["scope"][key] for key in ScopeFields.model_fields
    }).model_dump(mode="json") | {"fact_refs": snapshot["scope"]["fact_refs"]}
    definition = bind_plan(plan, approved, snapshot["analysis_goal"])
    if narrative is not None:
        if not intent.available(snapshot) or not workspace.enabled():
            return failure("analysis_plan_scope_mismatch")
        definition["intent"] = narrative.intent
        definition["limitations"] = narrative.limitations
    else:
        if any(m.method == intent.METHOD for m in plan.metric_definitions):
            return failure("analysis_plan_scope_mismatch")
        try:
            for metric in definition["metric_definitions"]:
                bind_metric_view(snapshot, metric, metric_scope(approved, definition, metric["id"]))
        except ValueError:
            return failure("analysis_mixed_grains")
    if not plan_preserves_scope(approved, definition, snapshot["schema"]):
        return failure("analysis_plan_scope_mismatch")
    if narrative is None and snapshot.get("review_context"):
        from .plan_review import preflight
        issues=preflight(snapshot,definition)
        if issues:
            k=digest(issues)
            repeats=state.setdefault("plan_issues",{})
            repeats[k]=repeats.get(k,0)+1
            if repeats[k]>=2:
                state["stopped_reason"]="analysis_no_progress"
            return failure("analysis_requirements_missing")|{"issues":issues,"next":"Correct only these issues; keep all existing requirements."}
    fingerprint = digest({"input_sha256": snapshot["input_sha256"], "plan": definition})
    for record in state["plans"]:
        if record["definition"]["input_fingerprint"] == fingerprint:
            if record is not state["plans"][-1]:
                return failure("analysis_plan_superseded")
            if record.get("review",{}).get("decision")=="revise":
                state["stopped_reason"]="analysis_no_progress"
                return failure("analysis_no_progress")
            return {"status": "ok", "data": record}
    if policy := snapshot.get("batch_policy"):
        remaining = {
            "version": policy["version"],
            "size": policy["size"],
            "executions": snapshot["budget"]["executions"] - state["usage"]["executions"],
            "submissions": (snapshot["budget"]["submissions"] - state["usage"]["submissions"]
                              - len(approved["fact_refs"])),
        }
        try:
            batches = make_batches(definition["metric_definitions"], remaining)
        except ValueError:
            state["stopped_reason"] = "analysis_batch_budget_exhausted"
            return failure(state["stopped_reason"])
        definition["metric_batches"] = batches
    # Plans and staged code can be revised only within the configured action envelope.
    version = len(state["plans"]) + 1
    if version > snapshot["budget"]["executions"] + 1:
        return failure("analysis_plan_budget_exhausted")
    parent = state["plans"][-1]["plan_version_id"] if state["plans"] else None
    record = {
        "plan_version": version, "plan_version_id": str(uuid5(run, "plan:" + fingerprint)),
        "definition": definition | {
            "workflow_id": snapshot["workflow_id"],
            "source_data_version_id": snapshot["source_data_version_id"],
            "aggregation_methods": sorted({
                metric.method for metric in plan.metric_definitions if metric.method not in STATISTICAL
            }),
            "statistical_methods": sorted({
                metric.method for metric in plan.metric_definitions if metric.method in STATISTICAL
            }),
            "execution_budget": snapshot["budget"]["executions"],
            "input_fingerprint": fingerprint,
            "input_sha256": snapshot["input_sha256"],
            "plan_version": version,
            "previous_plan_version_id": parent,
        },
    }
    if len(canonical(record["definition"])) > 96 * 1024:
        return failure("analysis_plan_size_exceeded")
    state["plans"].append(record)
    return {"status": "ok", "data": record}


async def _context(runtime: ToolRuntime, field: str|None=None, view: str|None=None, evidence_id: str|None=None, offset: int=0):
    journal, run = _open_run(runtime)
    with journal.transaction() as (snapshot, state):
        if (status := journal.active(snapshot, state, str(run))) is not None:
            return failure(status)
        if field or view or evidence_id or offset:
            from .plan_review import lookup
            if not snapshot.get("review_context"):
                return failure("analysis_context_unavailable")
            try:
                page=lookup(snapshot,field,view=view,evidence_id=evidence_id,offset=offset)
            except (KeyError,ValueError,ArithmeticError):
                return failure("analysis_context_unavailable")
            return {"status":"ok","data":page}
        projection = {
            "analysis_goal": snapshot["analysis_goal"], "schema": snapshot["schema"],
            "source_data_version_id": snapshot["source_data_version_id"], "scope": snapshot["scope"],
            "facts": {
                key: {name: fact.get(name) for name in ("ref", "raw_value", "value", "unit", "location", "field_id")}
                for key, fact in snapshot["facts"].items() if key in snapshot["scope"]["fact_refs"]
            },
        }
        if snapshot.get("report_requirements"):
            projection["report_requirements"] = snapshot["report_requirements"]
        if is_autonomous(snapshot["scope"]):
            projection["planning_mode"] = "autonomous"
            if snapshot.get("source_links"):
                projection["source_primary"]=snapshot["source_links"]["primary"]
            if snapshot.get("views"):
                from .plan_review import field_context

                projection["views"] = {
                    name: {k: view[k] for k in ("dimensions", "measures", "grain")}
                    for name, view in snapshot["views"].items()
                }
                projection["schema"] = {"fields": [
                    field_context(f)
                    for f in snapshot["schema"]["fields"]
                ]}
            projection["row_count"] = len(snapshot["rows"])
            date_fields = [
                field["field_id"] for field in snapshot["schema"]["fields"]
                if field["data_type"] in {"date", "datetime", "month"}
            ]
            ranges = {}
            for field in date_fields:
                start = end = None
                for row in snapshot["rows"]:
                    value = row["values"].get(field)
                    if value is not None:
                        start = value if start is None else min(start, value)
                        end = value if end is None else max(end, value)
                if start is not None:
                    ranges[field] = {"min": start, "max": end}
            projection["calendar_extents"] = ranges
        if context:=snapshot.get("review_context"):
            from .plan_review import profile, view_checks
            projection["planning_context"]={k:v for k,v in context.items() if k!="sources"}
            projection["planning_context"]["profiles"]=profile(snapshot)
            projection["planning_context"]["view_checks"]=view_checks(snapshot)
            projection["planning_context"]["evidence_index"]=[
                {k:s[k] for k in ("id","field_id","chosen","unit","location","kind","document_id") if k in s}
                for s in context.get("sources",[])]
        return {"status": "ok", "data": projection}


def _plan_part(state, plan, index, count):
    """Assemble ordered parts in the same journal transaction as plan acceptance."""
    if count < 1 or index < 0 or index >= count:
        raise ValueError("invalid_part")
    body = plan.model_dump(mode="json")
    pending = state.get("pending_parts", [])
    if count == 1:
        if pending:
            raise ValueError("incomplete_plan")
        return plan
    if not body["metric_definitions"] or index > len(pending):
        raise ValueError("invalid_part")
    part = {"count": count, "body": body}
    if index < len(pending):
        if pending[index] != part:
            raise ValueError("part_mismatch")
        return None
    if pending and pending[0]["count"] != count:
        raise ValueError("part_count_mismatch")
    items = [p["body"] for p in pending] + [body]
    base = items[0]
    if any(i[k] != value for i in items for k, value in base.items()
           if k not in {"metric_definitions", "metric_scopes"}):
        raise ValueError("part_scope_mismatch")
    combined = Plan.model_validate(base | {
        "metric_definitions": [m for item in items for m in item["metric_definitions"]],
        "metric_scopes": {k: v for item in items for k, v in item["metric_scopes"].items()},
    })
    if len(canonical(combined.model_dump(mode="json"))) > 96 * 1024:
        raise ValueError("oversized_plan")
    if index + 1 == count:
        return combined
    state["pending_parts"] = [*pending, part]
    return None


async def _submit_plan(runtime: ToolRuntime, plan=None, file=None, part_index=0,
                       part_count=1, proposal_id="default", markdown=None):
    if workspace.enabled() and os.getenv("DATAAGENT_P3_DEEPSEEK") == "1":
        journal, run = _open_run(runtime)
        with journal.transaction() as (snap, state):
            if (status := journal.active(snap, state, str(run))) is not None:
                return failure(status)
            if intent.available(snap) and markdown_plan.uses_markdown(snap, state):
                if ((markdown is None and file != markdown_plan.FILE)
                        or (markdown is not None and (
                            file is not None or proposal_id != "default"
                            or (snap.get("review_context") or {}).get("result_protocol") != executed.ARTIFACT
                        ))
                        or plan is not None or part_index or part_count != 1):
                    return failure("analysis_markdown_required")
                if proposal_id != "default" and proposal_id != markdown_plan.file_id(state):
                    return failure("analysis_markdown_changed")
                if has_outer_sandbox(runtime.state, runtime.context):
                    return failure("analysis_outer_sandbox_held")
                return markdown_plan.submit(snap, state, run, markdown=markdown)
    if markdown is not None or file is not None or plan is None:
        return failure("analysis_plan_scope_mismatch")
    return await _propose(plan, runtime, part_index, part_count, proposal_id)


async def _propose(
    plan: intent.Intent | Plan, runtime: ToolRuntime, part_index: int = 0, part_count: int = 1,
    proposal_id: str = "default",
):
    journal, run = _open_run(runtime)
    with journal.transaction() as (snapshot, state):
        if (status := journal.active(snapshot, state, str(run))) is not None:
            return failure(status)
        if isinstance(plan, intent.Intent):
            if part_index or part_count != 1 or state.get("pending_parts"):
                return failure("analysis_plan_part_invalid")
            return _record_plan(snapshot, state, plan.bind(snapshot["scope"]), run, narrative=plan)
        # A retransmission of any accepted part must not reopen a proposal or
        # accidentally close a different revision with the same common scope.
        multipart = part_count > 1
        if multipart and (receipt := state.get("accepted_parts", {}).get(proposal_id)):
            keys = receipt["digests"]
            if not (0 <= part_index < part_count == len(keys)) or keys[part_index] != digest(plan.model_dump(mode="json")):
                return failure("analysis_plan_part_invalid")
            if state.get("pending_parts") or receipt["version"] != state["plans"][-1]["plan_version_id"]:
                return failure("analysis_plan_superseded")
            return {"status": "ok", "data": state["plans"][-1]}
        if state.get("pending_parts") and state.get("pending_proposal") != proposal_id:
            return failure("analysis_plan_part_invalid")
        if part_count > snapshot["budget"]["model_calls"]:
            return failure("analysis_plan_part_invalid")
        if snapshot.get("batch_policy") and is_autonomous(snapshot["scope"]):
            # Match FastAPI's preserving-unit operations before consuming an
            # execution. An unspecified unit is not authority to invent one.
            units = {field["field_id"]: field.get("unit") for field in snapshot["schema"]["fields"]}
            for metric in plan.metric_definitions:
                if (metric.method in {"sum", "avg", "min", "max", "compare", "mean_ci", "welch_ttest", "leading_group"}
                        and metric.field in units and metric.unit != units[metric.field]):
                    return failure("analysis_unit_mismatch") | {
                        "metric_id": metric.id, "expected_unit": units[metric.field],
                        "next": "Resubmit the same metrics with the field unit. Use null if unspecified.",
                    }
        try:
            merged = _plan_part(state, plan, part_index, part_count)
        except ValueError:
            return failure("analysis_plan_part_invalid")
        if merged is None:
            state["pending_proposal"] = proposal_id
            return {"status": "ok", "data": {"next_part": len(state["pending_parts"])}}
        result = _record_plan(snapshot, state, merged, run)
        if multipart and result["status"]=="analysis_requirements_missing":
            state.pop("pending_parts",None)
            state.pop("pending_proposal",None)
        if multipart and result["status"] == "ok":
            parts = state.pop("pending_parts")
            state.pop("pending_proposal")
            state.setdefault("accepted_parts", {})[proposal_id] = {
                "version": result["data"]["plan_version_id"],
                "digests": [digest(p["body"]) for p in parts] + [digest(plan.model_dump(mode="json"))],
            }
        return result


def _done(state, plan, index):
    batches = plan["definition"].get("metric_batches")
    if not batches:
        return False
    if plan["definition"].get("result_tables") or executed.active(plan["definition"]):
        progress = intent.progress(state, plan.get("review", {}))
        return set(batches[index]) <= set(progress.get("submitted", []))
    # Journal JSON keys are sorted by UUID, not by submission time.
    latest = {
        c["claim"]["metric_id"]: c["receipt"].get("status")
        for c in sorted(state["claims"].values(), key=lambda item: item["sequence"])
        if c["plan_version_id"] == plan["plan_version_id"] and c["claim"]["claim_type"] != "fact"
    }
    return all(latest.get(mid) == "submitted" for mid in batches[index])


def _batch_available(snapshot, state, plan, index):
    if (snapshot.get("batch_policy") or {}).get("version") != 2:
        return True
    usage, budget = state["usage"], snapshot["budget"]
    batches = plan["definition"].get("metric_batches")
    count = len(batches[index]) if batches else 0
    if (usage["executions"] >= budget["executions"]
            or usage["submissions"] + count > budget["submissions"]):
        state["stopped_reason"] = "analysis_batch_budget_exhausted"
        return False
    return True


async def _shell(command: str, runtime: ToolRuntime, script_revision: str | None = None):
    if not workspace.enabled() or has_outer_sandbox(runtime.state, runtime.context):
        return failure("workspace_disabled")
    journal, run = _open_run(runtime)
    call = getattr(runtime, "tool_call_id", None)
    if not call:
        return failure("workspace_call_id_required")
    resource = uuid5(run, "workspace:" + call)
    key = str(resource)
    fingerprint = digest(command)
    with journal.transaction() as (snapshot, state):
        if (status := journal.active(snapshot, state, str(run))) is not None:
            return failure(status)
        session = state.setdefault("workspace", {"files": {}, "receipts": {}})
        receipts = session["receipts"]
        if entry := receipts.get(key):
            if entry["command_sha256"] != fingerprint:
                return failure("workspace_replay_mismatch")
            return entry.get("reply") or failure("analysis_phase_unconfirmed")
        if len(receipts) >= snapshot["budget"]["model_calls"]:
            return failure("workspace_turn_limit")
        if any(op["finished_at"] is None for op in state["operations"].values()):
            return failure("analysis_phase_unconfirmed")
        data = runner.workspace_input(snapshot)
        if state["plans"]:
            data["plan"] = state["plans"][-1]["definition"]
        inputs = {"data.json": workspace.encode(data)}
        if "turn-" in command:
            from model_window import recall
            from .execution_context import window
            from .agent_boundary import _reply
            messages = runtime.state.get("messages", [])
            if state["plans"]:
                definition = state["plans"][-1]["definition"]
                if definition.get("draft_id"):
                    messages = window(messages, definition, _reply)
            inputs.update(recall(command, messages))
        if state.get("markdown_plans"):
            from .context_board import files as context_files
            inputs.update(context_files(snapshot,state))
            inputs[markdown_plan.FILE] = markdown_plan.active(state)["definition"]["intent"].encode()
        files = session["files"]
        if script_revision is not None and script_feedback.revision(files, command=command) != script_revision:
            return failure("workspace_script_changed")
        plan = state["plans"][-1] if state["plans"] else None
        receipts[key] = {"command_sha256": fingerprint}
        state["operations"][key] = {"started_at": time(), "finished_at": None, "kind": "workspace"}
        remaining = _remaining(state, snapshot, "seconds")

    def work():
        obs, updated = workspace.execute(runner.configured_image(), resource.hex, command, inputs, files)
        return {"observation": obs, "files": updated}

    def record(session, result, blocked):
        if blocked:
            result = failure(blocked)
        elif "observation" in result:
            session["files"] = result["files"]
            observation = result["observation"]
            if plan and executed.artifact(plan["definition"]):
                problem = script_feedback.diagnose(observation.get("stderr"), session["files"])
                if problem:
                    # A successful final command (e.g. tail) can hide a Python failure.
                    observation["python_failure"] = script_feedback.remember(session, problem, plan["plan_version_id"])
            result = {"status": "ok", "data": observation}
        session["receipts"][key]["reply"] = result
        return result

    return await _tracked(resource, _run_and_save(journal, run, resource, "workspace", work, record), remaining)


async def _stage_script(plan_version_id: UUID, runtime: ToolRuntime, batch_index: int = 0,
                        source: str | None = None, script: str | None = None, script_revision: str | None = None):
    if (script is None) == (source is None):
        return failure("analysis_choose_script_or_source")
    if script is not None:
        if not workspace.enabled() or not script.endswith(".py"):
            return failure("workspace_script_required")
        journal, run = _open_run(runtime)
        with journal.transaction(read_only=True) as (snapshot, state):
            if (status := journal.active(snapshot, state, str(run))) is not None:
                return failure(status)
            files = state.get("workspace", {}).get("files", {})
            if script_revision is not None and script_feedback.revision(files, script=script) != script_revision:
                return failure("workspace_script_changed")
            content = files.get(script)
            if not content:
                return failure("workspace_script_unavailable")
            source = base64.b64decode(content, validate=True).decode("utf8")
    return await _stage(plan_version_id, source, runtime, batch_index)


async def _stage(plan_version_id: UUID, source: str, runtime: ToolRuntime, batch_index: int = 0):
    journal, run = _open_run(runtime)
    source_bytes = source.encode()
    if not source.strip() or len(source_bytes) > executed.MAX_SCRIPT:
        return failure("analysis_code_limit")
    try:
        if not workspace.enabled():
            runner.check_source(source)
    except IsolationError as error:
        return failure(error.code)
    with journal.transaction() as (snapshot, state):
        if (status := journal.active(snapshot, state, str(run))) is not None:
            return failure(status)
        plan = _current_plan(state, plan_version_id)
        if not plan or state.get("pending_parts"):
            return failure("analysis_plan_unavailable")
        from .plan_review import review_ok
        if not review_ok(snapshot,plan):
            return failure("analysis_review_required")
        direct = executed.active(plan["definition"])
        if not direct and len(source_bytes) > MAX_SOURCE_BYTES:
            return failure("analysis_code_limit")
        batches = plan["definition"].get("metric_batches")
        if batch_index < 0 or batch_index >= (len(batches) if batches else 1):
            return failure("analysis_batch_invalid")
        fingerprint = sha256(source_bytes).hexdigest()
        suffix = f":{batch_index}" if batches or direct else ""
        code_ref = str(uuid5(run, f"code:{plan_version_id}:{fingerprint}{suffix}"))
        if code_ref not in state["codes"]:
            if _done(state, plan, batch_index):
                return failure("analysis_batch_already_submitted")
            if not _batch_available(snapshot, state, plan, batch_index):
                return failure(state["stopped_reason"])
            if len(state["codes"]) >= max(1, snapshot["budget"]["executions"] * 2):
                return failure("analysis_code_budget_exhausted")
            state["codes"][code_ref] = {
                "code_ref": code_ref, "code_sha256": fingerprint, "source": source,
                "plan_version_id": str(plan_version_id),
                **({"batch_index": batch_index} if batches or direct else {}),
            }
        return {"status": "ok", "data": {
            "code_ref": code_ref, "code_sha256": fingerprint,
            "next": {"tool": EXECUTE, "plan_version_id": str(plan_version_id), "code_ref": code_ref},
        }}


def _execution_feedback(attempt):
    if attempt["status"] != "succeeded":
        return failure(attempt.get("failure_code") or attempt["status"])
    candidate = attempt["candidate"]
    return {"status": "ok", "data": {
        "attempt_id": attempt["attempt_id"], "candidate": candidate,
        "candidate_sha256": attempt["candidate_sha256"],
    }}


def _submission_feedback(entry):
    receipt = entry["receipt"]
    if receipt["status"] != "submitted":
        return failure(receipt["code"])
    return {"status": "ok", "data": {"claim_id": entry["claim_id"], "receipt": {
        "status": "submitted", "method": receipt["method"],
    }}}


def _released(finished, resource_id):
    IN_FLIGHT.pop(resource_id, None)
    if not finished.cancelled():
        finished.exception()


async def _tracked(resource_id, worker, timeout):
    task = asyncio.create_task(worker)
    IN_FLIGHT[resource_id] = task
    task.add_done_callback(lambda finished: _released(finished, resource_id))
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except TimeoutError:
        return failure("analysis_deadline_exceeded")


async def _run_and_save(journal, run, resource_id, operation, work, record):
    cleanup_certain = True
    try:
        result = await asyncio.to_thread(work)
    except IsolationCleanupUncertain:
        result = failure("analysis_cleanup_unconfirmed")
        cleanup_certain = False
    except runner.ScriptFailure as error:
        result = failure(error.code) | {"diagnostic": error.diagnostic}
    except IsolationError as error:
        result = failure(error.code)
    except CONTROL_ERRORS:
        result = failure("analysis_phase_failed")
    with journal.transaction() as (snapshot, state):
        blocked = journal.active(snapshot, state, str(run))
        if cleanup_certain:
            state["operations"][str(resource_id)]["finished_at"] = time()
        if operation == "attempts":
            return record(state[operation], result, blocked, state)
        return record(state[operation], result, blocked)


async def _execute_request(
    plan_version_id: UUID, runtime: ToolRuntime, code_ref: UUID | None = None,
    script: str | None = None, source: str | None = None, script_revision: str | None = None,
):
    """One model decision, two durable steps. Keep the old code_ref replay contract."""
    if code_ref is not None:
        if script is not None or source is not None or script_revision is not None:
            return failure("analysis_choose_script_or_source")
    else:
        if not workspace.enabled() or os.getenv("DATAAGENT_P3_DEEPSEEK") != "1":
            return failure("analysis_code_unavailable")
        journal, run = _open_run(runtime)
        with journal.transaction(read_only=True) as (snapshot, state):
            if (status := journal.active(snapshot, state, str(run))) is not None:
                return failure(status)
            plan = _current_plan(state, plan_version_id)
            if not plan or not executed.artifact(plan["definition"]):
                return failure("analysis_plan_unavailable")
            if has_outer_sandbox(runtime.state, runtime.context):
                return failure("analysis_outer_sandbox_held")
        staged = await _stage_script(
            plan_version_id, runtime, source=source, script=script, script_revision=script_revision
        )
        if staged["status"] != "ok":
            return staged
        code_ref = UUID(staged["data"]["code_ref"])
    return await _execute(plan_version_id, code_ref, runtime)


async def _execute(plan_version_id: UUID, code_ref: UUID, runtime: ToolRuntime):
    journal, run = _open_run(runtime)
    attempt_id = uuid5(run, f"execute:{plan_version_id}:{code_ref}")
    with journal.transaction() as (snapshot, state):
        if (status := journal.active(snapshot, state, str(run))) is not None:
            return failure(status)
        plan = _current_plan(state, plan_version_id)
        code = state["codes"].get(str(code_ref))
        if not plan or not code or code["plan_version_id"] != str(plan_version_id):
            return failure("analysis_code_unavailable")
        if (attempt := state["attempts"].get(str(attempt_id))) is not None:
            return _execution_feedback(attempt)
        index = code.get("batch_index", 0)
        from .plan_review import review_ok
        if not review_ok(snapshot,plan):
            return failure("analysis_review_required")
        if _done(state, plan, index):
            return failure("analysis_batch_already_submitted")
        if state.get("pending_parts"):
            return failure("analysis_plan_incomplete")
        if has_outer_sandbox(runtime.state, runtime.context):
            state["outer_sandbox_blocks"] += 1
            return failure("analysis_outer_sandbox_held")
        if not _batch_available(snapshot, state, plan, index):
            return failure(state["stopped_reason"])
        if (status := journal.reserve(snapshot, state, "executions", str(attempt_id))) is not None:
            return failure(status)
        state["attempts"][str(attempt_id)] = code | {
            "attempt_id": str(attempt_id), "status": "running", "sequence": state["usage"]["executions"],
            "candidate": None, "candidate_sha256": None, "environment": None,
        }
        runner_snapshot = {k:v for k,v in snapshot.items() if k!="review_context"} | {"plan": batch_plan(plan["definition"], index)}
        batches = plan["definition"].get("metric_batches")
        remaining = _remaining(state, snapshot, "seconds")

    def record(attempts, result, blocked, current):
        attempt = attempts[str(attempt_id)]
        candidate = result.get("candidate")
        environment = result.get("environment")
        problem = None
        if "status" in result or blocked:
            error_code = blocked or result["status"]
            attempt["status"] = "execution_uncertain" if error_code == "analysis_cleanup_unconfirmed" else "failed"
            attempt["failure_code"] = error_code
            if not blocked and result.get("diagnostic"):
                session = current.setdefault("workspace", {"files": {}, "receipts": {}})
                problem = result["diagnostic"]
                encoded = base64.b64encode(code["source"].encode()).decode()
                for name, content in session["files"].items():
                    if name.endswith(".py") and content == encoded:
                        problem["file"] = name
                        break
                script_feedback.remember(session, problem, str(plan_version_id))
        elif (
            result.get("code_sha256") != code["code_sha256"]
            or result.get("input_sha256") != digest(runner_snapshot)
            or not isinstance(candidate, dict)
            or not isinstance(candidate.get("results"), dict)
            or not isinstance(environment, str) or not IMAGE.fullmatch(environment)
            or len(canonical(candidate)) > (executed.MAX_RESULT if executed.active(plan["definition"]) else MAX_FEEDBACK_BYTES)
            or result.get("candidate_sha256") != digest(candidate)
        ):
            attempt.update(status="failed", failure_code="analysis_candidate_invalid")
        elif executed.active(plan["definition"]) and not executed.artifact(plan["definition"]) and (
            not _current_plan(current, plan_version_id)
            or not result.get("output_metadata")
            or (problem := executed.attach(snapshot, current["plans"][-1], result["output_metadata"]))
        ):
            attempt.update(status="failed", failure_code=problem or "analysis_candidate_invalid")
        elif batches and set(candidate["results"]) != set(batches[index]):
            attempt.update(status="failed", failure_code="analysis_batch_metrics_mismatch")
        else:
            current.get("workspace", {}).pop("last_script_error", None)
            attempt.update({
                "status": "succeeded", "environment": environment, "candidate": candidate,
                "candidate_sha256": result["candidate_sha256"], "wall_ms": result.get("wall_ms"),
                "runner_input_sha256": result["input_sha256"],
            })
        return _execution_feedback(attempt)

    return await _tracked(
        attempt_id,
        _run_and_save(
            journal, run, attempt_id, "attempts",
            lambda: runner.run_candidate(code["source"], runner_snapshot, attempt_id), record,
        ),
        remaining,
    )


def _candidate_matches(attempt, claim):
    if not attempt or claim.evidence_refs != [attempt["attempt_id"]]:
        return False
    value = attempt["candidate"]["results"].get(claim.metric_id)
    return canonical(value) == canonical(claim.model_dump(mode="json")["value"])


async def _submit(plan_version_id: UUID, attempt_id: UUID | None, claim: Claim, runtime: ToolRuntime):
    journal, run = _open_run(runtime)
    body = claim.model_dump(mode="json")
    claim_id = uuid5(run, "claim:" + digest([str(plan_version_id), str(attempt_id), body]))
    receipt_id = uuid5(run, f"submission:{claim_id}")
    with journal.transaction() as (snapshot, state):
        if (status := journal.active(snapshot, state, str(run))) is not None:
            return failure(status)
        plan = _current_plan(state, plan_version_id)
        attempt = state["attempts"].get(str(attempt_id))
        if plan and executed.artifact(plan["definition"]) != (claim.claim_type == "analysis"):
            return failure("analysis_claim_link_invalid")
        if body["source_dataset_version"] != snapshot["source_data_version_id"]:
            return failure("analysis_claim_link_invalid")
        if not plan or (claim.claim_type != "fact" and (
            not attempt or attempt["status"] != "succeeded" or attempt["plan_version_id"] != str(plan_version_id)
        )) or (claim.claim_type == "fact" and attempt_id is not None):
            return failure("analysis_claim_link_invalid")
        from .plan_review import review_ok
        if not review_ok(snapshot,plan):
            return failure("analysis_review_required")
        if (prior := state["claims"].get(str(claim_id))) is not None:
            return _submission_feedback(prior)
        if state.get("pending_parts"):
            return failure("analysis_plan_incomplete")
        if plan["definition"].get("intent") and attempt and any(
            item["attempt_id"] == str(attempt_id) and item["claim"]["metric_id"] == claim.metric_id
            for item in state["claims"].values()
        ):
            return failure("analysis_claim_already_recorded")
        if attempt and any(
            other["plan_version_id"] == attempt["plan_version_id"]
            and other.get("batch_index", 0) == attempt.get("batch_index", 0) and other["sequence"] > attempt["sequence"]
            for other in state["attempts"].values()
        ):
            return failure("analysis_attempt_superseded")
        if has_outer_sandbox(runtime.state, runtime.context):
            state["outer_sandbox_blocks"] += 1
            return failure("analysis_outer_sandbox_held")
        if claim.claim_type == "fact":
            refs = claim.evidence_refs
            if not refs or not set(refs) <= set(snapshot["scope"]["fact_refs"]):
                return failure("analysis_claim_link_invalid")
            for ref in refs:
                fact = snapshot["facts"].get(ref, {})
                if not fact.get("source_sha256") or fact["value"] != body["value"] or fact["unit"] != body["unit"]:
                    return failure("analysis_claim_link_invalid")
        elif not _candidate_matches(attempt, claim) or claim.metric_id not in attempt["candidate"]["results"]:
            return failure("analysis_claim_link_invalid")

        # A submission is an immutable link to the executed bytes or a source fact.
        # The existing budget field bounds the number of persisted claims.
        chart = bool(attempt and claim.claim_type != "analysis"
                     and "chart" in plan["definition"].get("expected_outputs", []))
        if any(op["finished_at"] is None for op in state["operations"].values()):
            return failure("analysis_phase_unconfirmed")
        if not _remaining(state, snapshot, "submissions"):
            return failure("analysis_submissions_exhausted")
        state["usage"]["submissions"] += 1
        method = "execution" if attempt else "source"
        entry = state["claims"][str(claim_id)] = {
            "claim_id": str(claim_id), "plan_version_id": str(plan_version_id),
            "receipt_id": str(receipt_id), "sequence": state["usage"]["submissions"],
            "attempt_id": str(attempt_id) if attempt else None,
            "claim": body,
            "receipt": {
                "method": method, "status": "submitted", "code": "submission_recorded",
                "evidence_sha256": digest([str(receipt_id), str(plan_version_id), str(attempt_id), body]),
            },
        }
        if not chart:
            return _submission_feedback(entry)
        state["operations"][str(receipt_id)] = {
            "kind": "analysis_chart", "started_at": time(), "finished_at": None
        }
        entry["receipt"].update(status="pending", code="analysis_chart_pending")
        remaining = _remaining(state, snapshot, "seconds")

    def record(claims, result, blocked):
        entry = claims[str(claim_id)]
        receipt = entry["receipt"]
        if blocked or result.get("status") or not result.get("chart_png"):
            receipt.update(status="failed", code=blocked or result.get("status") or "analysis_chart_failed")
        else:
            receipt.update(status="submitted", code="submission_recorded", chart_png=result["chart_png"])
        return _submission_feedback(entry)

    return await _tracked(
        receipt_id,
        _run_and_save(
            journal, run, receipt_id, "claims",
            lambda: runner.render_chart(body["value"], receipt_id), record,
        ),
        remaining,
    )


async def _submit_request(
    plan_version_id: UUID, runtime: ToolRuntime,
    attempt_id: UUID | None = None, claim: Claim | None = None, findings: dict[str, str] | None = None,
):
    if claim is not None:
        if findings is not None:
            return failure("analysis_finding_unbound")
        return await _submit(plan_version_id, attempt_id, claim, runtime)
    journal, run = _open_run(runtime)
    with journal.transaction() as (snapshot, state):
        if (status := journal.active(snapshot, state, str(run))) is not None:
            return failure(status)
        plan = _current_plan(state, plan_version_id)
        attempt = state["attempts"].get(str(attempt_id))
        if not plan or not attempt or (
            attempt["status"] != "succeeded" or attempt["plan_version_id"] != str(plan_version_id)
        ):
            return failure("analysis_claim_link_invalid")
        definition = plan["definition"]
        values = attempt["candidate"]["results"]
        index = attempt.get("batch_index", 0)
        metrics = batch_plan(definition, index)["metric_definitions"]
        if not metrics or any(metric["id"] not in values for metric in metrics):
            return failure("analysis_candidate_missing_metric")
        if executed.artifact(definition):
            findings = None
        if findings and (findings.keys() - {m["id"] for m in metrics} or any(
                not v.strip() or len(v) > 2000 for v in findings.values())):
            return failure("analysis_finding_unbound")
        claims = []
        for metric in metrics:
            scope = metric_scope(snapshot["scope"], definition, metric["id"])
            claims.append(Claim.model_validate({
                "claim_type": "analysis" if executed.artifact(definition) else "statistical" if metric["method"] in STATISTICAL else "numeric",
                "claim_text": "分析成果" if executed.artifact(definition) else (findings or {}).get(metric["id"], f"Candidate result for {metric['id']}."),
                "metric_id": metric["id"],
                "value": values[metric["id"]],
                "unit": metric["unit"],
                "formula": metric,
                "source_dataset_version": snapshot["source_data_version_id"],
                "filters": scope["filters"],
                "group_by": scope["dimensions"],
                "time_period": scope["time_range"],
                "evidence_refs": [str(attempt_id)],
            }))
    outcomes = []
    for candidate in claims:
        verdict = await _submit(plan_version_id, attempt_id, candidate, runtime)
        outcomes.append({"metric_id": candidate.metric_id} | verdict)
    result = {"status": "ok", "data": {"submissions": outcomes}}
    if batches := definition.get("metric_batches"):
        with journal.transaction(read_only=True) as (_, state):
            result["data"]["pending_batches"] = [
                i for i in range(len(batches)) if not _done(state, plan, i)
            ]
            result["data"]["batch_index"] = index
            if snapshot.get("review_context"):
                from .plan_review import repair_progress
                result["data"]["coverage"] = repair_progress(state,plan)
    return result


class P3Args(RuntimeArgs):
    model_config = ConfigDict(extra="forbid")


class ContextArgs(P3Args):
    field: str | None = Field(default=None,max_length=64)
    view: str | None = Field(default=None,max_length=64)
    evidence_id: str | None = Field(default=None,max_length=64)
    offset: int = Field(default=0, ge=0, lt=50000, strict=True)


class IntentArgs(P3Args):
    plan: intent.Intent


class MarkdownArgs(P3Args):
    file: Literal["analysis_plan.md"]


class DirectMarkdownArgs(P3Args):
    markdown: str | None = Field(default=None, min_length=1, max_length=65536)
    file: Literal["analysis_plan.md"] | None = None


class ProposeArgs(DirectMarkdownArgs):
    plan: intent.Intent | Plan | None = None
    part_index: int = Field(default=0, ge=0, strict=True)
    part_count: int = Field(default=1, ge=1, strict=True)
    proposal_id: str = Field(default="default", pattern=r"^[A-Za-z0-9_-]{1,64}$")


class StageArgs(P3Args):
    plan_version_id: UUID
    batch_index: int = Field(default=0, ge=0, strict=True)
    source: str = Field(min_length=1, max_length=MAX_SOURCE_BYTES)


class FileStageArgs(P3Args):
    plan_version_id: UUID
    batch_index: int = Field(default=0, ge=0, strict=True)
    source: str | None = Field(default=None, min_length=1, max_length=MAX_SOURCE_BYTES)
    script: str | None = Field(default=None, min_length=1, max_length=240)


class ShellArgs(P3Args):
    command: str = Field(min_length=1, max_length=65536)


# Server-only stamps for DeerFlow's repeated-call detector. The model sees the base schemas.
class BoundShellArgs(ShellArgs):
    script_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class BoundStageArgs(FileStageArgs):
    script_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ExecuteArgs(P3Args):
    plan_version_id: UUID
    code_ref: UUID


class DirectExecuteArgs(P3Args):
    plan_version_id: UUID
    source: str | None = Field(default=None, min_length=1, max_length=executed.MAX_SCRIPT)
    script: str | None = Field(default=None, min_length=1, max_length=240)


class BoundExecuteArgs(DirectExecuteArgs):
    code_ref: UUID | None = None
    script_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class IntentSubmitArgs(P3Args):
    plan_version_id: UUID
    attempt_id: UUID
    findings: dict[str, str] | None = None


class SubmitArgs(P3Args):
    plan_version_id: UUID
    attempt_id: UUID | None = None
    claim: Claim | None = None
    findings: dict[str, str] | None = None


def _invalid_args(error):
    if any(item["loc"] == ("source",) and item["type"] == "missing" for item in error.errors()):
        return '{"status":"analysis_source_required","next":"Stage this batch again with full Python source."}'
    if any("outputs" in item["loc"] or "intent" in item["loc"] for item in error.errors()
           if item["type"] != "missing" or isinstance(item.get("input"), dict)
           and ("outputs" in item["input"] or "intent" in item["input"])):
        return '{"status":"invalid_analysis_intent","next":"Submit plan.intent and plan.outputs keyed by result ID. Include definition, inputs (field IDs), group_by, unit."}'
    if any("metric_definitions" in item["loc"] or "time_range" in item["loc"] for item in error.errors()):
        from .agent_contracts import plan_schema_feedback
        return canonical(plan_schema_feedback(error)).decode()
    return '{"status":"invalid_analysis_arguments"}'


def _tool(name, coroutine, args, description):
    @wraps(coroutine)
    async def guarded(*args, **kwargs):
        try:
            return await coroutine(*args, **kwargs)
        except (*CONTROL_ERRORS, KeyError, TypeError):
            return failure("analysis_context_unavailable")

    return StructuredTool.from_function(
        coroutine=guarded, name=name, args_schema=args,
        description=description, handle_validation_error=_invalid_args,
    )


analysis_context = _tool(CONTEXT, _context, ContextArgs, "Read authorized context. Optional: field/view and offset for samples, or evidence_id for a source quote.")
propose_analysis_plan = _tool(PROPOSE, _submit_plan, ProposeArgs, "Propose a versioned plan within the authorized scope.")
stage_analysis_code = _tool(
    STAGE, _stage, StageArgs,
    "Supply full Python source for every batch, including later batches. Earlier code is omitted from history. "
    "Read the immutable packet from INPUT and print a JSON results object.",
)
workspace_shell = _tool(workspace.NAME, _shell, BoundShellArgs, workspace.INSTRUCTIONS)
if workspace.enabled():
    stage_analysis_code = _tool(
        STAGE, _stage_script, BoundStageArgs,
        "Freeze one standalone .py script from the workspace by relative name or supply source. "
        "Use only one of script/source. Use the approved execution format. Formal execution is always isolated.",
    )
execute_analysis = _tool(
    EXECUTE, _execute_request, BoundExecuteArgs if workspace.enabled() else ExecuteArgs,
    "Run the staged candidate once in the isolated AnalysisExecutor.",
)
submit_analysis_claim = _tool(
    SUBMIT, _submit_request, SubmitArgs,
    "Submit executed results with plan_version_id and attempt_id. Optional findings maps result IDs to "
    "concise business observations or limitations for the writer. These are not evidence. "
    "The service binds evidence from the candidate. Supply claim only to submit a specific claim or source fact.",
)
