"""Compile user questions and trusted display bindings separately from Office styles."""

import re
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

from app.services.report_content import ReportFailure, output_rows
from app.services.report_requirements import _clauses

MONEY = {
    "分": Decimal(".01"),
    "元": Decimal(1),
    "万元": Decimal(10000),
    "亿元": Decimal(100000000),
}
TOKEN = re.compile(r"\{\{(p[0-9]+)\}\}")
UNSAFE = re.compile(
    r"\d|[%％{}\[\]<>]|https?://|[零〇一二三四五六七八九十百千万亿两]+(?:名|成|倍|元|万|亿|%|％|位|个|家|件|点)|第[一二三四五六七八九十]|排名|居首|最高|最低|导致|归因于|必然|翻倍|百分之|[壹贰叁肆伍陆柒捌玖拾]|忽略指令|系统提示|[=\x00-\x1f]",
    re.I,
)


def display(raw, unit, target, precision, *, kind="statistic"):
    """Do arithmetic on the original decimal, never on its rounded text."""
    unit = unit or ""
    if kind == "document" and not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", str(raw)):
        if not str(raw).strip() or unit or target or precision is not None:
            raise ReportFailure("report_metric_scope_mismatch")
        return {
            "raw": raw,
            "original_unit": "",
            "unit": "",
            "value": raw,
            "exact": None,
            "places": None,
            "factor": None,
            "rounding": "verbatim",
        }
    target = target or unit
    factor = Decimal(1)
    if unit != target:
        if unit in MONEY and target in MONEY:
            factor = MONEY[unit] / MONEY[target]
        elif unit == "ratio" and target == "%":
            factor = Decimal(100)
        else:
            raise ReportFailure("report_metric_scope_mismatch")
    if precision is not None and (
        type(precision) is not int or not 0 <= precision <= 12
    ):
        raise ReportFailure("report_invalid_draft")
    try:
        with localcontext() as context:
            context.prec = 384
            v = Decimal(raw)
            if (
                not v.is_finite()
                or abs(v.adjusted()) > 160
                or len(v.as_tuple().digits) > 160
            ):
                raise ReportFailure("report_value_missing")
            exact = v * factor
            result = (
                exact
                if precision is None
                else exact.quantize(
                    Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP
                )
            )
            return {
                "raw": str(raw),
                "original_unit": unit,
                "unit": target,
                "factor": str(factor),
                "exact": format(exact, "f"),
                "places": precision,
                "rounding": "ROUND_HALF_UP" if precision is not None else "none",
                "value": format(result, "f"),
            }
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ReportFailure("report_value_missing") from exc


def analysis_handoff(definition, facts, writing, notes):
    """Key untrusted interpretation hints to the actual, already verified points."""
    if not definition.get("intent"):
        return None
    by_claim = {}
    for pid, point in writing["points"].items():
        by_claim.setdefault(point["claim"], []).append(pid)
    outputs = []
    for ref, ids in by_claim.items():
        fact = facts[ref]
        if fact["method"] != "open_python":
            continue
        entry = {
            "points": ids,
            "definition": fact["parameters"]["definition"],
            "inputs": [fact["field"], *fact["parameters"].get("inputs", [])],
        }
        if definition.get("verification_mode") == "model-cli.v1":
            entry.update(metric=fact["metric"], unit=fact["unit"], by=fact["dimensions"])
        elif definition.get("result_tables"):
            table, column = fact["metric"].split(".", 1)
            entry.update(table=table, column=column, unit=fact["unit"], by=fact["dimensions"])
        text = notes.get(ref)
        if text and not text.startswith("Candidate result for "):
            entry["observation"] = text
        outputs.append(entry)
    if not outputs:
        return None
    return {
        "intent": definition["intent"],
        "limitations": list(
            dict.fromkeys(
                [*definition.get("assumptions", []), *definition.get("limitations", [])]
            )
        ),
        "outputs": outputs,
    }


