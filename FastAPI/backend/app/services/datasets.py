"""Transactions and filesystem compensation for datasets."""

import logging
from pathlib import PurePosixPath
from time import perf_counter
from typing import BinaryIO
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlmodel import Session

from app.core.observability import event, exception_event
from app.models import Dataset
from app.schemas.datasets import DatasetMetadata, DatasetPreview, DatasetPublic
from app.services.dataset_csv import InvalidCSV, inspect_csv, preview_csv
from app.services.dataset_storage import (
    DatasetFile,
    LocalDatasetStorage,
    UploadTooLarge,
)

logger = logging.getLogger(__name__)


def unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="Dataset storage is unavailable")


def file_name_for_upload(name: str | None) -> str:
    if (
        not name
        or len(name) > 255
        or any(char in "/\\:" or ord(char) < 32 or ord(char) == 127 for char in name)
    ):
        raise HTTPException(status_code=422, detail="Invalid CSV filename")
    if PurePosixPath(name).suffix.lower() != ".csv":
        raise HTTPException(status_code=415, detail="Only CSV files are supported")
    return name


def discard_upload(file: DatasetFile, dataset_id: UUID) -> None:
    try:
        file.discard_upload()
    except OSError as error:
        exception_event(
            logger, "dataset_upload_cleanup_failed", error, dataset_id=dataset_id
        )
    else:
        event(logger, "dataset_upload_compensated", dataset_id=dataset_id)


def upload_dataset(
    session: Session,
    storage: LocalDatasetStorage,
    owner_id: UUID,
    filename: str | None,
    source: BinaryIO,
    max_bytes: int,
) -> DatasetPublic:
    dataset_id = uuid4()
    started = perf_counter()
    published = False
    try:
        name = file_name_for_upload(filename)
        file = storage.dataset(owner_id, dataset_id)
        with file.stage_upload(source, max_bytes) as (temporary, size):
            parsing = perf_counter()
            metadata = inspect_csv(temporary)
            parse_ms = (perf_counter() - parsing) * 1000
            row = Dataset(
                id=dataset_id,
                user_id=owner_id,
                file_name=name,
                file_size=size,
                file_path=file.key,
                file_metadata=metadata.model_dump(),
            )
            session.add(row)
            session.flush()
            response = DatasetPublic.model_validate(row)
            file.publish(temporary)
            published = True
    except HTTPException as error:
        event(
            logger,
            "dataset_upload_rejected",
            dataset_id=dataset_id,
            status=error.status_code,
        )
        raise
    except UploadTooLarge:
        event(logger, "dataset_upload_rejected", dataset_id=dataset_id, status=413)
        raise HTTPException(
            status_code=413, detail="CSV file exceeds the upload limit"
        ) from None
    except InvalidCSV as error:
        event(logger, "dataset_upload_rejected", dataset_id=dataset_id, status=422)
        raise HTTPException(status_code=422, detail=str(error)) from None
    except (OSError, SQLAlchemyError) as error:
        exception_event(logger, "dataset_upload_failed", error, dataset_id=dataset_id)
        if published:
            discard_upload(file, dataset_id)
        session.rollback()
        raise unavailable() from None

    try:
        session.commit()
    except SQLAlchemyError as error:
        # The server can have committed before the client sees a connection error.
        exception_event(
            logger, "dataset_upload_commit_failed", error, dataset_id=dataset_id
        )
        try:
            session.rollback()
            persisted = session.get(Dataset, dataset_id)
        except SQLAlchemyError as lookup_error:
            exception_event(
                logger,
                "dataset_upload_outcome_unknown",
                lookup_error,
                dataset_id=dataset_id,
            )
            raise unavailable() from None
        if persisted is None:
            discard_upload(file, dataset_id)
            raise unavailable() from None
    event(
        logger,
        "dataset_uploaded",
        dataset_id=dataset_id,
        size_bytes=size,
        parse_ms=f"{parse_ms:.2f}",
        elapsed_ms=f"{(perf_counter() - started) * 1000:.2f}",
    )
    return response


def preview_dataset(
    storage: LocalDatasetStorage, row: Dataset, limit: int
) -> DatasetPreview:
    try:
        metadata = DatasetMetadata.model_validate(row.file_metadata)
        return preview_csv(
            storage.dataset(row.user_id, row.id).readable_path(), metadata, limit
        )
    except FileNotFoundError:
        event(logger, "dataset_file_missing", level=logging.WARNING, dataset_id=row.id)
        raise HTTPException(status_code=409, detail="Dataset file is missing") from None
    except (OSError, InvalidCSV, ValidationError) as error:
        exception_event(logger, "dataset_preview_failed", error, dataset_id=row.id)
        raise unavailable() from None


def retry_delete_cleanup(
    storage: LocalDatasetStorage, owner_id: UUID, dataset_id: UUID
) -> None:
    # Retry an incomplete unlink only inside this user's UUID directory.
    # A deleted record still produces the same 404 as any missing record.
    try:
        storage.dataset(owner_id, dataset_id).finish_delete()
    except OSError as error:
        exception_event(
            logger, "dataset_delete_retry_failed", error, dataset_id=dataset_id
        )


def delete_dataset(
    session: Session, storage: LocalDatasetStorage, row: Dataset
) -> None:
    dataset_id = row.id
    try:
        file = storage.dataset(row.user_id, dataset_id)
        session.delete(row)
        # Let the FK arbitrate a concurrent task insertion before moving the file.
        session.flush()
    except IntegrityError as error:
        session.rollback()
        if error.orig is not None and error.orig.args[:1] == (1451,):
            raise HTTPException(
                status_code=409, detail="Dataset is referenced by an analysis task"
            ) from None
        exception_event(
            logger, "dataset_delete_flush_failed", error, dataset_id=dataset_id
        )
        raise unavailable() from None
    except (OSError, SQLAlchemyError) as error:
        exception_event(
            logger, "dataset_delete_flush_failed", error, dataset_id=dataset_id
        )
        session.rollback()
        raise unavailable() from None

    try:
        file.stage_delete()
    except OSError as error:
        exception_event(
            logger, "dataset_delete_stage_failed", error, dataset_id=dataset_id
        )
        session.rollback()
        raise unavailable() from None

    try:
        session.commit()
    except SQLAlchemyError as error:
        exception_event(
            logger, "dataset_delete_commit_failed", error, dataset_id=dataset_id
        )
        try:
            session.rollback()
            # Reacquire the row lock before restoring the file so a retry
            # cannot race with compensation.
            if session.get(Dataset, dataset_id, with_for_update=True) is not None:
                file.restore_delete()
                event(logger, "dataset_delete_compensated", dataset_id=dataset_id)
                raise unavailable()
        except (OSError, SQLAlchemyError) as lookup_error:
            exception_event(
                logger,
                "dataset_delete_outcome_unknown",
                lookup_error,
                dataset_id=dataset_id,
            )
            raise unavailable() from None

    try:
        file.finish_delete()
    except OSError as error:
        exception_event(
            logger, "dataset_delete_cleanup_failed", error, dataset_id=dataset_id
        )
        raise unavailable() from None
    event(logger, "dataset_deleted", dataset_id=dataset_id)
