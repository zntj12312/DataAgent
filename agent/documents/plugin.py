
"""Private Gateway integration for deterministic, read-only AIO document parsing."""

import asyncio
from hashlib import sha256
import logging
import os
from pathlib import Path
import stat
import tempfile
from typing import Annotated, Literal
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import Field, ValidationError

from app.gateway.authz import try_acquire_sandbox_for_request
from app.gateway.deps import get_config, get_thread_store
from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox
from deerflow.community.aio_sandbox.aio_sandbox_provider import AioSandboxProvider
from deerflow.config.paths import get_paths
from deerflow.sandbox import get_sandbox_provider
from deerflow.sandbox.lease import run_sync_lifecycle_operation

from operations.progress_api import require_internal_owner
from sandbox_runtime.provider import reject_indirection

from .contracts import DocumentParseResult, DocumentType, Record

LOGGER = logging.getLogger(__name__)
ROUTER = APIRouter(prefix="/api/dataagent/v1/p1", include_in_schema=False)
RUNNER = "/opt/dataagent-p1/p1/runner.py"
WIRE_PREFIX = "DATAAGENT_P1 "
MAX_INPUT_BYTES = 20 * 1024 * 1024
MAX_OUTPUT_BYTES = 2 * 1024 * 1024
COMMAND_TIMEOUT = 20.0
PARSE_LOCKS: WeakValueDictionary[tuple[str, UUID], asyncio.Lock] = WeakValueDictionary()


def prepare_directory(thread_id: UUID, owner: str) -> Path:
    paths = get_paths()
    uploads = paths.sandbox_uploads_dir(str(thread_id), user_id=owner)
    reject_indirection(uploads, paths.base_dir)
    uploads.mkdir(parents=True, exist_ok=True)
    reject_indirection(uploads, paths.base_dir)
    return uploads


def check_existing(target: Path, digest: str) -> None:
    info = target.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if not stat.S_ISREG(info.st_mode) or reparse or info.st_size > MAX_INPUT_BYTES:
        raise HTTPException(409, detail="document_snapshot_mismatch")
    fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as stream:
        current = sha256(stream.read(MAX_INPUT_BYTES + 1)).hexdigest()
    if current != digest:
        raise HTTPException(409, detail="document_snapshot_mismatch")


async def stage_upload(request: Request, target: Path, digest: str) -> None:
    header = request.headers.get("content-length")
    if header is not None:
        if not header.isascii() or not header.isdecimal() or len(header) > 12:
            raise HTTPException(400, detail="invalid_document_length")
        if int(header) > MAX_INPUT_BYTES:
            raise HTTPException(413, detail="input_limit")
    count = 0
    check = sha256()
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".p1-staging-", delete=False) as handle:
            temporary_path = Path(handle.name)
            async for chunk in request.stream():
                count += len(chunk)
                if count > MAX_INPUT_BYTES:
                    raise HTTPException(413, detail="input_limit")
                check.update(chunk)
                await asyncio.to_thread(handle.write, chunk)
        if not count or check.hexdigest() != digest:
            raise HTTPException(422, detail="input_digest_mismatch")
        if os.name != "nt":
            # The container's fixed service user only needs read access.
            temporary_path.chmod(0o444)
        try:
            os.link(temporary_path, target)
        except FileExistsError:
            await asyncio.to_thread(check_existing, target, digest)
    finally:
        if temporary_path is not None:
            await asyncio.to_thread(temporary_path.unlink, missing_ok=True)