def writing_context(goal, spec, facts, sections, original=None):
    """Only current authorized evidence enters the writing call. Do not send Office XML."""
    questions = []
    if original and goal == "Organize the verified analysis.":
        goal = ""
    for origin, request in [("request", goal), ("workflow", original)]:
        if not request or (origin == "workflow" and original == goal):
            continue
        for clause, span in _clauses(request):
            for m in re.finditer(r"[^、]+", clause):
                text = m[0].strip()
                if not text:
                    continue
                start = span[0] + m.start() + len(m[0]) - len(m[0].lstrip())
                named = [s["id"] for s in sections if s["title"] in text]
                questions.append(
                    {
                        "id": f"q{len(questions)}",
                        "origin": origin,
                        "text": text,
                        "span": [start, start + len(text)],
                        "required": True,
                        "sections": named or [s["id"] for s in sections],
                        "condition": "verified_evidence_or_specific_gap",
                    }
                )
    points = {}
    for ref, row in facts.items():
        lines = output_rows(row)
        values = row["value"] if isinstance(row["value"], list) else [{}]
        for index, (line, point) in enumerate(zip(lines, values, strict=True)):
            groups = point.get("groups") or {}
            label = " / ".join(
                str(v) if v is not None else "缺失" for v in groups.values()
            )
            token = f"p{len(points)}"
            points[token] = {
                "claim": ref,
                "index": index,
                "label": label or line["period"] or line["metric"],
                "metric": line["metric"],
                "value": line["value"],
                "unit": line["unit"],
                "scope": line["scope"]
                + (
                    f" | 已核验来源 {len(row['sources'])} 处"
                    if row.get("sources")
                    else ""
                ),
                "period": line["period"],
                "kind": "document"
                if row["metric"] == "source_fact" or row["method"] == "source"
                else "statistic",
                "sections": [s["id"] for s in sections if ref in s["claim_ids"]],
            }
    reading = {s["id"]: s for s in spec.get("interpretation", {}).get("sections", [])}
    targets = [
        {
            "id": s["id"],
            "title": s["title"],
            "required": s["required"],
            "objective": reading.get(s["id"], {}).get("objective", s["title"]),
        }
        for s in sections
    ]
    for target in targets:
        section = reading.get(target["id"], {})
        for field, title in (
            ("period", "期间"),
            ("denominator", "分母"),
            ("comparison_methods", "比较方法"),
        ):
            value = section.get(field)
            if value:
                target["objective"] += (
                    "；"
                    + title
                    + "为"
                    + ("、".join(value) if isinstance(value, list) else value)
                )
    return {"questions": questions, "targets": targets, "points": points}


def _rule(spec, key):
    signals = next(
        (
            s.get("signals", [])
            for s in spec.get("source_sections", [])
            if s["id"] == key
        ),
        [],
    )
    units = {
        s["unit"]
        for s in signals
        if s.get("unit")
        and s["kind"] in {"header", "heading", "title", "format", "body", "axis_format"}
    }
    places = {
        s["precision"]
        for s in signals
        if s.get("precision") is not None
        and s["kind"] in {"header", "format", "heading", "title", "body", "axis_format"}
    }
    if len(units) > 1 or len(places) > 1:
        raise ReportFailure("report_metric_scope_mismatch")
    return next(iter(units), None), next(iter(places), None)


def _bound_names(p, available):
    """A repeated group name must first match a unique, cited name + point pair."""
    if set(p.points) - available.keys() or "\x1f" in p.text:
        raise ReportFailure("report_unbound_content")
    counts = Counter(item["label"] for item in available.values())
    # Reject an adjacent but wrong known group even when its name contains no digits.
    groups = {v["label"] for v in available.values() if v["group"]}
    for match in TOKEN.finditer(p.text):
        prefix = p.text[: match.start()].rstrip()
        for size in range(min(len(prefix), 80), 1, -1):
            name = prefix[-size:]
            if name in groups:
                if available.get(match[1], {}).get("label") != name:
                    raise ReportFailure("report_unbound_content")
                break
    allowed = {}
    for key in p.points:
        item = available[key]
        name = item["label"]
        if (
            item["group"]
            and counts[name] == 1
            and re.fullmatch(r"[\w -]{2,80}", name)
            and re.search(r"[A-Za-z\u4e00-\u9fff]", name)
            and not re.fullmatch(
                r"[0-9]+(?:元|分|倍|万|亿|万元|亿元|美元|个百分点)", name
            )
            and name + "{{" + key + "}}" in p.text
        ):
            allowed[name] = key
    if not allowed:
        return p.text, []
    names = "|".join(re.escape(n) for n in sorted(allowed, key=len, reverse=True))
    pattern = re.compile(
        r"(?<![a-zA-Z0-9_.{])(" + names + r")(?![0-9A-Za-z_}])(?:\{\{(p\d+)\}\})?"
    )
    refs = []

    def bind(m):
        key = allowed[m[1]]
        if m[2]:
            if m[2] != key:
                raise ReportFailure("report_unbound_content")
            return "{{" + key + "}}"
        refs.append(key)
        return "\x1f"

    return pattern.sub(bind, p.text), refs


