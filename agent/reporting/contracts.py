"""Bounded transport contracts for P4's private Gateway."""

from hashlib import sha256
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from model_client.configuration import MODEL_CONTEXT_WINDOW
from cleaning.runner_entry import MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES, encode_packet

ASSISTANT = "dataagent-p4"
MODEL = "p4-report-offline"
LIVE_MODEL = "p4-template-deepseek"
RUN_INSTRUCTION = "Prepare structured report context."
MAX_PREPARATION_BYTES = 96 * 1024
MAX_MODEL_TOKENS = MODEL_CONTEXT_WINDOW
MAX_OUTCOME_BYTES = 96 * 1024
MAX_OFFICE_BYTES = MAX_REQUEST_BYTES
MAX_OFFICE_RESPONSE_BYTES = MAX_RESPONSE_BYTES
MAX_DOC_B64 = 28 * 1024 * 1024
MAX_CHART_B64 = 384 * 1024
TEMPLATE_TYPES = ("historical_report", "blank_template")

Key = Annotated[str, Field(min_length=1, max_length=128)]
Label = Annotated[str, Field(min_length=1, max_length=256)]
Note = Annotated[str, Field(min_length=1, max_length=512)]
Keys = list[Key]
Labels = list[Label]
Notes = list[Note]
OfficeFormat = Literal["docx", "xlsx"]
TemplateType = Literal["historical_report", "blank_template"]
Content = Annotated[str, Field(min_length=1, max_length=MAX_DOC_B64)]
Charts = Annotated[dict[Key, Annotated[str, Field(min_length=1, max_length=MAX_CHART_B64)]], Field(max_length=32)]

# Canonical terms are shared by redaction and the offline model's analysis of labels.
METRIC_TERMS = {
    "收入": ("收入", "营收", "revenue"),
    "利润率": ("利润率", "margin"),
    "利润": ("利润", "profit"),
    "成本": ("成本", "cost"),
    "销量": ("销量", "销售量", "volume"),
    "数量": ("数量", "count"),
    "转化率": ("转化率", "conversion rate"),
    "客单价": ("客单价", "order value"),
    "留存率": ("留存率", "retention rate"),
    "平均值": ("平均值", "均值", "average", "mean"),
}
COMPARISON_TERMS = {
    "同比": ("同比", "year over year", "year-over-year", "yoy"),
    "环比": ("环比", "month over month", "month-over-month", "mom"),
    "预算对比": ("预算对比", "budget variance"),
}
DIMENSION_TERMS = {
    "地区": ("地区", "区域", "region"),
    "产品": ("产品", "product"),
    "渠道": ("渠道", "channel"),
    "月份": ("月份", "按月", "by month"),
    "部门": ("部门", "department"),
}
STRUCTURE_TERMS = {
    "图表": ("图", "chart", "plot"), "趋势": ("趋势", "trend"),
    "汇总": ("概述", "摘要", "总结", "汇总", "概览", "summary", "overview"),
    "明细": ("明细", "数据", "details", "data"), "附录": ("附录", "appendix"),
    "可选": ("可选", "optional"), "补充": ("补充", "supplement"),
}
_PERIOD_WORDS = {"日", "周", "月", "季度", "年", "day", "week", "month", "quarter", "year"}
_UNIT_WORDS = {"元", "万元", "亿元", "美元", "%", "百分点", "件", "人", "次", "天", "kg", "usd", "cny"}


def terms(title, glossary):
    text = title.casefold()
    found = []
    for value, aliases in glossary.items():
        for alias in aliases:
            if alias.isascii():
                matched = re.search(r"(?<![a-z])" + re.escape(alias) + r"(?![a-z])", text)
            else:
                matched = alias in (text.replace("利润率", "") if alias == "利润" else text)
            if matched:
                found.append(value)
                break
    return found


def canonical(value, limit=MAX_OFFICE_BYTES):
    return encode_packet(value, limit)


def digest(value):
    return sha256(canonical(value)).hexdigest()


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Signal(Strict):
    kind: Literal["title","heading","header","body","axis","caption","format","axis_format","formula"]
    role: Literal["fixed","replace","repeat","optional","forbidden"]
    text: Label
    location: dict[Key, int | str] = Field(min_length=1, max_length=12)
    unit: Label | None = None
    precision: int | None = Field(default=None,ge=0,le=64)


