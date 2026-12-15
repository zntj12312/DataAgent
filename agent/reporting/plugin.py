"""Private P4 routes for owner-bound native runs and fixed Office phases."""

import asyncio
import os
import re
import sqlite3
from hashlib import sha256
from time import time
from uuid import UUID

from app.gateway.deps import get_run_manager, get_run_store
from fastapi import APIRouter, HTTPException, Request, Response

from documents.extraction import _require_thread
from cleaning.isolation import IsolationError, attempt_active, run_phase
from cleaning.runner_entry import PacketLimitError, decode_packet
from cleaning.workspace import enabled as cli_enabled

from .contracts import (
    ASSISTANT,
    MAX_OFFICE_BYTES,
    MAX_OFFICE_RESPONSE_BYTES,
    MAX_OUTCOME_BYTES,
    MAX_PREPARATION_BYTES,
    OFFICE_REQUEST,
    canonical,
    digest,
    preparation,
)
from .journal import for_thread, office_key
from .semantic import install_native_boundary
from .workspace import Session, candidate

ROUTER = APIRouter(prefix="/api/dataagent/v1/p4", include_in_schema=False)
NO_CACHE = {"Cache-Control": "private, no-store"}
STORAGE_ERRORS = (OSError, ValueError, sqlite3.Error)
ACTIVE = {"pending", "running"}
UNCERTAIN_CLEANUP_SECONDS = 20
ABANDONED_PHASE_SECONDS = 65
IN_FLIGHT: dict[str, asyncio.Task] = {}
IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
SAFE_PROBLEM = re.compile(r"[a-z][a-z0-9_]{0,48}")


async def _read(request: Request, limit: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, detail="report_input_limit", headers=NO_CACHE)
        body.extend(chunk)
    return bytes(body)


def _validation_failure(error):
    if isinstance(error, PacketLimitError):
        return HTTPException(413, detail="report_input_limit", headers=NO_CACHE)
    return HTTPException(422, detail="report_input_invalid", headers=NO_CACHE)


@ROUTER.post("/threads/{thread_id}/preparation")
async def prepare(thread_id: UUID, request: Request, response: Response):
    owner = await _require_thread(request, thread_id)
    body = await _read(request, MAX_PREPARATION_BYTES)
    try:
        packet = preparation(decode_packet(body))
    except (ValueError, TypeError, RecursionError) as error:
        raise _validation_failure(error) from None
    try:
        unchanged = await asyncio.to_thread(for_thread(thread_id, owner, create=True).prepare, packet)
    except STORAGE_ERRORS:
        raise HTTPException(503, detail="report_preparation_unavailable", headers=NO_CACHE) from None
    if not unchanged:
        raise HTTPException(409, detail="report_preparation_changed", headers=NO_CACHE)
    response.headers.update(NO_CACHE)
    return {"sha256": digest(packet)}


@ROUTER.get("/threads/{thread_id}/runs/{run_id}/outcome")
async def outcome(thread_id: UUID, run_id: UUID, request: Request) -> Response:
    owner = await _require_thread(request, thread_id)
    run = await get_run_store(request).get(str(run_id), user_id=owner)
    if not run or run.get("thread_id") != str(thread_id) or run.get("assistant_id") != ASSISTANT:
        raise HTTPException(404, detail="report_outcome_unavailable", headers=NO_CACHE)
    if run.get("status") in ACTIVE:
        raise HTTPException(409, detail="report_run_active", headers=NO_CACHE)
    if run.get("status") != "success":
        raise HTTPException(422, detail="report_outcome_unavailable", headers=NO_CACHE)
    try:
        result = await asyncio.to_thread(for_thread(thread_id, owner).outcome, str(run_id))
    except FileNotFoundError:
        result = None
    except STORAGE_ERRORS:
        raise HTTPException(503, detail="report_outcome_unavailable", headers=NO_CACHE) from None
    if result is None:
        raise HTTPException(422, detail="report_outcome_unavailable", headers=NO_CACHE)
    try:
        encoded = canonical(result, MAX_OUTCOME_BYTES)
    except PacketLimitError:
        raise HTTPException(413, detail="report_outcome_limit", headers=NO_CACHE) from None
    return Response(encoded, media_type="application/json", headers=NO_CACHE)


def resource_handle(owner, thread_id, operation):
    return sha256(f"p4-office:{owner}:{thread_id}:{operation}".encode()).hexdigest()[:32]


