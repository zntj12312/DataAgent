"""Compile a reviewed template and verbatim goal into a versioned workflow scope."""

import json
import re
from hashlib import sha256
from uuid import UUID


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _hash(value: object) -> str:
    return sha256(_json(value).encode()).hexdigest()


def _clauses(goal: str):
    for match in re.finditer(r"[^。！？；\n，,;!?]+", goal):
        text = match.group().strip()
        if text:
            start = match.start() + len(match.group()) - len(match.group().lstrip())
            yield text, [start, start + len(text)]


def _selection(goal, sections, physical, selected):
    ids = {s["id"] for s in sections}
    if selected and (len(set(selected)) != len(selected) or set(selected) - ids):
        raise ValueError("unknown_template_section")
    scope = set()
    for text, _ in _clauses(goal):
        match = re.fullmatch(r"(?:请)?(?:只|仅)(?:做|分析|保留|生成|看|需要)(.+)", text)
        if not match:
            continue
        title = match[1].strip(" 《》“”")
        matches = []
        for i, section in enumerate(sections, 1):
            key = section["id"]
            headings = [
                s["text"] for s in physical.get(key, []) if s["kind"] == "heading"
            ]
            if title in (section["title"], key, f"第{i}章", *headings):
                matches.append(key)
        if len(matches) != 1:
            raise ValueError("ambiguous_template_section")
        scope.update(matches)
    if scope and selected and set(selected) != scope:
        raise ValueError("ambiguous_template_section")
    return scope or set(selected or ids)


def _blockers(text, displays, index):
    reasons = []
    if re.search(r"同比|去年同期|year.over.year|\byoy\b", text, re.I) and not index.get(
        "prior_period_confirmed"
    ):
        reasons.append("missing_prior_period")
    units = {d.get("unit") for d in displays}
    for family in ({"元", "万元", "亿元", "千元"}, {"件", "万件"}, {"人", "万人"}):
        if len(family & units) > 1:
            reasons.append("display_unit_conflict")
            break
    return reasons


def source_review(spec: dict) -> dict:
    """Only for the untouched reader draft. A business label is not an executable ID."""
    from app.services.report_content import ReportFailure

    if (
        not spec.get("interpretation")
        or spec.get("metric_definitions")
        or not spec.get("metrics")
        or spec.get("source_review")
    ):
        raise ReportFailure("report_rules_unresolved")
    reading = {row["id"]: row for row in spec["interpretation"].get("sections", [])}
    questions = []
    for section in spec["report_sections"]:
        if section["id"] not in reading:
            raise ReportFailure("report_rules_unresolved")
        for metric in section["metric_ids"]:
            questions.append(f"{section['title']}中核实{metric}的计算定义、单位和期间")
    for metric in spec["metrics"]:
        if not any(
            metric in section["metric_ids"] for section in spec["report_sections"]
        ):
            questions.append(f"核实{metric}的计算定义、单位和期间")
    for key, title in (("dimensions", "分析维度"), ("comparison_methods", "比较方式")):
        if spec[key]:
            questions.append(f"按资料核实{title}：" + "、".join(spec[key]))
    questions.extend(
        f"结合资料核实以下待定口径：{rule}" for rule in spec["unresolved_rules"]
    )
    return {
        "questions": list(dict.fromkeys(questions)),
        "dimensions": spec["dimensions"],
        "comparisons": spec["comparison_methods"],
        "metrics": spec["metrics"],
        "rules": spec["unresolved_rules"],
    }