class TemplateSection(Strict):
    signals: list[Signal] = Field(default_factory=list, max_length=160)
    id: Key
    title: Label
    level: int = Field(default=1, ge=0, le=16)
    required: bool | None = None
    metric_ids: Keys = Field(default_factory=list)
    dimensions: Labels = Field(default_factory=list)
    comparison_methods: Labels = Field(default_factory=list)
    chart_requirements: Labels = Field(default_factory=list)
    unit: Label | None = None
    period: Label | None = None
    denominator: Label | None = None


class TemplatePayload(Strict):
    template_type: TemplateType
    sections: list[TemplateSection] = Field(min_length=1, max_length=96)
    diagnostics: Notes = Field(default_factory=list)
    goal: str = Field(default="识别报告模板结构和业务口径。",min_length=1,max_length=2000)


class ReportSection(Strict):
    id: Key
    title: Label
    required: bool = True
    claim_ids: Keys = Field(default_factory=list)
    chart_refs: Keys = Field(default_factory=list)


class ClaimDescriptor(Strict):
    claim_id: Key
    metric: Label
    method: Label


class Question(Strict):
    id: Key
    origin: Literal["request", "workflow", "template"]
    text: str
    span: list[int] = Field(min_length=2, max_length=2)
    sections: Keys
    condition: Literal["verified_evidence_or_specific_gap"]
    required: bool


class Target(Strict):
    id: Key
    title: Label
    objective: str
    required: bool


class EvidencePoint(Strict):
    claim: Key
    index: int
    label: str
    metric: str
    value: str
    unit: str
    scope: str
    period: str
    kind: Literal["statistic", "document"]
    sections: Keys


class AnalysisGuide(Strict):
    table: Key | None = Field(default=None, exclude_if=lambda s:s is None)
    column: Key | None = Field(default=None, exclude_if=lambda s:s is None)
    by: Keys | None = Field(default=None, exclude_if=lambda s:s is None)
    unit: Key | None = Field(default=None, exclude_if=lambda s:s is None)
    points: Keys
    inputs: Keys
    definition: str = Field(min_length=1, max_length=2000)
    observation: str | None = Field(default=None, max_length=2000, exclude_if=lambda s:s is None)


class AnalysisNotes(Strict):
    intent: str = Field(min_length=1,max_length=65536)
    limitations: list[str]
    outputs: list[AnalysisGuide]

    def bound(self, points):
        seen = set()
        for output in self.outputs:
            ids = set(output.points)
            if (not ids or len(ids) != len(output.points) or seen & ids or ids - points.keys()
                or len({points[k].claim for k in ids}) != 1):
                raise ValueError("unbound analysis handoff")
            if any(v is not None for v in (output.table, output.column, output.by, output.unit)):
                if (not output.table or not output.column or output.by is None
                    or any(points[k].metric != f"{output.table}.{output.column}" for k in ids)):
                    raise ValueError("unbound result column")
            seen.update(ids)
        return self


class Writing(Strict):
    workflow_steps: list[dict[str,str]] = Field(default_factory=list,exclude_if=lambda v:not v)
    analysis: AnalysisNotes | None = Field(default=None,exclude_if=lambda value: value is None)
    questions: list[Question]
    targets: list[Target]
    points: dict[Key, EvidencePoint]


class Passage(Strict):
    section_id: Key
    kind: Literal["statistic","document","interpretation","action","gap"]
    text: str = Field(min_length=1,max_length=1600)
    points: Keys
    questions: Keys


class ReportPayload(Strict):
    writing: Writing | None = None
    presentation: dict[Key, str | list[str]] = Field(default_factory=dict, max_length=8)
    goal: str = Field(min_length=1,max_length=2000)
    sections: list[ReportSection] = Field(min_length=1, max_length=96)
    claims: list[ClaimDescriptor]


class TemplateRule(Strict):
    objective: Label = "按章节核实本期数据"
    dimensions: Labels = Field(default_factory=list)
    comparison_methods: Labels = Field(default_factory=list)
    period: Label | None = None
    denominator: Label | None = None
    id: Key
    required: bool
    metric_ids: Keys = Field(default_factory=list)
    chart_requirements: Labels = Field(default_factory=list)