def decode_output(output: str, document_id: UUID, document_type: DocumentType) -> DocumentParseResult:
    if len(output) > MAX_OUTPUT_BYTES + 8192 or len(output.encode("utf-8")) > MAX_OUTPUT_BYTES + 8192:
        raise HTTPException(502, detail="parser_output_limit")
    # JSON can contain Unicode line separators within a string. Delimit using the
    # writer's literal LF, rather than splitting on Unicode separators.
    lines = [line.removeprefix(WIRE_PREFIX).rstrip("\r") for line in output.split("\n") if line.startswith(WIRE_PREFIX)]
    if len(lines) != 1:
        detail = "parse_timeout" if "Exit Code: 124" in output or "timed out" in output.lower() else "parser_unavailable"
        raise HTTPException(504 if detail == "parse_timeout" else 502, detail=detail)
    if len(lines[0].encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise HTTPException(502, detail="parser_output_limit")
    try:
        result = DocumentParseResult.model_validate_json(lines[0])
    except ValidationError:
        raise HTTPException(502, detail="parser_output_invalid") from None
    if result.document_id != document_id or result.document_type != document_type:
        raise HTTPException(502, detail="parser_output_identity_mismatch")
    if (result.parse_status == "ok") != bool(result.sections or result.tables):
        raise HTTPException(502, detail="parser_output_invalid")
    return result


def run_parser(sandbox: AioSandbox, workspace: Path, basename: str, digest: str, blocks=False) -> str:
    # AIO truncates command output at 50,000 characters. Transfer the bounded
    # wire response through this thread's private mount, never through stdout.
    root = get_paths().base_dir
    reject_indirection(workspace, root)
    filename = f".p1-result-{uuid4().hex}"
    remote = f"/mnt/user-data/workspace/{filename}"
    flag = " --blocks" if blocks else ""
    command = f"umask 077\nset -C\npython3 -I -B {RUNNER} {basename} {digest}{flag} > {remote} && echo P1_READY"
    try:
        status = sandbox.execute_command(command, env={"PYTHONUTF8": "1"}, timeout=COMMAND_TIMEOUT)
        if status.strip() != "P1_READY":
            if "Exit Code: 124" in status or "timed out" in status.lower():
                return "Exit Code: 124"
            raise HTTPException(502, detail="parser_unavailable")
        raw = sandbox.download_file(remote, max_bytes=MAX_OUTPUT_BYTES + len(WIRE_PREFIX) + 2)
        return raw.decode("utf-8")
    finally:
        reject_indirection(workspace, root)
        (workspace / filename).unlink(missing_ok=True)


class Source(Record):
    document_id: UUID
    document_type: DocumentType
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @property
    def basename(self):
        return f"p1-{self.document_id.hex}.{self.document_type}"


class Batch(Record):
    output: Literal["blocks", "documents"] = "blocks"
    sources: list[Source] = Field(min_length=1, max_length=24)


class DocumentService:
    """Connect an authorized snapshot to the already-isolated AIO provider."""

    async def parse(self, request: Request, owner: str, thread_id: UUID, document_id: UUID,
                    document_type: DocumentType, digest: str) -> DocumentParseResult:
        basename = f"p1-{document_id.hex}.{document_type}"
        try:
            folder = await asyncio.to_thread(prepare_directory, thread_id, owner)
            await stage_upload(request, folder / basename, digest)
        except (OSError, ValueError) as error:
            LOGGER.warning("p1_snapshot_write_failed type=%s winerror=%s",
                           type(error).__name__, getattr(error, "winerror", None))
            raise HTTPException(503, detail="document_snapshot_unavailable") from None
        item = Source(document_id=document_id, document_type=document_type, digest=digest)
        return (await self.execute(request, owner, thread_id, [item]))[0]

    async def execute(self, request, owner, thread_id, items, *, blocks=False):
        try:
            provider = await run_sync_lifecycle_operation(get_sandbox_provider)
            lease = await try_acquire_sandbox_for_request(
                request, provider, str(thread_id), user_id=owner, app_config=get_config(), owner_prefix="p1-document", release_on_last=False,
            )
        except (OSError, RuntimeError, TimeoutError):
            raise HTTPException(503, detail="parser_sandbox_unavailable") from None
        try:
            if lease.denied:
                raise HTTPException(403, detail="sandbox_access_denied")
            if not isinstance(lease.sandbox, AioSandbox):
                raise HTTPException(503, detail="isolated_parser_unavailable")
            workspace = get_paths().sandbox_work_dir(str(thread_id), user_id=owner)
            try:
                results = []
                used = cells = 0
                for item in items:
                    args = (lease.sandbox, workspace, item.basename, item.digest)
                    stdout = await run_sync_lifecycle_operation(run_parser, *args, *([True] if blocks else []))
                    used += len(stdout.encode())
                    result = decode_output(stdout, item.document_id, item.document_type)
                    if not blocks:
                        result.document_metadata["cells"] = sum(
                            len(row.cells) for table in result.tables for row in table.rows
                        )
                    cells += result.document_metadata.get("cells", 0)
                    if used > 3 * 1024 * 1024 or cells > 150_000:
                        raise HTTPException(413, detail="workflow_parse_limit")
                    results.append(result)
                return results
            except (OSError, RuntimeError, TimeoutError, ValueError):
                raise HTTPException(503, detail="parser_sandbox_unavailable") from None
            except HTTPException as error:
                if error.detail != 'parse_timeout' or blocks or len(items) > 1:
                    raise
                return [DocumentParseResult(
                    document_id=item.document_id, document_type=item.document_type,
                    parser_version='p1-documents-1', document_metadata={}, extracted_text='',
                    sections=[], tables=[], source_locations=[], parse_status='limit',
                    warnings=['parse_timeout'], artifact_refs=[],
                )]
        finally:
            try:
                await lease.release()
                if lease.sandbox_id is not None and isinstance(provider, AioSandboxProvider):
                    closed = await run_sync_lifecycle_operation(provider.destroy, lease.sandbox_id)
                    if not closed:
                        raise RuntimeError("Parser sandbox destruction is pending")
            except (OSError, RuntimeError):
                LOGGER.warning("p1_document_parser_release_unavailable")
                raise HTTPException(503, detail="parser_cleanup_unconfirmed") from None


@ROUTER.post("/threads/{thread_id}/documents/{document_id}/parse", response_model_exclude_none=True)
async def parse_document(
    thread_id: UUID,
    document_id: UUID,
    request: Request,
    response: Response,
    document_type: DocumentType,
    sha256: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
) -> DocumentParseResult:
    owner = require_internal_owner(request)
    if not await get_thread_store(request).get(str(thread_id), user_id=owner):
        raise HTTPException(404, detail="gateway_resource_unavailable")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
        raise HTTPException(415, detail="octet_stream_required")
    lock = PARSE_LOCKS.setdefault((owner, thread_id), asyncio.Lock())
    async with lock:
        check_open(owner, thread_id)
        result = await DocumentService().parse(request, owner, thread_id, document_id, document_type, sha256)
    response.headers["Cache-Control"] = "private, no-store"
    return result


def check_open(owner, thread_id):
    folder = prepare_directory(thread_id, owner)
    if (folder / ".p1-retired").exists():
        raise HTTPException(409, detail="parser_retired")
    return folder


async def owned(request, thread_id):
    owner = require_internal_owner(request)
    if not await get_thread_store(request).get(str(thread_id), user_id=owner):
        raise HTTPException(404, detail="gateway_resource_unavailable")
    return owner


@ROUTER.post("/threads/{thread_id}/documents/{document_id}/stage")
async def stage(thread_id: UUID, document_id: UUID, request: Request, document_type: DocumentType,
                sha256: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")]):
    owner = await owned(request, thread_id)
    item = Source(document_id=document_id, document_type=document_type, digest=sha256)
    async with PARSE_LOCKS.setdefault((owner, thread_id), asyncio.Lock()):
        folder = check_open(owner, thread_id)
        await stage_upload(request, folder / item.basename, sha256)
    return {"document_id": document_id}


@ROUTER.post("/threads/{thread_id}/parse-batch", response_model_exclude_none=True)
async def parse_batch(thread_id: UUID, request: Request, batch: Batch) -> list[DocumentParseResult]:
    owner = await owned(request, thread_id)
    async with PARSE_LOCKS.setdefault((owner, thread_id), asyncio.Lock()):
        folder = check_open(owner, thread_id)
        total = 0
        if len(set(s.document_id for s in batch.sources)) != len(batch.sources):
            raise HTTPException(422, detail="duplicate_source")
        for item in batch.sources:
            target = folder / item.basename
            await asyncio.to_thread(check_existing, target, item.digest)
            total += target.stat().st_size
        if total > MAX_INPUT_BYTES:
            raise HTTPException(413, detail="workflow_input_limit")
        results = await DocumentService().execute(
            request, owner, thread_id, batch.sources, blocks=batch.output == "blocks"
        )
        if batch.output == "documents":
            # Every staged file was checked above. Native tables keep their cell anchors.
            for item, result in zip(batch.sources, results, strict=True):
                result.document_metadata["sha256"] = item.digest
        return results


def retire_parser(owner, thread_id):
    # Single Gateway. Fence delayed HTTP requests durably, including across restart.
    folder = prepare_directory(thread_id, owner)
    marker = folder / ".p1-retired"
    if not marker.exists():
        marker.touch(exist_ok=False)
    if (folder / ".p1-discovery").exists():
        from cleaning.isolation import attempt_active
        # A pre-upgrade thread can still own an orphaned CLI container.
        resource = sha256(f"discovery:{owner}:{thread_id}".encode()).hexdigest()[:32]
        if attempt_active(resource):
            return False
    provider = get_sandbox_provider()
    if not isinstance(provider, AioSandboxProvider):
        return False
    sid = provider._sandbox_id_for_thread(str(thread_id), owner)
    backend = provider._backend
    if not provider.destroy(sid):
        return False
    # After a Gateway crash the in-memory provider may no longer know the AIO.
    state = backend._restricted_resources_status(sid)
    if state == "compatible":
        info = backend.inspect_runtime(sid)
        if info and info.container_id:
            backend.destroy(info)
        state = backend._restricted_resources_status(sid)
    return state == "missing"


@ROUTER.post("/threads/{thread_id}/retire-parser")
async def retire(thread_id: UUID, request: Request):
    owner = await owned(request, thread_id)
    lock = PARSE_LOCKS.setdefault((owner, thread_id), asyncio.Lock())
    if lock.locked():
        return {"thread_id": thread_id, "released": False}
    async with lock:
        released = await run_sync_lifecycle_operation(retire_parser, owner, thread_id)
        return {"thread_id": thread_id, "released": released}


def install(registry, config):
    registry.routers((ROUTER,))