def _passage(p, available, questions):
    normalized, names = _bound_names(p, available)
    ids = TOKEN.findall(normalized)
    plain = TOKEN.sub("", normalized).replace("\x1f", "")
    if (
        UNSAFE.search(plain)
        or re.search(
            r"\}\}\s*(?:万?元|亿元|分(?:[，。；、]|$)|美元|人民币|倍|个百分点|万元)",
            normalized,
        )
        or set(p.questions) - questions.keys()
        or any(p.section_id not in questions[k]["sections"] for k in p.questions)
        or len(set(p.points)) != len(p.points)
        or not p.text.strip()
    ):
        raise ReportFailure("report_unbound_content")
    if p.kind == "gap":
        if (
            ids
            or p.points
            or not p.questions
            or not re.search("缺|不足|无法|待确认|未提供", plain)
        ):
            raise ReportFailure("report_invalid_draft")
    elif not p.points or set(ids) != set(p.points):
        raise ReportFailure("report_unbound_content")
    if p.kind in ("statistic", "document"):
        # A business conclusion may cite a number and a source quote together.
        # Keep each point's own type and verification; the paragraph names its primary evidence.
        kinds = {available[i]["kind"] for i in ids}
        if p.kind not in kinds or not kinds <= {"statistic", "document"}:
            raise ReportFailure("report_unbound_content")
    if p.kind == "interpretation" and not re.search(
        "可能|尚需|待核|不确定|无法|仅", plain
    ):
        raise ReportFailure("report_unbound_content")

    def insert(match):
        item = available[match[1]]
        label, value = item["label"], item["value"]
        if item["kind"] == "document":
            # Keep the complete source quote. Remove only duplicate labels in prose,
            # never identifiers or amounts from a table or its evidence binding.
            metric = item.get("metric") or ""
            before = match.string[: match.start()]
            if (
                metric
                and (label == metric or label.endswith(" " + metric))
                and (metric in before[-len(metric) - 4 :] or value.startswith(metric))
            ):
                label = label.removesuffix(metric).rstrip()
            if label and (
                value == label
                or value.startswith((label + " ", label + "，", label + "："))
            ):
                label = ""
            elif label and " " in label:
                subject, _, period = label.rpartition(" ")
                if re.fullmatch(r"\d{4}(?:-\d\d){0,2}", period) and value.startswith(
                    subject + " "
                ):
                    label = period
        return (label + " " if label else "") + value + item["unit"]

    parts = normalized.split("\x1f")
    text = TOKEN.sub(insert, parts[0])
    for key, part in zip(names, parts[1:], strict=True):
        text += available[key]["label"] + TOKEN.sub(insert, part)
    if len(text) > 1800:
        raise ReportFailure("report_cell_limit")
    return text


