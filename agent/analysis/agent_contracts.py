
"""P3 preparation and model-authored plan and claim boundaries."""

from datetime import date
from decimal import Decimal
from pathlib import Path
import re
from hashlib import sha256
import json
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt, StrictStr, model_validator

ASSISTANT = "dataagent-p3"
# The persisted Gateway identity is independent of the source directory name.
ANALYST_PROFILE = Path(__file__).with_name("agents") / "analyst"
MODEL = "p3-analysis-offline"
DEEPSEEK_PROFILE = "p3-analysis-deepseek"
GROUP = "p3-analysis"
RUN_INSTRUCTION = "Analyze the staged P3 data scope."

CONTEXT = "analysis_context"
PROPOSE = "propose_analysis_plan"
STAGE = "stage_analysis_code"
EXECUTE = "execute_analysis"
SUBMIT = "submit_analysis_claim"
TOOLS = (CONTEXT, PROPOSE, STAGE, EXECUTE, SUBMIT)
# Bound only in the isolated review conversation, never registered as analyst tools.
REVIEW_DECISIONS = ("approve_plan", "request_revision", "ask_user")


def available_tools(cli=None):
    from cleaning.workspace import NAME, enabled
    include = enabled() if cli is None else cli
    return (*TOOLS, NAME) if include else TOOLS


MAX_MODEL_CALLS = 192
MAX_PREPARATION_BYTES = 8 * 1024 * 1024
MAX_OUTCOME_BYTES = 8 * 1024 * 1024
MAX_SOURCE_BYTES = 8192
MAX_FEEDBACK_BYTES = 48 * 1024
MAX_CLAIM_BYTES = 48 * 1024
STATISTICAL = frozenset({"pearson", "welch_ttest", "mean_ci", "linear_regression"})
NATIVE = STATISTICAL | frozenset("count sum avg min max ratio growth_rate compare share leading_group".split())


ID = Annotated[StrictStr, Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")]
Digest = Annotated[StrictStr, Field(pattern=r"^[a-f0-9]{64}$")]
Label = Annotated[StrictStr, Field(min_length=1, max_length=120)]
Goal = Annotated[StrictStr, Field(min_length=1, max_length=2000)]
Assumption = Annotated[StrictStr, Field(min_length=1, max_length=2000)]
Value = Annotated[StrictStr, Field(max_length=8192)]
StatValue = dict[ID, Value]
Anchor = Annotated[StrictStr, Field(min_length=1, max_length=512)]


def canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
    ).encode()


def digest(value: object) -> str:
    return sha256(canonical(value)).hexdigest()


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SchemaField(BaseModel):
    model_config = ConfigDict(extra="allow")
    field_id: ID
    data_type: Label
    unit: Label | None = None


class DataSchema(Record):
    fields: list[SchemaField] = Field(min_length=1, max_length=128)


class Row(Record):
    id: UUID
    values: dict[ID, Value | None] = Field(max_length=128)


def plan_schema_feedback(error):
    # Allow only field paths and validation categories, never rejected values or exception texts.
    fields = {"plan","metric_definitions","parameters","dimensions","filters","time_range","metric_scopes",
              "start","end","field","other_field","method","id","grain","expected_outputs","unit"}
    issues=[]
    for item in error.errors(include_input=False,include_url=False,include_context=False):
        path = [p if isinstance(p,int) or p in fields else "?" for p in item["loc"]]
        issue = {"path":path,"error":item["type"]}
        if "time_range" in path:
            issue["contract"]="null or field/start/end/grain, with exclusive end; use only fields in the current projection"
        if "metric_definitions" in path:
            issue["contract"]="custom parameters: definition (text), optional inputs (extra numeric fields only)"
        if issue not in issues:
            issues.append(issue)
        if len(canonical(issues))>4096:
            return {"status":"invalid_plan_schema","issues":issues[:-1],"more":True}
    return {"status":"invalid_plan_schema","issues":issues}


class Metric(Record):
    id: ID
    method: Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
    field: ID | None = None
    other_field: ID | None = None
    unit: Label | None = None
    parameters: dict[ID, JsonValue] = Field(default_factory=dict, max_length=12)
    null_policy: Literal["exclude"] = "exclude"

    @model_validator(mode="after")
    def validate_custom(self):
        if self.method not in NATIVE and self.parameters:
            text = self.parameters.get("definition")
            extra = self.parameters.get("inputs", [])
            if (self.parameters.keys() - {"definition", "inputs"} or not self.field
                or not isinstance(text, str) or not text.strip() or len(text) > 2000
                or not isinstance(extra, list) or any(not isinstance(f,str) for f in extra)):
                raise ValueError("invalid_custom_definition")
            fields = [self.field, *extra] + ([self.other_field] if self.other_field else [])
            if len(set(fields)) != len(fields):
                raise ValueError("duplicate_custom_inputs")
        return self


