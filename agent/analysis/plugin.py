
"""Private owner-bound P3 preparation, outcome and capacity reconciliation."""

import asyncio
import os
import sqlite3
from time import time
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import ValidationError

from app.gateway.deps import get_run_store
from app.gateway.internal_auth import create_internal_auth_headers
from documents.extraction import _bounded_json, _require_thread

from . import runner
from .agent_boundary import install_native_boundary
from .agent_contracts import ASSISTANT, MAX_OUTCOME_BYTES, MAX_PREPARATION_BYTES, Preparation, canonical, digest
from .agent_journal import JournalUnavailable, for_thread
from .agent_tools import IN_FLIGHT

ROUTER = APIRouter(prefix="/api/dataagent/v1/p3", include_in_schema=False)
NO_CACHE = {"Cache-Control": "private, no-store"}
UNCERTAIN_CREATE_SECONDS = 20
STORAGE_ERRORS = (OSError, ValueError, sqlite3.Error)


@ROUTER.post("/threads/{thread_id}/preparation")
async def prepare(thread_id: UUID, request: Request, response: Response):
    owner = await _require_thread(request, thread_id)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_PREPARATION_BYTES:
            raise HTTPException(413, detail="analysis_preparation_limit")
        raw.extend(chunk)
    try:
        body = Preparation.model_validate_json(raw).model_dump(mode="json", by_alias=True)
        encoded = canonical(body)
    except (ValidationError, ValueError, RecursionError):
        raise HTTPException(422, detail="analysis_preparation_invalid") from None
    if len(encoded) > MAX_PREPARATION_BYTES:
        raise HTTPException(413, detail="analysis_preparation_limit")
    try:
        stored = await asyncio.to_thread(for_thread(thread_id, owner, create=True).prepare, body)
    except STORAGE_ERRORS:
        raise HTTPException(503, detail="analysis_preparation_unavailable") from None
    if not stored:
        raise HTTPException(409, detail="analysis_preparation_changed")
    response.headers.update(NO_CACHE)
    return {"sha256": digest(body)}


def _has_bound_checkpoint(thread_id, run_id, owner):
    headers = create_internal_auth_headers(owner_user_id=owner)
    with httpx.Client(
        base_url=f"http://127.0.0.1:{int(os.environ['GATEWAY_PORT'])}", timeout=5, trust_env=False,
    ) as client:
        state = _bounded_json(client, f"/api/threads/{thread_id}/state", headers)
    human_messages = [
        message for message in state["values"]["messages"] if message.get("type") == "human"
    ]
    return (
        len(human_messages) == 1 and human_messages[0].get("additional_kwargs", {}).get("run_id") == str(run_id)
        and not state["values"].get("sandbox")
    )


@ROUTER.get("/threads/{thread_id}/runs/{run_id}/outcome")
async def outcome(thread_id: UUID, run_id: UUID, request: Request) -> Response:
    owner = await _require_thread(request, thread_id)
    run = await get_run_store(request).get(str(run_id), user_id=owner)
    if not run or run.get("thread_id") != str(thread_id) or run.get("assistant_id") != ASSISTANT:
        raise HTTPException(404, detail="analysis_outcome_unavailable")
    if run.get("status") in {"pending", "running"}:
        raise HTTPException(409, detail="analysis_run_active")
    try:
        successful = run.get("status") == "success" and await asyncio.to_thread(
            _has_bound_checkpoint, thread_id, run_id, owner,
        )
        result = await asyncio.to_thread(for_thread(thread_id, owner).export, str(run_id), successful=successful)
        encoded = canonical(result)
    except JournalUnavailable:
        raise HTTPException(422, detail="analysis_outcome_unavailable") from None
    except (*STORAGE_ERRORS, httpx.HTTPError, KeyError, TypeError):
        raise HTTPException(503, detail="analysis_outcome_unavailable") from None
    if len(encoded) > MAX_OUTCOME_BYTES:
        raise HTTPException(413, detail="analysis_outcome_limit")
    return Response(encoded, media_type="application/json", headers=NO_CACHE)


@ROUTER.post("/threads/{thread_id}/retire")
async def retire(thread_id: UUID, request: Request, response: Response):
    owner = await _require_thread(request, thread_id)
    response.headers.update(NO_CACHE)
    try:
        # Any reservation must now either be present in the ledger or rejected.
        operations = for_thread(thread_id, owner, create=True).retire()
    except STORAGE_ERRORS:
        raise HTTPException(503, detail="analysis_retirement_unavailable") from None
    for raw, operation in operations:
        resource = UUID(raw)
        if resource in IN_FLIGHT:
            return {"released": False}
        if not await asyncio.to_thread(runner.capacity_released, resource):
            return {"released": False}
        # A terminated Docker client can leave an acknowledged create pending.
        if operation["finished_at"] is None and time() - operation["started_at"] < UNCERTAIN_CREATE_SECONDS:
            return {"released": False}
    return {"released": True}


def install(registry, config):
    install_native_boundary()
    registry.routers((ROUTER,))
