"""Store workflow bytes at generated owner-scoped paths."""

from hashlib import file_digest, sha256
from io import BytesIO
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from app.core.config import settings
from app.services.dataset_storage import DatasetFile, owned_file, read_bounded

DOCUMENT_LIMIT = 20 * 1024 * 1024
ARTIFACT_LIMIT = 3 * 1024 * 1024
TYPES = {
    ".csv": "csv",
    ".xlsx": "xlsx",
    ".docx": "docx",
    ".pdf": "pdf",
    ".png": "png",
    ".jpeg": "jpeg",
    ".jpg": "jpeg",
}
SIGNATURES = {
    "xlsx": b"PK\x03\x04",
    "docx": b"PK\x03\x04",
    "pdf": b"%PDF-",
    "png": b"\x89PNG\r\n\x1a\n",
    "jpeg": b"\xff\xd8\xff",
}


def storage_root(kind: str) -> Path:
    return settings.REPORT_STORAGE_ROOT / "workflows" / kind


def check_upload(name: str | None, source: BinaryIO) -> tuple[str, str]:
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    kind = TYPES.get(Path(name).suffix.lower())
    if not kind or len(name) > 255 or any(ord(char) < 32 for char in name):
        raise ValueError("unsupported_document_type")
    prefix = source.read(16)
    source.seek(0)
    if not prefix:
        raise ValueError("empty_document")
    if kind == "csv":
        if b"\0" in prefix or any(
            prefix.startswith(sig) for sig in SIGNATURES.values()
        ):
            raise ValueError("document_signature_mismatch")
    elif not prefix.startswith(SIGNATURES[kind]):
        raise ValueError("document_signature_mismatch")
    return name, kind


def document_file(owner: UUID, document: UUID, kind: str) -> DatasetFile:
    if kind not in TYPES.values():
        raise ValueError("unsupported_document_type")
    return owned_file(storage_root("originals"), owner, document, "." + kind)


def artifact_file(owner: UUID, artifact: UUID) -> DatasetFile:
    return owned_file(storage_root("artifacts"), owner, artifact, ".json")


def staged_digest(path: Path) -> str:
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def checked_bytes(file: DatasetFile, sha: str, limit: int) -> bytes:
    raw = read_bounded(file.live, limit)
    if sha256(raw).hexdigest() != sha:
        raise ValueError("stored_document_digest_mismatch")
    return raw


def publish_bytes(target: DatasetFile, content: bytes, limit: int) -> str:
    with target.stage_upload(BytesIO(content), limit) as (temporary, _):
        target.publish(temporary)
    return sha256(content).hexdigest()
