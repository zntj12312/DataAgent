"""Owner-scoped private entry for deterministic P2 execution and reconciliation."""

import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from operations.progress_api import require_internal_owner
from app.gateway.deps import get_thread_store
from sandbox_runtime.provider import reject_indirection
from deerflow.config.paths import get_paths

from .isolation import IsolationCleanupUncertain, IsolationError, attempt_active, run_phase

ROUTER = APIRouter(prefix="/api/dataagent/v1/p2", include_in_schema=False)
REQUEST_LIMIT = 8 * 1024 * 1024
RESPONSE_LIMIT = 8 * 1024 * 1024
PROTOCOL = 1
IN_FLIGHT: dict[UUID, asyncio.Task] = {}
PACKET_FIELDS = {"rows", "schema", "operations", "rules"}
RESULT_ERRORS = {
    "candidate_failed", "execution_timeout", "output_limit", "invalid_request",
    "invalid_response", "resource_limit", "executor_unavailable",
}


def digits(request: Request, name: str) -> str:
    value = request.headers.get(name, "")
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise HTTPException(422, detail="runner_digest_invalid")
    return value


async def authorize(request: Request, thread_id: UUID) -> str:
    owner = require_internal_owner(request)
    if not await get_thread_store(request).get(str(thread_id), user_id=owner):
        raise HTTPException(404, detail="runner_attempt_unavailable")
    return owner


def attempt_marker(owner: str, thread_id: UUID, attempt_id: UUID) -> Path:
    paths = get_paths()
    folder = paths.thread_dir(str(thread_id), user_id=owner) / "p2"
    reject_indirection(folder, paths.base_dir)
    folder.mkdir(parents=True, exist_ok=True)
    reject_indirection(folder, paths.base_dir)
    return folder / (attempt_id.hex + ".used")


def reserve(owner: str, thread_id: UUID, attempt_id: UUID) -> bool:
    marker = attempt_marker(owner, thread_id, attempt_id)
    try:
        with marker.open("xb"):
            return True
    except FileExistsError:
        return False


def image_id() -> str:
    image = os.environ.get("DATAAGENT_P2_EXECUTOR_IMAGE", "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise HTTPException(503, detail="runner_environment_unavailable")
    return image


def roundtrip(image: str, attempt: UUID, packet: dict) -> tuple[dict, dict]:
    candidate = run_phase(image, "clean", packet, attempt_key=attempt.hex)
    verification = run_phase(image, "verify", packet | {"candidate": candidate}, attempt_key=attempt.hex)
    return candidate, verification


async def bounded_packet(request: Request, claimed_sha256: str) -> dict:
    if request.headers.get("content-type", "").partition(";")[0] != "application/json":
        raise HTTPException(415, detail="runner_json_required")
    raw = bytearray()
    async for block in request.stream():
        if len(raw) + len(block) > REQUEST_LIMIT:
            raise HTTPException(413, detail="runner_input_limit")
        raw.extend(block)
    if sha256(raw).hexdigest() != claimed_sha256:
        raise HTTPException(422, detail="runner_digest_mismatch")
    try:
        packet = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(422, detail="runner_packet_invalid") from None
    if not isinstance(packet, dict) or set(packet) != PACKET_FIELDS:
        raise HTTPException(422, detail="runner_packet_invalid")
    return packet


def retire(attempt_id: UUID, task: asyncio.Task) -> None:
    IN_FLIGHT.pop(attempt_id, None)
    if not task.cancelled():
        task.exception()


@ROUTER.post("/threads/{thread_id}/attempts/{attempt_id}/clean")
async def clean(thread_id: UUID, attempt_id: UUID, request: Request) -> Response:
    owner = await authorize(request, thread_id)
    sent = digits(request, "x-dataagent-packet-sha256")
    source_digest = digits(request, "x-dataagent-input-sha256")
    packet = await bounded_packet(request, sent)
    image = image_id()
    if len(IN_FLIGHT) >= 2:
        raise HTTPException(503, detail="runner_busy")
    try:
        if not reserve(owner, thread_id, attempt_id):
            raise HTTPException(409, detail="runner_attempt_used")
    except (OSError, ValueError):
        raise HTTPException(503, detail="runner_attempt_unavailable") from None
    task = asyncio.create_task(asyncio.to_thread(roundtrip, image, attempt_id, packet))
    IN_FLIGHT[attempt_id] = task
    task.add_done_callback(lambda finished: retire(attempt_id, finished))
    try:
        candidate, verification = await asyncio.shield(task)
    except IsolationCleanupUncertain:
        raise HTTPException(503, detail="runner_cleanup_unconfirmed") from None
    except IsolationError as error:
        aliases = {
            "deadline": "execution_timeout",
            "engine_unavailable": "executor_unavailable",
            "unsafe_image": "executor_unavailable",
            "input_limit": "invalid_request",
        }
        code = aliases.get(error.code, error.code)
        message = code if code in RESULT_ERRORS else "candidate_failed"
        payload = {
            "protocol": PROTOCOL, "attempt_id": str(attempt_id), "packet_sha256": sent,
            "input_sha256": source_digest, "image": image, "failure": message,
        }
    else:
        payload = {
            "protocol": PROTOCOL, "attempt_id": str(attempt_id), "packet_sha256": sent,
            "input_sha256": source_digest, "image": image,
            "candidate": candidate, "verification": verification,
        }
    try:
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (ValueError, TypeError):
        raise HTTPException(502, detail="runner_result_invalid") from None
    if len(encoded) > RESPONSE_LIMIT:
        raise HTTPException(413, detail="runner_output_limit")
    return Response(encoded, media_type="application/json", headers={"Cache-Control": "private, no-store"})


@ROUTER.post("/threads/{thread_id}/attempts/{attempt_id}/retire")
async def retire_attempt(thread_id: UUID, attempt_id: UUID, request: Request) -> dict:
    owner = await authorize(request, thread_id)
    try:
        # Create the marker even if the old request never reached its launch step.
        reserve(owner, thread_id, attempt_id)
    except (OSError, ValueError):
        raise HTTPException(503, detail="runner_attempt_unavailable") from None
    active = attempt_id in IN_FLIGHT or await asyncio.to_thread(attempt_active, attempt_id.hex)
    return {"attempt_id": str(attempt_id), "released": not active}


def install(registry, config):
    registry.routers((ROUTER,))
