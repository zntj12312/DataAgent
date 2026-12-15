"""Public P4 input contracts; report content is assembled by trusted code."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Text = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=160,
        pattern=r"^[^\x00-\x1f\x7f]+$",
    ),
]
Key = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")]
TemplateType = Literal["historical_report", "blank_template"]
OfficeFormat = Literal["docx", "xlsx"]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def bounded_packet(self) -> Self:
        if len(self.model_dump_json().encode()) > 96 * 1024:
            raise ValueError("report_payload_limit")
        return self


class TemplateCreate(Payload):
    goal: str | None = Field(default=None, min_length=1, max_length=2000)
    source_id: UUID
    display_name: Text
    template_type: TemplateType


class MetricRule(Payload):
    method: Key
    field: Key | None = None
    other_field: Key | None = None
    unit: Text | None = None
    time_grain: Literal["day", "week", "month", "quarter", "year"] | None = None
    parameters: dict[Key, Text] = Field(default_factory=dict, max_length=12)


class TemplateSection(Payload):
    id: Key
    title: Text
    level: int = Field(default=1, ge=1, le=3)
    required: bool = True
    metric_ids: list[Text] = Field(default_factory=list)
    chart_required: bool = False
    headers: list[Text] = Field(default_factory=list, max_length=7)
    column_widths: list[Annotated[float, Field(ge=1, le=100, allow_inf_nan=False)]] = (
        Field(default_factory=list, max_length=7)
    )


class TemplateEdit(Payload):
    report_sections: list[TemplateSection] = Field(min_length=1, max_length=36)
    metrics: list[Text] = Field(default_factory=list)
    metric_definitions: dict[Key, MetricRule] = Field(default_factory=dict)
    dimensions: list[Text] = Field(default_factory=list)
    comparison_methods: list[Text] = Field(default_factory=list)
    chart_requirements: list[Text] = Field(default_factory=list)
    writing_style: Text = "concise"
    unresolved_rules: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def distinct_sections(self) -> Self:
        if len({section.id for section in self.report_sections}) != len(
            self.report_sections
        ):
            raise ValueError("duplicate_report_section")
        return self


class ReportCreate(Payload):
    workflow_id: UUID
    data_version_id: UUID
    analysis_plan_version_id: UUID
    template_version_id: UUID
    claim_ids: list[UUID] = Field(min_length=1)
    report_goal: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ] = "Organize the verified analysis."
    previous_report_id: UUID | None = None
    allow_partial: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    revision_note: str | None = Field(
        default=None, min_length=1, max_length=1600, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def distinct_claims(self) -> Self:
        if self.revision_note and (
            not self.previous_report_id or not self.revision_note.strip()
        ):
            raise ValueError("previous_report_required")
        if len(set(self.claim_ids)) != len(self.claim_ids):
            raise ValueError("duplicate_report_claim")
        return self


class AdoptReport(Payload):
    version: int = Field(ge=1, strict=True)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


class ContentBlock(Payload):
    kind: Literal["summary", "table", "chart"]
    refs: list[UUID] = Field(min_length=1)


class DraftSection(Payload):
    section_id: Key
    claim_refs: list[UUID]
    chart_refs: list[UUID]
    content_blocks: list[ContentBlock] = Field(max_length=6)


class ReportPassage(Payload):
    section_id: Key
    kind: Literal["statistic", "document", "interpretation", "action", "gap"]
    text: str = Field(min_length=1, max_length=1600)
    points: list[Key]
    questions: list[Key]


class ReportDraft(Payload):
    passages: list[ReportPassage] = Field(default_factory=list)
    sections: list[DraftSection] = Field(min_length=1, max_length=36)
    unresolved_items: list[Text] = Field(default_factory=list)