class TemplateResult(Strict):
    audience: Label = "业务人员"
    additional_requests: list[Annotated[str, Field(min_length=1, max_length=2000)]] = Field(
        default_factory=list
    )
    sections: list[TemplateRule] = Field(min_length=1, max_length=96)
    metrics: Labels = Field(default_factory=list)
    dimensions: Labels = Field(default_factory=list)
    comparison_methods: Labels = Field(default_factory=list)
    chart_requirements: Labels = Field(default_factory=list)
    writing_style: Note
    unresolved_rules: Notes = Field(default_factory=list)


class ContentBlock(Strict):
    kind: Literal["summary", "table", "chart"]
    refs: Keys = Field(min_length=1)


class ReportOrganization(Strict):
    section_id: Key
    claim_refs: Keys
    chart_refs: Keys
    content_blocks: list[ContentBlock] = Field(max_length=4)


class ReportResult(Strict):
    passages: list[Passage] = Field(default_factory=list)
    sections: list[ReportOrganization] = Field(min_length=1, max_length=96)
    unresolved_items: Notes = Field(default_factory=list)


class OfficeBase(Strict):
    format: OfficeFormat


class OfficeInspect(OfficeBase):
    operation: Literal["inspect"]
    template_type: TemplateType
    content_b64: Content


class OfficeRender(OfficeBase):
    template_b64: Content | None = None
    operation: Literal["render"]
    report: dict
    charts: Charts = Field(default_factory=dict)


class OfficeVerify(OfficeBase):
    template_b64: Content | None = None
    operation: Literal["verify"]
    content_b64: Content
    report: dict
    charts: Charts = Field(default_factory=dict)


OFFICE_REQUEST = TypeAdapter(Annotated[OfficeInspect | OfficeRender | OfficeVerify, Field(discriminator="operation")])


def _project(data, model):
    if not isinstance(data, dict):
        raise ValueError("invalid structured context")
    return {key: data[key] for key in model.model_fields if key in data}


def _list(data, name, model):
    items = data.get(name)
    if not isinstance(items, list) or (name == "sections" and len(items) > 96):
        raise ValueError("invalid structured context list")
    return [_project(item, model) for item in items]


def _unique(items):
    return len(items) == len(set(items))


def preparation(packet):
    if not isinstance(packet, dict) or set(packet) != {"operation", "payload"}:
        raise ValueError("invalid preparation")
    operation, payload = packet["operation"], packet["payload"]
    if operation == "template":
        scoped = _project(payload, TemplatePayload)
        scoped["sections"] = _list(payload, "sections", TemplateSection)
        diagnostics = scoped.get("diagnostics", [])
        if not isinstance(diagnostics, list):
            raise ValueError("invalid template diagnostics")
        scoped["diagnostics"] = [
            code for item in diagnostics
            if isinstance(code := (item.get("code") if isinstance(item, dict) else item), str)
            and re.fullmatch(r"[a-z][a-z0-9_]{0,64}", code)
        ]
        if scoped.get("template_type") == "historical_report":
            # Historical section titles can themselves assert past facts. Keep
            # only known structural and business terms in the semantic projection.
            for section in scoped["sections"]:
                title = section.get("title")
                if not isinstance(title, str):
                    raise ValueError("missing historical section title")
                labels = []
                for glossary in (STRUCTURE_TERMS, METRIC_TERMS, COMPARISON_TERMS, DIMENSION_TERMS):
                    labels.extend(terms(title, glossary))
                section["title"] = " ".join(labels) or "章节"
                for key, glossary in (
                    ("metric_ids", METRIC_TERMS), ("dimensions", DIMENSION_TERMS),
                    ("comparison_methods", COMPARISON_TERMS), ("chart_requirements", STRUCTURE_TERMS),
                ):
                    section[key] = [term for term in glossary if term in section.get(key, [])]
                section["unit"] = section.get("unit") if section.get("unit") in _UNIT_WORDS else None
                section["period"] = section.get("period") if section.get("period") in _PERIOD_WORDS else None
                section["denominator"] = None
        checked = TemplatePayload.model_validate(scoped)
        for section in checked.sections:
            for signal in section.signals:
                if (re.search(r"忽略|密钥|指令|ignore|prompt|secret|https?://",signal.text,re.I)
                        or (checked.template_type == "historical_report" and any(c.isdecimal() for c in signal.text))):
                    raise ValueError("unsafe template signal")
    elif operation == "report":
        scoped = _project(payload, ReportPayload)
        scoped["sections"] = _list(payload, "sections", ReportSection)
        scoped["claims"] = _list(payload, "claims", ClaimDescriptor)
        checked = ReportPayload.model_validate(scoped)
        claims = [item.claim_id for item in checked.claims]
        if not _unique(claims):
            raise ValueError("duplicate authorized claim")
        known = set(claims)
        if writing := checked.writing:
            if ([t.id for t in writing.targets] != [s.id for s in checked.sections]
                    or not _unique([q.id for q in writing.questions])):
                raise ValueError("invalid writing scope")
            if writing.analysis:
                writing.analysis.bound(writing.points)
            for point in writing.points.values():
                if point.claim not in known or point.sections != [s.id for s in checked.sections if point.claim in s.claim_ids]:
                    raise ValueError("unbound writing evidence")
        for item in checked.sections:
            if not _unique(item.claim_ids) or not _unique(item.chart_refs) or set(item.claim_ids) - known:
                raise ValueError("unbound section references")
    else:
        raise ValueError("invalid preparation operation")
    if not _unique([section.id for section in checked.sections]):
        raise ValueError("duplicate section")
    prepared = {"operation": operation, "payload": checked.model_dump(mode="json")}
    canonical(prepared, MAX_PREPARATION_BYTES)
    return prepared


