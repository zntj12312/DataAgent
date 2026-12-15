"""Request and execution contracts for declarative cleaning."""

from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal, Self, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.workflow_documents import ExtractionSchema, FieldId, FieldSpec

TypeName = Literal[
    "text", "integer", "decimal", "date", "month", "boolean", "datetime", "time"
]
Keys = Annotated[list[FieldId], Field(min_length=1, max_length=16)]
Cell = Annotated[str, Field(max_length=4096)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Convert(ClosedModel):
    op: Literal["convert_type"]
    field: FieldId
    to: TypeName


class Normalize(ClosedModel):
    op: Literal["normalize"]
    field: FieldId
    mode: Literal["strip", "lower", "upper", "casefold", "iso_date"]


class Keyed(ClosedModel):
    keys: Keys

    @model_validator(mode="after")
    def unique_keys(self) -> Self:
        if len(set(self.keys)) != len(self.keys):
            raise ValueError("Cleaning keys must be distinct")
        return self


class Deduplicate(Keyed):
    op: Literal["deduplicate"]
    keep: Literal["first", "last"] = "first"


class Missing(ClosedModel):
    op: Literal["handle_missing"]
    field: FieldId
    strategy: Literal["fill", "drop"]
    value: Cell | None = None

    @model_validator(mode="after")
    def valid_fill(self) -> Self:
        if (self.strategy == "fill") != (self.value is not None and self.value != ""):
            raise ValueError("A fill value is required only for the fill strategy")
        return self


class Outliers(ClosedModel):
    op: Literal["mark_outliers"]
    field: FieldId
    target: FieldId


class Merge(Keyed):
    op: Literal["merge_sources"]


Operation = Annotated[
    Convert | Normalize | Deduplicate | Missing | Outliers | Merge,
    Field(discriminator="op"),
]


class QualityField(ClosedModel):
    type: TypeName
    nullable: bool = True
    unique: bool = False
    min: Annotated[str, Field(max_length=128)] | None = None
    max: Annotated[str, Field(max_length=128)] | None = None
    enum: list[Cell] | None = Field(default=None, min_length=1, max_length=64)
    coerce: bool = False

    @model_validator(mode="after")
    def ordered_bounds(self) -> Self:
        if self.min is None and self.max is None:
            return self
        if self.type not in {"integer", "decimal"}:
            raise ValueError("Range constraints require a numeric field")
        try:
            low = Decimal(self.min) if self.min is not None else None
            high = Decimal(self.max) if self.max is not None else None
            if any(edge is not None and not edge.is_finite() for edge in (low, high)):
                raise ValueError("Range constraints require finite numbers")
            if low is not None and high is not None and low > high:
                raise ValueError("The minimum exceeds the maximum")
        except InvalidOperation:
            raise ValueError("Invalid range constraint") from None
        return self


class QualityRules(ClosedModel):
    fields: dict[FieldId, QualityField] = Field(default_factory=dict, max_length=128)
    primary_key: list[FieldId] = Field(default_factory=list, max_length=16)
    strict: bool = True

    @model_validator(mode="after")
    def unique_key_fields(self) -> Self:
        if len(set(self.primary_key)) != len(self.primary_key):
            raise ValueError("Primary key fields must be distinct")
        return self


class NewCleaningPlan(ClosedModel):
    plan_id: UUID | None = None
    schema_version: Literal[1] = 1
    reason: Annotated[str, Field(max_length=1024)] = ""
    operations: Annotated[list[Operation], Field(min_length=1, max_length=32)]
    quality: QualityRules = Field(default_factory=QualityRules)

    @property
    def risk(self) -> Literal["low", "high"]:
        return (
            "high"
            if any(
                isinstance(op, (Convert, Deduplicate, Missing, Merge))
                for op in self.operations
            )
            else "low"
        )


class PreviewRequest(ClosedModel):
    plan_version_id: UUID


class Confirmation(ClosedModel):
    plan_version_id: UUID
    input_data_version_id: UUID
    preview_fingerprint: Digest
    approve_high_risk: bool = False


def output_schema(
    source: ExtractionSchema,
    plan: NewCleaningPlan,
    *,
    identity_fields: list[str] | None = None,
) -> ExtractionSchema:
    fields = {field.field_id: field for field in source.fields}
    for operation in plan.operations:
        if isinstance(operation, Keyed):
            if any(key not in fields for key in operation.keys):
                raise ValueError("unknown_cleaning_field")
            if isinstance(operation, Merge) and operation.keys != identity_fields:
                raise ValueError("confirmed_identity_required")
            continue
        if operation.field not in fields:
            raise ValueError("unknown_cleaning_field")
        original = fields[operation.field]
        if isinstance(operation, Convert):
            if original.unit is not None and operation.to not in {
                "integer",
                "decimal",
                "text",
            }:
                raise ValueError("unit_incompatible")
            fields[operation.field] = original.model_copy(
                update={"data_type": operation.to}
            )
        if isinstance(operation, Normalize):
            allowed = (
                {"text", "string", "date"}
                if operation.mode == "iso_date"
                else {"text", "string"}
            )
            if original.data_type not in allowed:
                raise ValueError("normalization_type_mismatch")
            if operation.mode == "iso_date":
                fields[operation.field] = original.model_copy(
                    update={"data_type": "date"}
                )
        if isinstance(operation, Outliers):
            if original.data_type not in {"integer", "decimal", "number"}:
                raise ValueError("outlier_type_mismatch")
            if operation.target in fields or operation.target in {
                field.display_name for field in fields.values()
            }:
                raise ValueError("duplicate_output_field")
            fields[operation.target] = FieldSpec(
                field_id=operation.target,
                display_name=operation.target,
                data_type="boolean",
                description="IQR outlier flag",
                semantic_definition="Outside the inclusive 1.5 IQR bounds",
                required=False,
            )
    schema = ExtractionSchema(fields=list(fields.values()))
    quality_rules(schema, plan)
    return schema


def quality_rules(schema: ExtractionSchema, plan: NewCleaningPlan) -> QualityRules:
    expected = {field.field_id: field for field in schema.fields}
    if (set(plan.quality.fields) | set(plan.quality.primary_key)) - expected.keys():
        raise ValueError("unknown_quality_field")
    fields = {}
    aliases = {"string": "text", "number": "decimal"}
    for key, field in expected.items():
        kind = cast(TypeName, aliases.get(field.data_type, field.data_type))
        declared = plan.quality.fields.get(key)
        if declared and (
            declared.type != kind or (declared.nullable and field.required)
        ):
            raise ValueError("quality_type_mismatch")
        fields[key] = declared or QualityField(type=kind, nullable=not field.required)
    return QualityRules(
        fields=fields, primary_key=plan.quality.primary_key, strict=plan.quality.strict
    )
