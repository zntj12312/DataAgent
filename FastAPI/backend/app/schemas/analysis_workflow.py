"""Closed public contract and trusted field scope for analysis jobs."""

from datetime import date
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.workflow_documents import ExtractionSchema, FieldId

NUMBER = {"integer", "decimal", "number"}
NATIVE_METHODS = frozenset(
    "sum avg min max compare count ratio share leading_group growth_rate mean_ci pearson welch_ttest linear_regression".split()
)
METHOD = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Metric(Closed):
    id: FieldId
    method: METHOD
    field: FieldId | None = None
    other_field: FieldId | None = None
    unit: str | None = Field(default=None, max_length=64)
    null_policy: Literal["exclude"] = "exclude"
    parameters: dict[str, str | int | list[FieldId]] = Field(
        default_factory=dict, max_length=12
    )

    def input_fields(self) -> list[str]:
        extra = self.parameters.get("inputs", [])
        if not isinstance(extra, list):
            raise ValueError("Invalid formula inputs")
        return [f for f in (self.field, self.other_field) if f] + extra

    @model_validator(mode="after")
    def validate_parameters(self) -> Self:
        if self.method not in NATIVE_METHODS and self.parameters:
            definition = self.parameters.get("definition")
            if (
                self.parameters.keys() - {"definition", "inputs"}
                or not self.field
                or not isinstance(definition, str)
                or not definition.strip()
                or len(definition) > 2000
            ):
                raise ValueError("Invalid custom formula")
            fields = self.input_fields()
            if len(set(fields)) != len(fields):
                raise ValueError("Repeated formula input")
            return self
        permitted = {
            "ratio": {"multiplier"},
            "growth_rate": {"multiplier"},
            "share": {"multiplier"},
            "pearson": {"min_samples", "alternative"},
            "welch_ttest": {"min_samples", "alternative"},
            "mean_ci": {"min_samples", "confidence_level"},
            "linear_regression": {"min_samples", "alternative"},
        }.get(self.method, set())
        if self.parameters.keys() - permitted:
            raise ValueError("Unexpected method parameter")
        for name, value in self.parameters.items():
            if isinstance(value, list):
                raise ValueError("Invalid method parameters")
            if name == "min_samples" and (
                type(value) is not int or not 2 <= value <= 5000
            ):
                raise ValueError("Invalid sample count")
            if name == "alternative" and value not in ("two-sided", "less", "greater"):
                raise ValueError("Invalid statistical alternative")
            if name in {"multiplier", "confidence_level"}:
                from decimal import Decimal, InvalidOperation

                try:
                    parsed = Decimal(value)
                except InvalidOperation:
                    raise ValueError("Invalid numerical parameter") from None
                if not parsed.is_finite() or not 0 < parsed < (
                    1 if name == "confidence_level" else 1_000_001
                ):
                    raise ValueError("Numerical parameter outside permitted range")
        paired = {"ratio", "compare", "pearson", "welch_ttest", "linear_regression"}
        if self.method in paired and (
            self.field is None
            or self.other_field is None
            or self.field == self.other_field
        ):
            raise ValueError("Specify two distinct fields")
        return self


class Filter(Closed):
    field: FieldId
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte"]
    value: Annotated[str, Field(max_length=160)]


class TimeRange(Closed):
    field: FieldId
    start: str = Field(max_length=10)
    end: str = Field(max_length=10)
    grain: Literal["month", "day"]

    @model_validator(mode="after")
    def chronological(self) -> Self:
        dates = []
        for item in (self.start, self.end):
            month_only = self.grain == "month" and len(item) == 7
            parsed = date.fromisoformat(item + "-01" if month_only else item)
            if parsed.isoformat()[: 7 if month_only else 10] != item:
                raise ValueError("Time range requires ISO boundaries")
            dates.append(parsed)
        if dates[0] >= dates[1]:
            raise ValueError("Time range start must precede exclusive end")
        return self


