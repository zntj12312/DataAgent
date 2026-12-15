"""The boundary between the task runner and an analysis implementation."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, Field, FiniteFloat, StringConstraints

from app.agents.scope import AnalysisOptions
from app.agents.scope import AnalysisType as AnalysisType
from app.schemas.datasets import DatasetMetadata

AnomalySkipReason = Literal[
    "non_numeric",
    "no_finite_values",
    "insufficient_values",
    "zero_iqr",
    "nonfinite_bounds",
]
type PreciseNumber = (
    int
    | FiniteFloat
    | Annotated[str, StringConstraints(pattern=r"^-?[0-9]+(\.[0-9]+)?$")]
)


class AnalysisInput(BaseModel):
    task_id: UUID
    dataset_id: UUID
    title: str
    instruction: str
    analysis_type: AnalysisType
    dataset_path: Path
    metadata: DatasetMetadata
    owner_id: UUID | None = None
    analysis_options: AnalysisOptions | None = None


class NumericStatistics(BaseModel):
    valid_count: int
    minimum: PreciseNumber | None = None
    maximum: PreciseNumber | None = None
    mean: FiniteFloat | None = None
    median: PreciseNumber | None = None
    stddev: FiniteFloat | None = None
    q1: PreciseNumber | None = None
    q3: PreciseNumber | None = None


class AnomalyDetail(BaseModel):
    row_number: int
    value: PreciseNumber


class ColumnAnomalies(BaseModel):
    skip_reason: AnomalySkipReason | None = None
    lower_bound: PreciseNumber | None = None
    upper_bound: PreciseNumber | None = None
    count: int = 0
    details: list[AnomalyDetail] = Field(default_factory=list)
    truncated: bool = False


class ColumnAnalysis(BaseModel):
    name: str
    dtype: str
    missing_count: int
    missing_ratio: FiniteFloat
    nonfinite_count: int
    statistics: NumericStatistics | None
    anomalies: ColumnAnomalies | None


class AnalysisData(BaseModel):
    analysis_type: AnalysisType
    row_count: int
    column_count: int
    numeric_column_count: int
    columns: list[ColumnAnalysis]
    anomaly_count: int | None
    anomaly_details_truncated: bool
    warnings: list[str]
    limitations: list[str]
    schema_version: Literal["1.0"] | None = None
    input_sha256: str | None = None
    operations: list[str] | None = None
    evidence_refs: list[EvidenceReference] | None = None
    artifacts: list[ArtifactReceipt] | None = None


ArtifactName = Literal["report.md", "result.json", "groups.png", "trend.png"]


class ArtifactReceipt(BaseModel):
    name: ArtifactName
    size: int = Field(gt=0, le=256 * 1024)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class EvidenceReference(BaseModel):
    ref: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    operation: Literal["schema", "describe", "iqr", "filter", "group", "trend"]


class AnalysisOutput(BaseModel):
    summary: str
    result_data: AnalysisData
    report: str
    artifacts: dict[ArtifactName, bytes] = Field(default_factory=dict)


class AnalysisError(RuntimeError):
    """A failure the job runner can safely translate to a task error."""


class AnalysisAgent(Protocol):
    def execute(self, payload: AnalysisInput) -> AnalysisOutput: ...
