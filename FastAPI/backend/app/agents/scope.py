"""Turn typed task selections and owned dataset metadata into an evidence scope."""

from typing import Annotated, Any, Literal, Self, TypedDict

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StrictBool,
    StringConstraints,
    model_validator,
)

from app.schemas.datasets import DatasetMetadata

AnalysisType = Literal[
    "summary", "anomaly_detection", "group", "trend", "filter", "combined"
]
Column = Annotated[
    str, StringConstraints(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")
]
Columns = Annotated[list[Column], Field(min_length=1, max_length=32)]
Aggregation = Literal["sum", "mean", "count", "min", "max"]
Number = (
    Annotated[int, Field(strict=True, ge=-(2**63), le=2**64 - 1)]
    | Annotated[FiniteFloat, Field(strict=True)]
)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Summary(Parameters):
    operation: Literal["summary"]
    columns: Columns | None = None


class Anomalies(Parameters):
    operation: Literal["anomaly_detection"]
    columns: Columns | None = None


class Group(Parameters):
    operation: Literal["group"]
    group_by: Column
    value_column: Column
    aggregation: Aggregation = "sum"


class Trend(Parameters):
    operation: Literal["trend"]
    date_column: Column
    value_column: Column
    grain: Literal["day", "month"] = "month"
    aggregation: Aggregation = "sum"


class Where(Parameters):
    column: Column
    op: Literal["eq", "ne", "lt", "le", "gt", "ge", "is_missing", "is_nonfinite"]
    value: (
        Annotated[str, StringConstraints(strict=True, max_length=256)]
        | StrictBool
        | Number
        | None
    ) = None

    @model_validator(mode="after")
    def require_value(self) -> Self:
        unary = self.op in {"is_missing", "is_nonfinite"}
        if unary != (self.value is None):
            raise ValueError("Comparisons require a value and unary operations omit it")
        return self


class Filter(Parameters):
    operation: Literal["filter"]
    conditions: Annotated[list[Where], Field(min_length=1, max_length=8)]
    columns: Columns | None = None


Operation = Annotated[
    Summary | Anomalies | Group | Trend | Filter, Field(discriminator="operation")
]


class AnalysisOptions(Parameters):
    operations: Annotated[list[Operation], Field(min_length=1, max_length=5)]


class ScopeError(ValueError):
    pass


class EvidenceScope(TypedDict):
    operations: list[str]
    expected_args: dict[str, dict[str, Any]]


def numeric_dtype(dtype: str) -> bool:
    return dtype.casefold().startswith(("int", "uint", "float"))


def field_types(step: Operation, columns: dict[str, str]) -> None:
    selected = list(getattr(step, "columns", None) or [])
    numeric = []
    if isinstance(step, Group | Trend):
        key = step.group_by if isinstance(step, Group) else step.date_column
        selected.extend((key, step.value_column))
        numeric.append(step.value_column)
        if key == step.value_column:
            raise ScopeError("Dimension and value columns must be distinct")
    if isinstance(step, Filter):
        selected.extend(condition.column for condition in step.conditions)
        numeric.extend(
            condition.column
            for condition in step.conditions
            if condition.op == "is_nonfinite"
        )
    if len(set(getattr(step, "columns", None) or [])) != len(
        getattr(step, "columns", None) or []
    ):
        raise ScopeError("Duplicate selected column")
    if any(column not in columns for column in selected):
        raise ScopeError("Analysis references an unknown column")
    if any(not numeric_dtype(columns[column]) for column in numeric):
        raise ScopeError("The measurement must be a numeric column")
    if isinstance(step, Trend) and (
        numeric_dtype(columns[step.date_column])
        or columns[step.date_column].lower() in {"bool", "boolean"}
    ):
        raise ScopeError("The date column must contain ISO dates")
    if isinstance(step, Filter):
        for condition in step.conditions:
            if condition.value is None:
                continue
            dtype = columns[condition.column].casefold()
            expected = (
                (int, float)
                if numeric_dtype(dtype)
                else (bool,)
                if dtype in {"bool", "boolean"}
                else (str,)
            )
            if type(condition.value) not in expected:
                raise ScopeError("A filter value does not match the column type")


def build_scope(
    kind: AnalysisType, options: AnalysisOptions | None, metadata: DatasetMetadata
) -> EvidenceScope:
    if options is None:
        if kind == "summary":
            options = AnalysisOptions(operations=[Summary(operation="summary")])
        elif kind == "anomaly_detection":
            options = AnalysisOptions(
                operations=[Anomalies(operation="anomaly_detection")]
            )
        else:
            raise ScopeError(
                "Provide structured analysis options for this analysis type"
            )
    selected = [step.operation for step in options.operations]
    if (
        len(set(selected)) != len(selected)
        or (kind == "combined" and len(selected) < 2)
        or (kind != "combined" and selected != [kind])
    ):
        raise ScopeError("Analysis options do not match the selected analysis type")
    columns = {column.name: column.dtype for column in metadata.columns}
    expected = {}
    for step in options.operations:
        field_types(step, columns)
        operation = {"summary": "describe", "anomaly_detection": "iqr"}.get(
            step.operation, step.operation
        )
        expected[operation] = step.model_dump(mode="json", exclude={"operation"})
    return {"operations": list(expected), "expected_args": expected}
