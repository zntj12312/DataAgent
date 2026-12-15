"""Authenticate and bound the multipart stream before building an UploadFile."""

import logging
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import contextmanager
from threading import BoundedSemaphore
from typing import Annotated, cast
from uuid import UUID

from fastapi import Depends, HTTPException, Request, UploadFile
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import FormData
from starlette.datastructures import UploadFile as ParsedFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from app.api.deps import CurrentUser, SessionDep
from app.core.config import settings
from app.core.observability import event

MULTIPART_OVERHEAD_BYTES = 64 * 1024
logger = logging.getLogger(__name__)


class MultipartTooLarge(MultiPartException):
    """Stop consuming the body before excess bytes can be spooled."""


class _UploadMultipartParser(MultiPartParser):
    complete = False

    def on_end(self) -> None:
        super().on_end()
        self.complete = True


async def bounded_body(request: Request) -> AsyncGenerator[bytes]:
    remaining = settings.DATASET_UPLOAD_MAX_BYTES + MULTIPART_OVERHEAD_BYTES
    try:
        async for chunk in request.stream():
            remaining -= len(chunk)
            if remaining < 0:
                # The multipart parser closes partial files on MultiPartException.
                raise MultipartTooLarge("Multipart upload exceeds the limit")
            yield chunk
    except ClientDisconnect:
        raise MultiPartException("Multipart upload disconnected") from None


def authenticated_owner(current_user: CurrentUser, session: SessionDep) -> UUID:
    owner_id = current_user.id
    # End the authentication read transaction before waiting for the upload.
    session.rollback()
    return owner_id


@contextmanager
def reserve_upload_slot(request: Request) -> Iterator[None]:
    slots = cast(BoundedSemaphore, request.app.state.dataset_upload_slots)
    if not slots.acquire(blocking=False):
        event(logger, "dataset_upload_rejected", status=429, reason="capacity")
        raise HTTPException(
            status_code=429,
            detail="Dataset upload capacity is full",
            headers={"Retry-After": "1"},
        )
    try:
        yield
    finally:
        slots.release()


async def parse_upload_form(request: Request) -> FormData:
    async def complete_body() -> AsyncGenerator[bytes]:
        async for chunk in bounded_body(request):
            yield chunk
        if not parser.complete:
            # Reject inside the parser so it closes every spooled file.
            raise MultiPartException("Multipart closing boundary is missing")

    parser = _UploadMultipartParser(
        request.headers,
        complete_body(),
        max_files=1,
        max_fields=8,
        max_part_size=8192,
    )
    try:
        return await parser.parse()
    except MultipartTooLarge:
        raise HTTPException(
            status_code=413, detail="CSV file exceeds the upload limit"
        ) from None
    except MultiPartException, MultipartParseError:
        await FormData(parser.items).close()
        raise HTTPException(
            status_code=422, detail="Invalid multipart upload"
        ) from None
    except OSError:
        raise HTTPException(
            status_code=503, detail="Dataset storage is unavailable"
        ) from None


async def authorized_upload(
    request: Request, owner_id: Annotated[UUID, Depends(authenticated_owner)]
) -> AsyncIterator[tuple[UUID, UploadFile]]:
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "multipart/form-data"
    ):
        raise HTTPException(
            status_code=415, detail="Send the CSV as multipart/form-data"
        )
    with reserve_upload_slot(request):
        form = await parse_upload_form(request)
        try:
            part = form.get("file")
            if not isinstance(part, ParsedFile):
                raise HTTPException(status_code=422, detail="A CSV file is required")
            yield (
                owner_id,
                UploadFile(
                    part.file,
                    filename=part.filename,
                    size=part.size,
                    headers=part.headers,
                ),
            )
        finally:
            await form.close()


AuthorizedUpload = Annotated[
    tuple[UUID, UploadFile], Depends(authorized_upload, scope="function")
]