class AnalysisRequest(Closed):
    kind: Literal["analysis"]
    analysis_purpose: Literal["task", "report"] = Field(
        default="task", exclude_if=lambda v: v == "task"
    )
    workflow_id: UUID | None = None
    source_data_version_id: UUID
    analysis_goal: Annotated[str, Field(min_length=1, max_length=2000)]
    metric_definitions: list[Metric] = Field(default_factory=list)
    dimensions: list[FieldId] = Field(default_factory=list, max_length=16)
    filters: list[Filter] = Field(default_factory=list, max_length=64)
    time_range: TimeRange | None = None
    assumptions: list[Annotated[str, Field(min_length=1, max_length=2000)]] = Field(
        default_factory=list
    )
    expected_outputs: list[Literal["table", "chart"]] = Field(
        default=["table"], min_length=1, max_length=2
    )
    fact_refs: list[UUID] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if len(self.model_dump_json().encode()) > 96 * 1024:
            raise ValueError("analysis_payload_limit")
        if not self.analysis_goal.strip():
            raise ValueError("An analysis goal is required")
        for items in (
            [metric.id for metric in self.metric_definitions],
            self.dimensions,
            self.expected_outputs,
            self.fact_refs,
        ):
            if len(items) != len(set(items)):
                raise ValueError("Repeated scope entries")
        if (
            any(metric.method == "growth_rate" for metric in self.metric_definitions)
            and self.time_range is None
        ):
            raise ValueError("Growth rate requires a calendar window")
        return self


def assert_scope(request: AnalysisRequest, schema: ExtractionSchema) -> dict[str, Any]:
    fields = {field.field_id: field for field in schema.fields}
    used = set(request.dimensions) | {filter.field for filter in request.filters}
    used |= {
        key for metric in request.metric_definitions for key in metric.input_fields()
    }
    if request.time_range:
        used.add(request.time_range.field)
    if used - fields.keys():
        raise ValueError("analysis_unknown_field")
    if request.time_range:
        kind = fields[request.time_range.field].data_type
        if kind not in ("date", "datetime", "month") or (
            kind == "month"
            and (
                request.time_range.grain != "month"
                or any(
                    len(value) != 7
                    for value in (request.time_range.start, request.time_range.end)
                )
            )
        ):
            raise ValueError("analysis_invalid_date_field")
    for metric in request.metric_definitions:
        if metric.method not in NATIVE_METHODS and metric.parameters.get("definition"):
            if not metric.field or any(
                fields[f].data_type not in NUMBER for f in metric.input_fields()
            ):
                raise ValueError("analysis_invalid_metric_field")
            if metric.unit not in (None, "%", fields[metric.field].unit):
                raise ValueError("analysis_unit_mismatch")
        if metric.method in {
            "sum",
            "avg",
            "min",
            "max",
            "ratio",
            "growth_rate",
            "share",
            "leading_group",
            "compare",
            "pearson",
            "welch_ttest",
            "mean_ci",
            "linear_regression",
        }:
            if not metric.field or fields[metric.field].data_type not in NUMBER:
                raise ValueError("analysis_invalid_metric_field")
            if (
                metric.other_field
                and fields[metric.other_field].data_type not in NUMBER
            ):
                raise ValueError("analysis_invalid_metric_field")
            if (
                metric.method
                in {
                    "sum",
                    "avg",
                    "min",
                    "max",
                    "compare",
                    "mean_ci",
                    "welch_ttest",
                    "leading_group",
                }
                and fields[metric.field].unit != metric.unit
            ):
                raise ValueError("analysis_unit_mismatch")
            if (
                metric.method in {"compare", "ratio", "welch_ttest"}
                and metric.other_field
                and fields[metric.field].unit != fields[metric.other_field].unit
                and not (
                    metric.method == "ratio"
                    and fields[metric.field].unit
                    and fields[metric.other_field].unit
                    and metric.unit
                    == f"{fields[metric.field].unit}/{fields[metric.other_field].unit}"
                    and metric.parameters.get("multiplier", 1) == 1
                )
            ):
                raise ValueError("analysis_unit_mismatch")
    return request.model_dump(
        mode="json",
        exclude={"kind", "analysis_goal", "workflow_id", "analysis_purpose"},
        exclude_none=False,
    )


class MetricScope(Closed):
    dimensions: list[FieldId] = Field(max_length=16)
    time_range: TimeRange | None


class ClaimPayload(Closed):
    claim_type: Literal["numeric", "statistical", "fact", "analysis"]
    claim_text: str = Field(max_length=8192)
    metric_id: FieldId | None = None
    value: str | list[dict[str, Any]] | dict[str, Any]
    unit: str | None = Field(default=None, max_length=64)
    formula: Metric | None = None
    source_dataset_version: UUID
    filters: list[Filter] = Field(default_factory=list, max_length=64)
    group_by: list[FieldId] = Field(default_factory=list, max_length=16)
    time_period: TimeRange | None = None
    evidence_refs: list[str] = Field(default_factory=list, max_length=64)