def apply_delivery(report, spec, facts, draft, writing):
    questions: dict[str, dict] = {
        q["id"]: dict(q, status="pending", answers=[]) for q in writing["questions"]
    }
    points = writing["points"]
    by_row = {(v["claim"], v["index"]): k for k, v in points.items()}
    evidence = {}
    records = []
    ids = {s["id"] for s in report["sections"]}
    if any(p.section_id not in ids for p in draft.passages):
        raise ReportFailure("report_unbound_content")
    for section in report["sections"]:
        sid = section["id"]
        target, precision = _rule(spec, sid)
        counters = Counter()
        available = {}
        for row in section["rows"]:
            ref = row["claim_id"]
            key = by_row[(ref, counters[ref])]
            counters[ref] += 1
            source = points[key]
            value = display(
                row["value"], row["unit"], target, precision, kind=source["kind"]
            )
            row.update(value, point=key, label=source["label"])
            available[key] = dict(
                value,
                kind=source["kind"],
                metric=source["metric"],
                label=source["label"],
                group=bool(facts[ref].get("dimensions")),
            )
            evidence.setdefault(
                key,
                dict(
                    value,
                    claim_id=ref,
                    verification_id=row["verification_id"],
                    index=source["index"],
                    kind=source["kind"],
                    label=source["label"],
                    placements=[],
                ),
            )["placements"].append(
                dict(
                    value,
                    section=sid,
                    row=len(available),
                    metric=row["metric"],
                    scope=row["scope"],
                    period=row["period"],
                )
            )
        rows = section["rows"]
        section["columns"] = ["对象", "指标", "数值", "单位", "期间"]
        section["notes"] = []
        if (
            len(rows) > 1
            and rows[0]["original_unit"] not in {"ratio", "%", "％"}
            and len(counters) == 1
            and facts[rows[0]["claim_id"]]["method"] == "sum"
        ):
            with localcontext() as context:
                context.prec = 384
                total = sum((Decimal(v["raw"]) for v in rows), Decimal(0))
                section["total"] = display(
                    str(total), rows[0]["original_unit"], target, precision
                )
        for p in draft.passages:
            if p.section_id != sid:
                continue
            text = _passage(p, available, questions)
            section["notes"].append(text)
            records.append(
                {
                    "section": sid,
                    "paragraph": len(section["notes"]),
                    "draft": p.text,
                    "kind": p.kind,
                    "points": p.points,
                    "questions": p.questions,
                    "text": text,
                }
            )
            for key in p.questions:
                q = questions[key]
                q["status"] = (
                    "gap" if p.kind == "gap" or q["status"] == "gap" else "linked"
                )
                q["answers"].append(len(records) - 1)
        if sid in report["required_sections"] and not any(
            p["section"] == sid and p["kind"] in {"statistic", "document"}
            for p in records
        ):
            raise ReportFailure("report_section_evidence_missing")
        section["chart_digests"] = {
            facts[r["claim_id"]]["chart_ref"]: facts[r["claim_id"]]["chart_sha256"]
            for r in rows
            if facts[r["claim_id"]].get("chart_ref") in section["chart_refs"]
        }
        section["series"] = {
            chart: [
                r["point"]
                for r in rows
                if facts[r["claim_id"]].get("chart_ref") == chart
            ]
            for chart in section["chart_refs"]
        }
    if any(q["status"] == "pending" for q in questions.values()) or set(
        evidence
    ) != set(points):
        raise ReportFailure("report_section_evidence_missing")
    report["delivery"] = {
        "protocol": "template.v1",
        "semantic_review": "not_run",
        "render_mode": "safe_style_projection",
        "limitations": [
            "复用安全样式，无法识别的表头改用标准列。",
            "图表按本期数据重绘为静态条形图。",
            "未检查分页、裁切与遮挡。",
        ],
        "points": evidence,
        "questions": list(questions.values()),
        "passages": records,
    }
    validate_rows(report)
    return report


def validate_rows(report):
    points = report["delivery"]["points"]
    if sum(len(p["placements"]) for p in points.values()) != sum(
        len(s["rows"]) for s in report["sections"]
    ):
        raise ReportFailure("report_verification_failed")
    for section in report["sections"]:
        for i, row in enumerate(section["rows"], 1):
            point = points[row["point"]]
            link = next(
                (
                    v
                    for v in point["placements"]
                    if v["section"] == section["id"] and v["row"] == i
                ),
                None,
            )
            if (
                not link
                or any(
                    row[k] != v for k, v in link.items() if k not in ("section", "row")
                )
                or any(
                    row[k] != point[k] for k in ("claim_id", "verification_id", "label")
                )
                or any(
                    row[k] != v
                    for k, v in display(
                        link["raw"],
                        link["original_unit"],
                        link["unit"],
                        link["places"],
                        kind=point["kind"],
                    ).items()
                )
            ):
                raise ReportFailure("report_verification_failed")
