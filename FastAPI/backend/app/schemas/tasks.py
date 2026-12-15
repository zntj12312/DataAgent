from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.agents.contracts import AnalysisData, AnalysisType
from app.agents.scope import AnalysisOptions

type TaskStatus = Literal["pending", "running", "succeeded", "failed"]
Title = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
]
Instruction = Annotated[str, Field(min_length=1, max_length=8000, pattern=r"\S")]


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_id: UUID
    title: Title
    instruction: Instruction
    analysis_type: AnalysisType = "summary"
    analysis_options: AnalysisOptions | None = None


class TaskPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Title | None = None
    instruction: Instruction | None = None
    analysis_type: AnalysisType | None = None
    analysis_options: AnalysisOptions | None = None

    @model_validator(mode="after")
    def validate_patch(self) -> Self:
        if not self.model_fields_set or any(
            getattr(self, name) is None
            for name in self.model_fields_set
            if name != "analysis_options"
        ):
            raise ValueError("Provide at least one non-null task field")
        return self


class TaskPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    dataset_id: UUID
    title: str
    instruction: str
    analysis_type: str
    analysis_options: AnalysisOptions | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    status: TaskStatus
    error_message: str | None
    created_at: datetime
    started_at: datetime | None
    queued_at: datetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    execution_started_at: datetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    finished_at: datetime | None


class TaskPage(BaseModel):
    data: list[TaskPublic]
    total: int
    offset: int
    limit: int


class ResultPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID
    summary: str
    result_data: AnalysisData
    created_at: datetime
