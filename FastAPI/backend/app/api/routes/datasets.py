from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlmodel import col, func, select

from app.api.dataset_upload import AuthorizedUpload
from app.api.deps import CurrentUser, SessionDep
from app.api.ownership import owned_datasets
from app.core.config import settings
from app.models import Dataset
from app.schemas.datasets import DatasetPage, DatasetPreview, DatasetPublic
from app.services import datasets
from app.services.dataset_storage import LocalDatasetStorage

router = APIRouter(prefix="/datasets", tags=["datasets"])
PageLimit = Annotated[int, Query(ge=1, le=100)]


def get_storage() -> LocalDatasetStorage:
    return LocalDatasetStorage(settings.DATASET_STORAGE_ROOT)


StorageDep = Annotated[LocalDatasetStorage, Depends(get_storage)]


def require_dataset(row: Dataset | None) -> Dataset:
    if row is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    return row


@router.post(
    "",
    response_model=DatasetPublic,
    status_code=201,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {"file": {"type": "string", "format": "binary"}},
                    }
                }
            },
        }
    },
    responses={
        401: {"description": "Authentication required"},
        413: {"description": "CSV file exceeds the upload limit"},
        415: {"description": "Unsupported file type"},
        422: {"description": "Invalid CSV file or multipart form"},
        429: {"description": "Dataset upload capacity is full. Retry after 1 second."},
        503: {"description": "Dataset storage is unavailable"},
    },
)
def upload_dataset(
    upload: AuthorizedUpload, session: SessionDep, storage: StorageDep
) -> DatasetPublic:
    owner_id, file = upload
    return datasets.upload_dataset(
        session,
        storage,
        owner_id,
        file.filename,
        file.file,
        settings.DATASET_UPLOAD_MAX_BYTES,
    )


@router.get(
    "",
    response_model=DatasetPage,
    responses={401: {"description": "Authentication required"}},
)
def list_datasets(
    session: SessionDep,
    current_user: CurrentUser,
    offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    limit: PageLimit = 20,
) -> DatasetPage:
    owned = owned_datasets(current_user)
    total = session.exec(select(func.count()).select_from(owned.subquery())).one()
    rows = session.exec(
        owned.order_by(col(Dataset.created_at).desc(), col(Dataset.id).desc())
        .offset(offset)
        .limit(limit)
    )
    return DatasetPage(
        data=[DatasetPublic.model_validate(row) for row in rows],
        total=total,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/{dataset_id}",
    response_model=DatasetPublic,
    responses={
        401: {"description": "Authentication required"},
        404: {"description": "Dataset not found"},
    },
)
def read_dataset(
    dataset_id: UUID, session: SessionDep, current_user: CurrentUser
) -> DatasetPublic:
    row = session.exec(
        owned_datasets(current_user).where(Dataset.id == dataset_id)
    ).first()
    return DatasetPublic.model_validate(require_dataset(row))


@router.get(
    "/{dataset_id}/preview",
    response_model=DatasetPreview,
    responses={
        401: {"description": "Authentication required"},
        404: {"description": "Dataset not found"},
        409: {"description": "Dataset file is missing"},
        503: {"description": "Dataset storage is unavailable"},
    },
)
def preview_dataset(
    dataset_id: UUID,
    session: SessionDep,
    current_user: CurrentUser,
    storage: StorageDep,
    limit: PageLimit = 20,
) -> DatasetPreview:
    row = session.exec(
        owned_datasets(current_user)
        .where(Dataset.id == dataset_id)
        .with_for_update(read=True)
    ).first()
    return datasets.preview_dataset(storage, require_dataset(row), limit)


@router.delete(
    "/{dataset_id}",
    status_code=204,
    response_class=Response,
    responses={
        401: {"description": "Authentication required"},
        404: {"description": "Dataset not found"},
        409: {"description": "Dataset is referenced by an analysis task"},
        503: {"description": "Dataset storage is unavailable"},
    },
)
def delete_dataset(
    dataset_id: UUID,
    session: SessionDep,
    current_user: CurrentUser,
    storage: StorageDep,
) -> None:
    row = session.exec(
        owned_datasets(current_user).where(Dataset.id == dataset_id).with_for_update()
    ).first()
    if row is None:
        datasets.retry_delete_cleanup(storage, current_user.id, dataset_id)
    datasets.delete_dataset(session, storage, require_dataset(row))
