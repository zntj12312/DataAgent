import asyncio

import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.types import Message

from app.api.dataset_upload import parse_upload_form

_CSV_PART = (
    b"--example\r\n"
    b'Content-Disposition: form-data; name="file"; filename="sample.csv"\r\n'
    b"\r\n"
    b"value\n42\n"
)


async def _read_csv_part(body: bytes) -> bytes:
    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request(
        {
            "type": "http",
            "headers": [(b"content-type", b"multipart/form-data; boundary=example")],
        },
        receive,
    )
    form = await parse_upload_form(request)
    try:
        part = form["file"]
        assert isinstance(part, UploadFile)
        return await part.read()
    finally:
        await form.close()


def test_upload_form_accepts_closing_boundary() -> None:
    assert asyncio.run(_read_csv_part(_CSV_PART + b"\r\n--example--\r\n")) == (
        b"value\n42\n"
    )


def test_upload_form_requires_closing_boundary_after_complete_file() -> None:
    body = (
        _CSV_PART + b"\r\n--example\r\n"
        b'Content-Disposition: form-data; name="description"\r\n'
        b"\r\n"
        b"Unfinished description"
    )
    with pytest.raises(HTTPException) as caught:
        asyncio.run(_read_csv_part(body))
    assert caught.value.status_code == 422
