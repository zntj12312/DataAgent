"""Bind the semantic report outline to submitted results and canonical Office values."""

import json
from collections import Counter
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from app.schemas.report_workflow import ReportDraft, TemplateEdit

# Match the Gateway's registered DeepSeek context, not the cumulative analysis budget.
REPORT_MODEL_WINDOW = 1_000_000
MAX_REPORT_ROWS = 800
MAX_CELL_CHARS = 1800


class ReportFailure(ValueError):
    """A stable report rejection suitable for workflow diagnostics."""


def text_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        rendered = value
    elif isinstance(value, (dict, list)):
        rendered = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    else:
        rendered = str(value)
    if len(rendered) > MAX_CELL_CHARS or any(ord(char) < 32 for char in rendered):
        raise ReportFailure("report_cell_limit")
    return rendered


def output_rows(snapshot: dict) -> list[dict]:
    value = snapshot.get("value")
    points = value if isinstance(value, list) else [{"value": value}]
    rows = []
    if len(points) > MAX_REPORT_ROWS:
        raise ReportFailure("report_row_limit")
    for point in points:
        if (
            not isinstance(point, dict)
            or "value" not in point
            or point["value"] is None
        ):
            raise ReportFailure("report_value_missing")
        descriptors = [snapshot["method"]]
        if isinstance(groups := point.get("groups"), dict):
            descriptors.extend(
                f"{name}={text_value(item)}" for name, item in sorted(groups.items())
            )
        if snapshot["filters"]:
            descriptors.append(text_value(snapshot["filters"]))
        rows.append(
            {
                "claim_id": snapshot["claim_id"],
                "verification_id": snapshot["verification_id"],
                "metric": snapshot["metric"],
                "value": text_value(point["value"]),
                "unit": snapshot["unit"] or "",
                "period": text_value(point.get("period") or snapshot["period"]),
                "scope": text_value(" | ".join(descriptors)),
            }
        )
    return rows


def metric_compatibility(spec: dict, facts: dict[str, dict]) -> None:
    definitions = spec.get("metric_definitions", {})
    if any(
        facts[item]["metric"] in definitions
        and not matches(definitions[facts[item]["metric"]], facts[item])
        for item in facts
    ):
        raise ReportFailure("report_metric_scope_mismatch")
    if set(spec.get("comparison_methods", [])) - {
        item["method"] for item in facts.values()
    }:
        raise ReportFailure("report_metric_scope_mismatch")
    if spec.get("dimensions") and any(
        set(spec["dimensions"]) != set(item["dimensions"]) for item in facts.values()
    ):
        raise ReportFailure("report_metric_scope_mismatch")


def matches(rule: dict, evidence: dict) -> bool:
    return all(
        rule.get(key) == evidence.get(key)
        for key in (
            "method",
            "field",
            "other_field",
            "unit",
            "time_grain",
            "parameters",
        )
    )


def sections_for_model(spec: dict, facts: dict[str, dict]) -> list[dict]:
    context = []
    covered: set[str] = set()
    metric_compatibility(spec, facts)
    for section in spec["report_sections"]:
        metrics = set(section["metric_ids"])
        allowed = [
            key
            for key, evidence in facts.items()
            if not metrics or evidence["metric"] in metrics
        ]
        charts = [
            facts[key]["chart_ref"] for key in allowed if facts[key].get("chart_ref")
        ]
        if (
            section["required"]
            and (not allowed or metrics - {facts[key]["metric"] for key in allowed})
        ) or (section["chart_required"] and not charts):
            raise ReportFailure("report_section_evidence_missing")
        covered.update(allowed)
        context.append(
            {
                "id": section["id"],
                "title": section["title"],
                "required": section["required"],
                "claim_ids": allowed,
                "chart_refs": list(dict.fromkeys(charts))
                if section["chart_required"]
                else [],
            }
        )
    if set(facts) != covered or (
        spec.get("chart_requirements")
        and not any(section["chart_refs"] for section in context)
    ):
        raise ReportFailure("report_section_evidence_missing")
    return context


