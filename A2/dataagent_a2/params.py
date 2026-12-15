"""DeerFlow-facing parameter schemas. The model never supplies a file path."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

ColumnName = Annotated[str, Field(strict=True, min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")]
ColumnList = Annotated[list[ColumnName], Field(min_length=1, max_length=32)]
TextValue = Annotated[str, Field(strict=True, max_length=4096)]
FloatValue = Annotated[float, Field(strict=True, allow_inf_nan=False)]
IntValue = Annotated[int, Field(strict=True, ge=-(2**63), le=2**64 - 1)]
Aggregation = Literal["sum", "mean", "count", "min", "max"]


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ColumnsParams(Params):
    columns: ColumnList | None = None


class IqrParams(ColumnsParams):
    max_details: Annotated[int, Field(strict=True, ge=0, le=100)] = 100


class Where(Params):
    column: ColumnName
    op: Literal["eq", "ne", "lt", "le", "gt", "ge", "is_missing", "is_nonfinite"]
    value: TextValue | StrictBool | IntValue | FloatValue | None = None

    @model_validator(mode="after")
    def validate_operand(self):
        unary = self.op in {"is_missing", "is_nonfinite"}
        if unary != (self.value is None):
            raise ValueError("Unary conditions omit value, and comparisons require a value.")
        return self


class FilterParams(ColumnsParams):
    conditions: Annotated[list[Where], Field(min_length=1, max_length=8)]
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 20


class GroupParams(Params):
    group_by: ColumnName
    value_column: ColumnName
    aggregation: Aggregation = "sum"
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 50


class TrendParams(Params):
    date_column: ColumnName
    value_column: ColumnName
    grain: Literal["day", "month"] = "day"
    aggregation: Aggregation = "sum"
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 50