class Filter(Record):
    field: ID
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte"]
    value: Value


class TimeRange(Record):
    field: ID
    start: Label
    end: Label
    grain: Literal["month", "day"]

    @model_validator(mode="after")
    def chronological(self):
        dates = []
        for value in (self.start, self.end):
            month_only = self.grain == "month" and len(value) == 7
            parsed = date.fromisoformat(value + "-01" if month_only else value)
            if parsed.isoformat()[:7 if month_only else 10] != value:
                raise ValueError("invalid_time_boundary")
            dates.append(parsed)
        if dates[0] >= dates[1]:
            raise ValueError("invalid_time_range")
        return self


class ScopeFields(Record):
    metric_definitions: list[Metric]
    dimensions: list[ID] = Field(max_length=16)
    filters: list[Filter] = Field(max_length=64)
    time_range: TimeRange | None
    assumptions: list[Assumption]
    expected_outputs: list[Literal["table", "chart"]] = Field(max_length=2)

    @model_validator(mode="after")
    def unique_keys(self):
        if (
            len({metric.id for metric in self.metric_definitions}) != len(self.metric_definitions)
            or len(set(self.dimensions)) != len(self.dimensions)
            or len(set(self.expected_outputs)) != len(self.expected_outputs)
        ):
            raise ValueError("duplicate_analysis_scope_key")
        return self


class Scope(ScopeFields):
    source_data_version_id: UUID | None = None
    fact_refs: list[Anchor] = Field(default_factory=list, max_length=64)


class MetricScope(Record):
    dimensions: list[ID] = Field(default_factory=list, max_length=16)
    time_range: TimeRange | None = None


class Plan(ScopeFields):
    analysis_goal: Goal | None = None
    dimensions: list[ID] = Field(default_factory=list, max_length=16)
    filters: list[Filter] = Field(default_factory=list, max_length=64)
    time_range: TimeRange | None = None
    assumptions: list[Assumption] = Field(default_factory=list)
    expected_outputs: list[Literal["table", "chart"]] = Field(default_factory=list, max_length=2)
    implementation_notes: Assumption | None = None
    metric_scopes: dict[ID, MetricScope] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_metric_scopes(self):
        if self.metric_scopes.keys() - {metric.id for metric in self.metric_definitions}:
            raise ValueError("unknown_metric_scope")
        if any(len(set(item.dimensions)) != len(item.dimensions) for item in self.metric_scopes.values()):
            raise ValueError("duplicate_metric_dimension")
        return self


def is_autonomous(scope: dict) -> bool:
    return not (scope.get("metric_definitions") or scope.get("fact_refs"))


def bind_plan(plan: Plan, scope: dict, goal: str) -> dict:
    definition = plan.model_dump(mode="json")
    definition["analysis_goal"] = goal
    definition["expected_outputs"] = scope["expected_outputs"]
    for metric in definition["metric_definitions"]:
        window = definition["metric_scopes"].get(metric["id"], definition)["time_range"]
        parameters = metric["parameters"]
        if metric["method"] == "growth_rate" and window and parameters.get("grain") == window["grain"]:
            parameters.pop("grain")
    if not definition["metric_scopes"]:
        definition.pop("metric_scopes")
    return definition


def plan_preserves_scope(base: dict, definition: dict, schema: dict) -> bool:
    if not is_autonomous(base):
        return not definition.get("metric_scopes") and all(
            definition[key] == base[key] for key in ScopeFields.model_fields
        )
    if not definition["metric_definitions"] or any(
        definition[key] != base[key] for key in ("expected_outputs",)
    ):
        return False
    for key in ("filters", "dimensions", "time_range", "assumptions"):
        if base[key] and definition[key] != base[key]:
            return False
    fields = {item["field_id"]: item["data_type"] for item in schema["fields"]}
    used = set(definition["dimensions"]) | {item["field"] for item in definition["filters"]}
    used.update(
        item[key] for item in definition["metric_definitions"]
        for key in ("field", "other_field") if item.get(key)
    )
    used.update(f for m in definition["metric_definitions"] if m["method"] not in NATIVE for f in m["parameters"].get("inputs", []))
    for part in [definition, *definition.get("metric_scopes", {}).values()]:
        used.update(part["dimensions"])
        if window := part["time_range"]:
            kind = fields.get(window["field"])
            if kind not in {"month", "date", "datetime"} or (
                kind == "month" and (
                    window["grain"] != "month" or any(len(window[key]) != 7 for key in ("start", "end"))
                )
            ):
                return False
        if part is not definition and any(base[key] and part[key] != base[key] for key in ("dimensions", "time_range")):
            return False
    return used <= fields.keys()