def derive_requirements(
    goal: str, template_spec: dict, source_index: dict
) -> list[dict]:
    """Only trusted source metadata can establish availability of a comparison period."""
    sections = template_spec["report_sections"]
    physical = {
        s["id"]: s.get("signals", []) for s in template_spec.get("source_sections", [])
    }
    readings = {
        s["id"]: s for s in template_spec.get("interpretation", {}).get("sections", [])
    }
    selected = _selection(goal, sections, physical, source_index.get("section_ids"))
    result = []
    for section in sections:
        key = section["id"]
        if key not in selected:
            continue
        reading = readings.get(key, {})
        signals = physical.get(key, [])
        display = [
            {k: s.get(k) for k in ("location", "kind", "unit", "precision")}
            for s in signals
            if s.get("unit") or s.get("precision") is not None
        ]
        comparisons = reading.get(
            "comparison_methods", template_spec.get("comparison_methods", [])
        )
        objective = reading.get("objective", "")
        text = section["title"]
        result.append(
            {
                "id": "section-" + key,
                "origin": "template",
                "section_id": key,
                "text": text,
                "objective": objective,
                "required": section["required"],
                "metrics": section["metric_ids"],
                "dimensions": reading.get(
                    "dimensions", template_spec.get("dimensions", [])
                ),
                "comparisons": comparisons,
                "period": reading.get("period"),
                "denominator": reading.get("denominator"),
                "chart_required": section["chart_required"],
                "anchors": [
                    {"kind": s["kind"], "location": s["location"]} for s in signals
                ],
                "display": display,
                "conditions": [
                    "verified_claims",
                    *(["verified_chart"] if section["chart_required"] else []),
                ],
                "blockers": _blockers(
                    " ".join([text, objective, *comparisons]), display, source_index
                ),
            }
        )
    if agenda := template_spec.get("source_review"):
        if len(selected) != len(sections):
            raise ValueError("source_review_requires_full_scope")
        # Included in the bound digest and supplied to both planner and reviewer.
        offset = 0
        for index, question in enumerate(agenda["questions"]):
            result.append(
                {
                    "id": f"source-{index}",
                    "origin": "source_review",
                    "section_id": None,
                    "required": True,
                    "text": question,
                    "additional": False,
                    "span": [offset, offset + len(question)],
                    "conditions": ["verified_claims", "source_review"],
                    "blockers": _blockers(question, [], source_index),
                }
            )
            offset += len(question) + 1
    # Cover every non-empty source span, even when the reader overlooked an addition.
    for text, span in _clauses(goal):
        related = [
            r["section_id"]
            for r in result
            if r["origin"] == "template" and r["text"] in text
        ]
        result.append(
            {
                "id": f"user-{span[0]}-{span[1]}",
                "origin": "user",
                "span": span,
                "text": text,
                "section_id": related[0] if len(related) == 1 else "supplement",
                "required": True,
                "conditions": ["verified_response"],
                "additional": bool(
                    re.search(r"另加|新增|额外|另外|补充|渠道|\bchannel\b", text, re.I)
                ),
                "blockers": _blockers(text, [], source_index),
            }
        )
    return result


def _business(row):
    return {
        key: value
        for key, value in row.items()
        if key not in {"display", "anchors", "blockers"}
    }


def analysis_key(requirements: list[dict], spec: dict) -> str:
    return _hash(
        {
            "scope": [_business(r) for r in requirements],
            "definitions": spec.get("metric_definitions", {}),
            "dimensions": spec.get("dimensions", []),
            "comparisons": spec.get("comparison_methods", []),
        }
    )


def for_model(requirements: list[dict]) -> list[str]:
    return [
        _json(
            _business(row)
            | {"missing_prior_period": "missing_prior_period" in row["blockers"]}
        )
        for row in requirements
    ]


def make_binding(owner: UUID, version, goal: str, section_ids=None) -> dict:
    requirements = derive_requirements(goal, version.spec, {"section_ids": section_ids})
    binding = {
        "owner_id": str(owner),
        "version_id": str(version.id),
        "goal": goal,
        "spec_sha256": version.spec_sha256,
        "section_ids": section_ids,
        "analysis_key": analysis_key(requirements, version.spec),
        "metric_definitions": version.spec.get("metric_definitions", {}),
        "requirements": requirements,
    }
    return binding | {"digest": _hash(binding)}


def validate_binding(binding: dict, owner: UUID) -> None:
    if (
        binding.get("owner_id") != str(owner)
        or not binding.get("requirements")
        or binding.get("digest")
        != _hash({k: v for k, v in binding.items() if k != "digest"})
    ):
        raise ValueError("invalid_report_binding")


def projection(context, owner) -> dict:
    binding = context.get("report_binding")
    if binding is None:
        return {}
    validate_binding(binding, owner)
    return {"report_requirements": for_model(binding["requirements"])}


def retain_reviewed_interpretation(previous, spec):
    """A subsequent manual edit overrides the reader's original suggestions."""
    readings = []
    old = {s["id"]: s for s in previous["report_sections"]}
    current = {s["id"]: s for s in spec["report_sections"]}
    for original in previous.get("interpretation", {}).get("sections", []):
        key = original["id"]
        if key not in current:
            continue
        reading = dict(original)
        for name in ("comparison_methods", "dimensions"):
            if spec[name] != previous[name]:
                reading[name] = spec[name]
        if any(
            old[key].get(k) != current[key].get(k) for k in ("metric_ids", "title")
        ) or any(previous[n] != spec[n] for n in ("dimensions", "comparison_methods")):
            for name in ("objective", "period", "denominator"):
                reading.pop(name, None)
        reading.update({k: current[key][k] for k in ("metric_ids", "required")})
        readings.append(reading)
    if "interpretation" in previous:
        spec["interpretation"] = previous["interpretation"] | {"sections": readings}


def check_sources(session, owner, data_id, template):
    """Check the actual analysis lineage again, including restyling and cleaned data."""
    from app.services.cleaning_storage import CleaningFailure, original_version
    from app.services.report_content import ReportFailure
    from app.services.workflow_records import version_sources
    from app.workflow_models import DataVersion, ExtractionVersion

    data = session.get(DataVersion, data_id)
    if data is None or data.user_id != owner:
        raise ReportFailure("report_scope_invalid")
    try:
        original = original_version(session, data)
    except CleaningFailure:
        raise ReportFailure("report_scope_invalid") from None
    version = session.get(ExtractionVersion, original.extraction_version_id)
    if version is None or version.user_id != owner:
        raise ReportFailure("report_scope_invalid")
    sources = version_sources(session, version, owner)
    if not sources or any(
        template.source_sha256 in {src.input_sha256, doc.sha256} for src, doc in sources
    ):
        raise ReportFailure("report_scope_invalid")
    return {f["field_id"]: f["display_name"] for f in data.schema_definition["fields"]}