def summary_note(evidence: dict) -> str:
    value = evidence["value"]
    if isinstance(value, list):
        return text_value(
            f"{evidence['metric']}：共 {len(value)} 条分组或时间点（{evidence['method']}），详见证据表。"
        )
    unit = f" {evidence['unit']}" if evidence["unit"] else ""
    period = f"（{evidence['period']}）" if evidence["period"] else ""
    rendered = f"{evidence['metric']}：{text_value(value)}{unit}{period}。"
    return (
        rendered
        if len(rendered) <= MAX_CELL_CHARS
        else f"{evidence['metric']}：结论见证据表。"
    )


def build_report(
    spec: dict,
    facts: dict[str, dict],
    raw_draft: object,
    *,
    writing: dict | None = None,
) -> dict:
    if spec["unresolved_rules"]:
        raise ReportFailure("report_rules_unresolved")
    expected = sections_for_model(spec, facts)
    try:
        draft = ReportDraft.model_validate(raw_draft)
    except ValidationError:
        raise ReportFailure("report_invalid_draft") from None
    if draft.unresolved_items or [section.section_id for section in draft.sections] != [
        item["id"] for item in expected
    ]:
        raise ReportFailure("report_invalid_draft")
    sections = []
    for layout, constraints, section in zip(
        spec["report_sections"], expected, draft.sections, strict=True
    ):
        claim_refs, chart_refs = (
            list(map(str, section.claim_refs)),
            list(map(str, section.chart_refs)),
        )
        claims = [
            str(ref)
            for block in section.content_blocks
            if block.kind in {"summary", "table"}
            for ref in block.refs
        ]
        charts = [
            str(ref)
            for block in section.content_blocks
            if block.kind == "chart"
            for ref in block.refs
        ]
        if (
            Counter(claim_refs) != Counter(constraints["claim_ids"])
            or Counter(chart_refs) != Counter(constraints["chart_refs"])
            or set(claims) != set(claim_refs)
            or Counter(charts) != Counter(chart_refs)
        ):
            raise ReportFailure("report_unbound_content")
        rows = [row for ref in claim_refs for row in output_rows(facts[ref])]
        sections.append(
            {
                "id": section.section_id,
                "title": layout["title"],
                "level": layout["level"],
                "headers": layout["headers"],
                "column_widths": layout["column_widths"],
                "rows": rows,
                "notes": [
                    summary_note(facts[ref])
                    for ref in dict.fromkeys(
                        str(ref)
                        for block in section.content_blocks
                        if block.kind == "summary"
                        for ref in block.refs
                    )
                ],
                "chart_refs": chart_refs,
            }
        )
    if sum(len(section["rows"]) for section in sections) > MAX_REPORT_ROWS:
        raise ReportFailure("report_row_limit")
    report = {
        "title": spec["display_name"],
        "sections": sections,
        "required_sections": [item["id"] for item in expected if item["required"]],
        "unresolved_items": [],
    }

    if writing:
        from app.services.report_fidelity import apply_delivery

        return apply_delivery(report, spec, facts, draft, writing)
    if draft.passages:
        raise ReportFailure("report_invalid_draft")
    return report


def spec_checks(edit: TemplateEdit) -> None:
    metrics = set(edit.metrics)
    required = {
        metric for section in edit.report_sections for metric in section.metric_ids
    }
    if (
        edit.unresolved_rules
        or metrics | required != set(edit.metric_definitions)
        or required - metrics
    ):
        raise ReportFailure("report_rules_unresolved")
    if edit.chart_requirements and not any(
        section.chart_required for section in edit.report_sections
    ):
        raise ReportFailure("report_rules_unresolved")


def as_uuid(value: object) -> UUID:
    try:
        return UUID(str(value))
    except ValueError, TypeError:
        raise ReportFailure("report_scope_invalid") from None
