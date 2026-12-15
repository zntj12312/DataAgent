from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class DatasetColumn(BaseModel):
    name: str
    dtype: str


class DatasetMetadata(BaseModel):
    row_count: int
    column_count: int
    columns: list[DatasetColumn]


class DatasetPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    file_name: str
    file_size: int
    metadata: DatasetMetadata = Field(validation_alias="file_metadata")
    created_at: datetime


class DatasetPage(BaseModel):
    data: list[DatasetPublic]
    total: int
    offset: int
    limit: int


type CsvValue = str | int | float | bool | None


class DatasetPreview(BaseModel):
    columns: list[DatasetColumn]
    rows: list[dict[str, CsvValue]]