def _office_result(operation, result):
    if problem := result.get("office_problem"):
        if not isinstance(problem, str) or SAFE_PROBLEM.fullmatch(problem) is None:
            raise IsolationError("invalid_response")
        return None, "office:" + problem
    if operation == "inspect":
        fields = ("sections", "diagnostics", "historical_facts")
        valid = all(isinstance(result.get(key), list) for key in fields)
    elif operation == "render":
        valid = (
            isinstance(result.get("content_b64"), str)
            and isinstance(result.get("sha256"), str)
            and re.fullmatch(r"[a-f0-9]{64}", result["sha256"]) is not None
        )
    else:
        valid = isinstance(result.get("passed"), bool)
    if not valid:
        raise IsolationError("invalid_response")
    return result, None


def _diagnostics(session, exc):
    # Persist codes and digests only, never provider payloads, prompts or stdout.
    known = {"workspace_expected_command", "workspace_turn_limit", "workspace_no_progress", "workspace_context_capacity",
             "workspace_deadline", "report_retired", "workspace_reply", "template_reading_failed",
             "office_tool_corrections_exhausted", "office_provider_unavailable", "office_reply_incomplete",
             "missing_candidate", "projection_changed", "review_comparison_invalid", "review_scope", "review_reference"}
    code = exc.args[0] if type(exc) is ValueError and exc.args and isinstance(exc.args[0], str) else None
    return {"failure": code if code in known else type(exc).__name__, "workspace": session.receipt()}


async def _execute_office(journal, packet, operation, fingerprint, resource, image):
    result = session = None
    try:
        mode=packet["operation"]
        authored = packet.get("report", {}).get("protocol") == "model-cli.v2"
        if authored and mode == "render":
            from .authored import author
            if not cli_enabled() or os.getenv("DATAAGENT_P4_REPORT_DEEPSEEK") != "1":
                raise ValueError("unavailable_profile")
            session = Session(journal, resource, image)
            reply = await asyncio.to_thread(author, session, packet)
        else:
            reply = await asyncio.to_thread(run_phase, image, "report_" + mode, packet, attempt_key=resource)
        if not authored and cli_enabled() and mode == "render" and packet.get("report", {}).get("delivery") and not reply.get("office_problem"):
            session = Session(journal, resource, image)
            reply = await asyncio.to_thread(candidate, session, packet, reply)
        result, error = _office_result(mode, reply)
    except (IsolationError, OSError, TypeError, ValueError, RecursionError, KeyError, sqlite3.Error) as exc:
        if session:
            result = _diagnostics(session, exc)
        error = exc.code if isinstance(exc, IsolationError) else "invalid_response"
    try:
        await asyncio.to_thread(journal.finish_office, operation, fingerprint, result, error)
    except STORAGE_ERRORS:
        return None, "storage_unavailable"
    return result, error


def _forget(task, resource):
    IN_FLIGHT.pop(resource, None)
    if not task.cancelled():
        task.exception()


def _office_response(result, error):
    if error:
        if error.startswith("office:"):
            raise HTTPException(422, detail=error.removeprefix("office:"), headers=NO_CACHE)
        if error in {"input_limit", "output_limit"}:
            raise HTTPException(413, detail="report_office_limit", headers=NO_CACHE)
        if error == "candidate_failed":
            raise HTTPException(422, detail="report_office_failed", headers=NO_CACHE)
        raise HTTPException(503, detail="report_office_unavailable", headers=NO_CACHE)
    return Response(canonical(result, MAX_OFFICE_RESPONSE_BYTES), media_type="application/json", headers=NO_CACHE)


async def _review_once(journal, packet, operation, fingerprint, resource):
    from .review import evaluate

    session = None
    try:
        if packet["stage"] in {"report", "revise"} and "artifact_sha256" in packet["context"]:
            await asyncio.to_thread(
                journal.verified_artifact, packet["revision"], packet["context"]["artifact_sha256"]
            )
        session = Session(journal, resource) if cli_enabled() and packet["stage"] != "intent" else None
        result = await asyncio.to_thread(evaluate, packet, session=session)
        error = None
    except IsolationError as exc:
        result, error = None, exc.code
    except Exception as exc:  # noqa: BLE001 - finalize the reserved receipt even for unexpected provider failures
        result = _diagnostics(session, exc) if session else None
        error = "review_failed"
    try:
        await asyncio.to_thread(
            journal.finish_office, operation, fingerprint, result, error
        )
    except STORAGE_ERRORS:
        return None, "storage_unavailable"
    return result, error


@ROUTER.get("/threads/{thread_id}/review-mode")
async def review_mode(thread_id: UUID, request: Request, response: Response):
    await _require_thread(request, thread_id)
    response.headers.update(NO_CACHE)
    return {
        "mode": "deepseek"
        if os.environ.get("DATAAGENT_P4_REPORT_DEEPSEEK") == "1"
        else "offline"
    }


