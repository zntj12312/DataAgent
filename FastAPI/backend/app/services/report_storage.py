from hashlib import sha256
from uuid import UUID

from app.agents.contracts import ArtifactName, ArtifactReceipt
from app.core.config import settings
from app.services.dataset_storage import (
    DatasetFile,
    UploadTooLarge,
    owned_file,
    read_bounded,
)

REPORT_MAX_BYTES = 1024 * 1024
RESULT_MAX_BYTES = 512 * 1024
ARTIFACT_SUFFIX = {
    "report.md": ".md",
    "result.json": ".json",
    "groups.png": ".groups.png",
    "trend.png": ".trend.png",
}
ARTIFACT_MEDIA = {
    "report.md": "text/markdown",
    "result.json": "application/json",
    "groups.png": "image/png",
    "trend.png": "image/png",
}


def report_file(owner_id: UUID, task_id: UUID) -> DatasetFile:
    return artifact_file(owner_id, task_id, "report.md")


def artifact_file(owner_id: UUID, task_id: UUID, name: ArtifactName) -> DatasetFile:
    return owned_file(
        settings.REPORT_STORAGE_ROOT, owner_id, task_id, ARTIFACT_SUFFIX[name]
    )


def task_files(owner_id: UUID, task_id: UUID) -> tuple[DatasetFile, ...]:
    return tuple(
        owned_file(settings.REPORT_STORAGE_ROOT, owner_id, task_id, suffix)
        for suffix in ARTIFACT_SUFFIX.values()
    )


def read_artifact(owner_id: UUID, task_id: UUID, entry: ArtifactReceipt) -> bytes:
    file = artifact_file(owner_id, task_id, entry.name)
    try:
        content = read_bounded(file.readable_path(), entry.size)
    except UploadTooLarge:
        raise OSError("Stored artifact exceeds its receipt") from None
    if len(content) != entry.size or sha256(content).hexdigest() != entry.sha256:
        raise OSError("Stored artifact does not match its receipt")
    return content


def read_report(owner_id: UUID, task_id: UUID) -> str:
    try:
        return read_bounded(
            report_file(owner_id, task_id).readable_path(), REPORT_MAX_BYTES
        ).decode("utf-8")
    except UploadTooLarge:
        raise OSError("Stored report exceeds its size limit") from None