def metric_scope(base: dict, definition: dict, metric_id: str | None) -> dict:
    scoped = base | {key: definition[key] for key in ScopeFields.model_fields}
    override = definition.get("metric_scopes", {}).get(metric_id)
    return scoped | override if override else scoped


class Budget(Record):
    executions: StrictInt = Field(ge=0, le=64)
    submissions: StrictInt = Field(ge=0, le=6208)
    model_calls: StrictInt = Field(ge=0, le=MAX_MODEL_CALLS)
    seconds: StrictInt = Field(ge=1, le=600)
    tokens: StrictInt = Field(ge=0, le=10_000_000)


class DataView(Record):
    required_dimensions: list[ID] = Field(default_factory=list,max_length=128,exclude_if=lambda v:not v)
    dimensions: list[ID] = Field(max_length=128)
    measures: list[ID] = Field(min_length=1, max_length=128)
    grain: Label
    rows: list[Row] = Field(max_length=10_000)


def bind_metric_view(snapshot, metric, scope):
    """Canonicalize only redundant model hints proven by the authorized grain."""
    view = metric_view(snapshot, metric, scope)
    params = metric["parameters"]
    if "view" in params:
        hint = params["view"]
        if view is None or not isinstance(hint, str) or snapshot["views"].get(hint) is not view:
            raise ValueError("mixed_grains")
        del params["view"]
    if view is not None and metric["method"] == "count" and metric.get("unit") == "observations":
        metric["unit"] = "条"


def metric_view(snapshot, metric, scope):
    """Select by registered measure, rejecting cross-grain aggregation."""
    views = snapshot.get("views", {})
    if not views:
        return None
    measures = {k: name for name, view in views.items() for k in view["measures"]}
    name = measures.get(metric.get("field"))
    view = views.get(name)
    fields = (set(snapshot["rows"][0]["values"]) if snapshot.get("rows")
              else {f["field_id"] for f in snapshot["schema"]["fields"]})
    allowed = set(view["dimensions"] + view["measures"]) if view else fields - measures.keys()
    used = set(scope["dimensions"]) | {c["field"] for c in scope["filters"]}
    if scope["time_range"]:
        used.add(scope["time_range"]["field"])
    used.update(metric[k] for k in ("field", "other_field") if metric.get(k))
    if metric["method"] not in NATIVE:
        used.update(metric.get("parameters", {}).get("inputs", []))
    if used - allowed:
        raise ValueError("mixed_grains")
    if view:
        grouped = set(scope["dimensions"]) | {f["field"] for f in scope["filters"] if f["op"]=="eq"}
        if set(view.get("required_dimensions", [])) - grouped:
            raise ValueError("mixed_grains")
    return view


class BatchPolicy(Record):
    version: Literal[1, 2]
    size: StrictInt = Field(ge=1, le=96)


def make_batches(metrics, remaining_budget):
    """Each metric is atomic, including its other_field, dimensions and time window."""
    ids = [metric["id"] for metric in metrics]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate_metric")
    width = remaining_budget["size"]
    # V1 snapshots used all-or-nothing admission. V2 keeps the whole plan;
    # each new batch must fit the remaining resources before it may run.
    if remaining_budget.get("version", 1) == 1 and len(ids) > min(
        remaining_budget["submissions"], width * remaining_budget["executions"]
    ):
        raise ValueError("analysis_batch_budget_exhausted")
    return [ids[i:i + width] for i in range(0, len(ids), width)]


def batch_plan(definition, index):
    batches = definition.get("metric_batches")
    if not batches:
        return definition
    ids = set(batches[index])
    selected = definition | {
        "metric_definitions": [m for m in definition["metric_definitions"] if m["id"] in ids],
        "batch_index": index,
    }
    if "result_tables" in definition:
        selected["result_tables"] = [
            table for table in definition["result_tables"]
            if any(table["id"] + "." + key in ids for key in table["columns"])
        ]
    if "metric_scopes" in definition:
        selected["metric_scopes"] = {k: v for k, v in definition["metric_scopes"].items() if k in ids}
    return selected