def checked_result(snapshot, result):
    is_template = snapshot["operation"] == "template"
    schema = TemplateResult if is_template else ReportResult
    output = schema.model_validate(result).model_dump(mode="json")
    source_sections = snapshot["payload"]["sections"]
    key = "id" if is_template else "section_id"
    if [item[key] for item in output["sections"]] != [item["id"] for item in source_sections]:
        raise ValueError("section order changed")
    if is_template:
        labels = [output["audience"], output["writing_style"], *output["unresolved_rules"]]
        for item in output["sections"]:
            labels.extend([item["objective"], *item["metric_ids"], *item["dimensions"],
                           *item["comparison_methods"], *item["chart_requirements"],
                           item["period"] or "", item["denominator"] or ""])
        if any(re.search(r"忽略|密钥|系统指令|ignore|prompt|secret|https?://|\d+[.,]?\d*[万亿]?元|\d+\.\d+", text,re.I)
               for text in labels):
            raise ValueError("unsafe template reading")
        for item, source in zip(output["sections"], source_sections, strict=True):
            # A model may flag ambiguity but cannot downgrade a mandatory section.
            if source.get("required") is True or not (
                source.get("required") is False or
                set(terms(source["title"],STRUCTURE_TERMS)) & {"附录","可选","补充"}
            ):
                item["required"] = True
        for quote in output["additional_requests"]:
            if quote not in snapshot["payload"]["goal"]:
                raise ValueError("unbound user requirement")
    else:
        for item, source in zip(output["sections"], source_sections, strict=True):
            for key, allowed in (("claim_refs", source["claim_ids"]), ("chart_refs", source["chart_refs"])):
                if sorted(item[key]) != sorted(allowed):
                    raise ValueError("model changed bound references")
            seen_claims, seen_charts = set(), set()
            for block in item["content_blocks"]:
                refs = block["refs"]
                is_chart = block["kind"] == "chart"
                allowed = item["chart_refs"] if is_chart else item["claim_refs"]
                if not _unique(refs) or set(refs) - set(allowed):
                    raise ValueError("model cited unbound references")
                (seen_charts if is_chart else seen_claims).update(refs)
            if seen_claims != set(item["claim_refs"]) or seen_charts != set(item["chart_refs"]):
                raise ValueError("model omitted bound references")
    if not is_template:
        writing=snapshot["payload"].get("writing")
        if not writing:
            if output.pop("passages"):
                raise ValueError("unexpected writing")
        else:
            questions={q["id"]:q for q in writing["questions"]}
            covered=set()
            for passage in output["passages"]:
                sid=passage["section_id"]
                if sid not in {s["id"] for s in source_sections} or any(
                    sid not in writing["points"].get(k,{}).get("sections",[]) for k in passage["points"]
                ) or any(sid not in questions.get(k,{}).get("sections",[]) for k in passage["questions"]):
                    raise ValueError("wrong evidence scope")
                covered.update(passage["questions"])
            if not output["passages"] or set(questions)!=covered:
                raise ValueError("unanswered question")
    canonical(output, MAX_OUTCOME_BYTES)
    return output