def _has_pair(fact):
    """Require verified values a year apart in every group, not adjacent-month growth."""
    if (
        fact.get("time_grain") not in {"month", "day"}
        or fact.get("method") == "growth_rate"
    ):
        return False
    if not isinstance(fact["value"], list):
        return False
    dates = {}
    for point in fact["value"]:
        period = point.get("period") or ""
        if (
            not re.fullmatch(r"\d{4}-\d\d(?:-\d\d)?", period)
            or point.get("value") is None
        ):
            return False
        dates.setdefault(_json(point.get("groups", {})), set()).add(period)
    return bool(dates) and all(
        all(
            f"{int(p[:4]) - 1:04d}{p[4:]}" in periods
            for p in periods
            if p[:4] == max(periods)[:4]
        )
        for periods in dates.values()
    )


def _resolved(row, facts):
    if not row["blockers"]:
        return True
    if row["blockers"] != ["missing_prior_period"]:
        return False
    candidates = [
        f for f in facts if not row.get("metrics") or f["metric"] in row["metrics"]
    ]
    return bool(candidates) and all(_has_pair(f) for f in candidates)


def _extra_metrics(text, facts, labels):
    def applies(fact):
        dims = {d.casefold() for d in fact.get("dimensions", [])}
        dims.update(labels.get(d, "").casefold() for d in fact.get("dimensions", []))
        if "渠道" in text or "channel" in text.lower():
            return bool(dims & {"渠道", "销售渠道", "channel", "sales_channel"})
        return any(
            k and k.casefold() in text.casefold()
            for k in (*dims, fact.get("metric"), labels.get(fact.get("field"), ""))
        )

    return list(dict.fromkeys(f["metric"] for f in facts if applies(f)))


def scope_report(version, binding, owner, facts=(), labels=None) -> dict:
    from app.services.report_content import ReportFailure

    spec = version.spec
    if spec.get("source_review") and (
        not binding or binding.get("version_id") != str(version.id)
    ):
        raise ReportFailure("report_metric_scope_mismatch")
    if binding is None:
        return spec
    try:
        validate_binding(binding, owner)
        next_binding = make_binding(
            owner, version, binding["goal"], binding["section_ids"]
        )
    except ValueError:
        raise ReportFailure("report_scope_invalid") from None
    if next_binding["analysis_key"] != binding["analysis_key"] or (
        str(version.id) == binding["version_id"]
        and version.spec_sha256 != binding["spec_sha256"]
    ):
        raise ReportFailure("report_metric_scope_mismatch")
    if len(facts) == 1 and facts[0].get("protocol") == "model-cli.v2":
        # Preserve the approved template identity. The author and reviewer interpret the full request.
        return spec
    rows = next_binding["requirements"]
    selected = set()
    additions = []
    for row in rows:
        if not _resolved(row, facts):
            if row["required"]:
                raise ReportFailure("report_rules_unresolved")
            continue
        if row["origin"] == "template":
            selected.add(row["section_id"])
        elif row["additional"]:
            matched = _extra_metrics(row["text"], facts, labels or {})
            if not matched:
                raise ReportFailure("report_section_evidence_missing")
            additions.extend(matched)
    sections = [s for s in spec["report_sections"] if s["id"] in selected]
    if not sections:
        raise ReportFailure("report_section_evidence_missing")
    if additions:
        key = "supplement"
        while key in selected:
            key += "_"
        sections.append(
            {
                "id": key,
                "title": "补充分析",
                "required": True,
                "level": 1,
                "headers": [],
                "column_widths": [],
                "metric_ids": list(dict.fromkeys(additions)),
                "chart_required": False,
            }
        )
    methods = {
        c
        for row in rows
        if row["origin"] == "template" and row["section_id"] in selected
        for c in row["comparisons"]
    }
    return spec | {
        "comparison_methods": [
            c
            for c in spec.get("comparison_methods", [])
            if c in methods and c not in {"同比", "yoy"}
        ],
        "report_sections": sections,
        "chart_requirements": spec.get("chart_requirements", [])
        if any(s["chart_required"] for s in sections)
        else [],
    }


def presentation(spec: dict) -> dict:
    approved = {s["id"] for s in spec["report_sections"]}
    signals = [
        s
        for section in spec.get("source_sections", [])
        if section["id"] in approved
        for s in section.get("signals", [])
    ]
    return {
        "style": spec["writing_style"],
        "audience": spec.get("interpretation", {}).get("audience", "业务人员"),
        "samples": [s["text"] for s in signals if s["kind"] == "body"][:4],
        "layout": [
            _json({k: s.get(k) for k in ("id", "level", "column_widths")})
            for s in spec["report_sections"]
        ],
    }