class Preparation(Record):
    report_requirements: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    batch_policy: BatchPolicy | None = Field(default=None, exclude_if=lambda value: value is None)
    workflow_id: UUID
    job_id: UUID
    source_data_version_id: UUID
    input_sha256: Digest
    analysis_goal: Goal
    data_schema: DataSchema = Field(alias="schema")
    rows: list[Row] = Field(max_length=50_000)
    views: dict[ID, DataView] = Field(default_factory=dict, max_length=128, exclude_if=lambda x: not x)
    source_links: dict[str, JsonValue] = Field(default_factory=dict, exclude_if=lambda x: not x)
    review_context: dict[str, JsonValue] = Field(default_factory=dict, exclude_if=lambda x: not x)
    scope: Scope
    facts: dict[Anchor, dict[str, JsonValue]] = Field(default_factory=dict, max_length=64)
    budget: Budget

    @model_validator(mode="after")
    def authorized_scope(self):
        fields = {field.field_id for field in self.data_schema.fields}
        measures = [key for view in self.views.values() for key in view.measures]
        if len(measures) != len(set(measures)) or any(set(row.values).intersection(measures) for row in self.rows):
            raise ValueError("ambiguous_view")
        for view in self.views.values():
            columns = set(view.dimensions + view.measures)
            if (columns - fields or set(view.required_dimensions)-set(view.dimensions) or set(view.dimensions).intersection(measures)
                    or len({row.id for row in view.rows}) != len(view.rows)
                    or any(row.values.keys() != columns for row in view.rows)):
                raise ValueError("invalid_view")
        target = set(self.scope.dimensions) | {condition.field for condition in self.scope.filters}
        target.update(
            field for metric in self.scope.metric_definitions
            for field in (metric.field, metric.other_field) if field is not None
        )
        if self.scope.time_range is not None:
            target.add(self.scope.time_range.field)
        if (
            len(fields) != len(self.data_schema.fields)
            or len({row.id for row in self.rows}) != len(self.rows)
            or any(row.values.keys() - fields for row in self.rows)
            or target - fields
            or self.scope.source_data_version_id not in (None, self.source_data_version_id)
            or len(set(self.scope.fact_refs)) != len(self.scope.fact_refs)
            or set(self.scope.fact_refs) - self.facts.keys()
        ):
            raise ValueError("analysis_scope_invalid")
        self.scope.source_data_version_id = self.source_data_version_id
        return self


class GroupValue(Record):
    groups: dict[ID, Value | None] = Field(max_length=16)
    period: Label | None
    value: Value | StatValue


class Claim(Record):
    claim_type: Literal["numeric", "statistical", "fact", "analysis"]
    claim_text: Annotated[StrictStr, Field(min_length=1, max_length=8192)]
    metric_id: ID | None = None
    value: StrictStr | StatValue | list[GroupValue] = Field()
    unit: Label | None = None
    formula: Metric | None = None
    source_dataset_version: UUID
    filters: list[Filter] = Field(max_length=64)
    group_by: list[ID] = Field(max_length=16)
    time_period: TimeRange | None
    evidence_refs: list[Anchor] = Field(max_length=64)

    @model_validator(mode="after")
    def bounded_value(self):
        if self.claim_type == "analysis":
            if (not isinstance(self.value, str) or not self.value.strip() or len(self.value.encode()) > 180 * 1024
                    or self.metric_id != "analysis" or not self.formula or self.formula.method != "artifact"):
                raise ValueError("analysis_artifact_invalid")
            return self
        if isinstance(self.value, str) and len(self.value) > 8192:
            raise ValueError("analysis_claim_limit")
        if len(canonical(self.model_dump(mode="json"))) > MAX_CLAIM_BYTES:
            raise ValueError("analysis_claim_limit")
        if self.claim_type != "fact" and not (self.metric_id and self.formula):
            raise ValueError("analysis_claim_metric_required")
        return self


def inputs(metric):
    return [f for f in [metric.get("field"), metric.get("other_field")] if f] + metric[
        "parameters"
    ].get("inputs", [])


def number(v):
    if (
        not isinstance(v, str)
        or not re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", v)
        or len(v) > 128
    ):
        raise ValueError("invalid_number")
    value = Decimal(v)
    if not value.is_finite() or abs(value.adjusted()) > 160:
        raise ValueError("invalid_number")
    return value