@ROUTER.post("/threads/{thread_id}/review")
async def review(thread_id: UUID, request: Request) -> Response:
    from .review import ReviewInput

    owner = await _require_thread(request, thread_id)
    body = await _read(request, MAX_OFFICE_BYTES)
    try:
        packet = ReviewInput.model_validate(decode_packet(body)).model_dump(mode="json")
        fingerprint = digest(packet)
    except (ValueError, TypeError, RecursionError) as exc:
        raise _validation_failure(exc) from None
    operation = "review:" + packet["stage"] + ":" + str(packet["revision"])
    resource = resource_handle(owner, thread_id, operation)
    try:
        journal = for_thread(thread_id, owner, create=True)
        status, prior = await asyncio.to_thread(
            journal.reserve_office, operation, fingerprint, resource
        )
    except STORAGE_ERRORS:
        raise HTTPException(
            503, detail="review_unavailable", headers=NO_CACHE
        ) from None
    if status == "cached":
        return _office_response(prior, None)
    if status == "active" and (task := IN_FLIGHT.get(resource)) is not None:
        return _office_response(*(await asyncio.shield(task)))
    if status != "start":
        raise HTTPException(409, detail="review_" + status, headers=NO_CACHE)
    task = asyncio.create_task(_review_once(journal, packet, operation, fingerprint, resource))
    IN_FLIGHT[resource] = task
    task.add_done_callback(lambda done: _forget(done, resource))
    return _office_response(*(await asyncio.shield(task)))


@ROUTER.post("/threads/{thread_id}/office")
async def office(thread_id: UUID, request: Request) -> Response:
    owner = await _require_thread(request, thread_id)
    raw = await _read(request, MAX_OFFICE_BYTES)
    try:
        packet = OFFICE_REQUEST.validate_json(raw).model_dump(mode="json")
        fingerprint = digest(packet)
    except (ValueError, TypeError, RecursionError) as error:
        raise _validation_failure(error) from None
    operation = packet["operation"]
    if operation in {"render", "verify"} and isinstance(packet["report"].get("delivery"), dict):
        try:
            operation = office_key(operation, packet["report"]["delivery"].get("revision", 0))
        except ValueError:
            raise HTTPException(422, detail="invalid_office_revision", headers=NO_CACHE) from None
    resource = resource_handle(owner, thread_id, operation)
    image = os.environ.get("DATAAGENT_P4_EXECUTOR_IMAGE", "")
    if IMAGE.fullmatch(image) is None:
        raise HTTPException(503, detail="report_office_unavailable", headers=NO_CACHE)
    try:
        journal = for_thread(thread_id, owner, create=True)
        state, prior = await asyncio.to_thread(journal.reserve_office, operation, fingerprint, resource)
    except STORAGE_ERRORS:
        raise HTTPException(503, detail="report_office_unavailable", headers=NO_CACHE) from None
    if state == "cached":
        return _office_response(prior, None)
    if state == "failed":
        return _office_response(None, prior)
    if state == "active" and (task := IN_FLIGHT.get(resource)) is not None:
        return _office_response(*(await asyncio.shield(task)))
    if state != "start":
        raise HTTPException(409, detail="report_office_" + state, headers=NO_CACHE)
    task = asyncio.create_task(_execute_office(journal, packet, operation, fingerprint, resource, image))
    IN_FLIGHT[resource] = task
    task.add_done_callback(lambda finished: _forget(finished, resource))
    return _office_response(*(await asyncio.shield(task)))


async def _retired_phase(phase):
    resource = phase["resource"]
    if resource in IN_FLIGHT or await asyncio.to_thread(attempt_active, resource):
        return False
    finished_at = phase["finished_at"]
    if finished_at is None:
        return time() - phase["started_at"] >= ABANDONED_PHASE_SECONDS
    if phase["error"] in {"cleanup_uncertain", "engine_unavailable", "deadline"}:
        return time() - finished_at >= UNCERTAIN_CLEANUP_SECONDS
    return True


@ROUTER.post("/threads/{thread_id}/retire")
async def retire(thread_id: UUID, request: Request, response: Response):
    owner = await _require_thread(request, thread_id)
    response.headers.update(NO_CACHE)
    try:
        phases = await asyncio.to_thread(for_thread(thread_id, owner, create=True).retire)
        if await get_run_manager(request).has_inflight(str(thread_id)):
            return {"released": False}
        runs = await get_run_store(request).list_by_thread(str(thread_id), user_id=owner)
        if any(run.get("status") in ACTIVE for run in runs):
            return {"released": False}
    except STORAGE_ERRORS:
        raise HTTPException(503, detail="report_retirement_unavailable", headers=NO_CACHE) from None
    for phase in phases:
        if not await _retired_phase(phase):
            return {"released": False}
    return {"released": True}


def install(registry, config):
    install_native_boundary()
    registry.routers((ROUTER,))
