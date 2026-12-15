"""Compile untrusted P1 proposals against the authorized parser output, not the prompt."""

import json
import re
from collections import defaultdict
from decimal import Decimal, localcontext
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid5

from app.schemas.workflow_documents import ExtractionSchema
from app.services.document_evidence import EvidenceError, table_records

NUMERIC = {"integer", "decimal", "number"}
HEADER = re.compile(r"(.+?)\s*[（(【\[]([^()（）【】\[\]]{1,32})[）)】\]]")
SENTENCE = re.compile(r"[^。；;\n！？]+")
DECLARATION = re.compile(
    r"(?:(已批准|已驳回|驳回|待审批|未审批|审批不明|草案)[：:]\s*)?"
    r"(?:版本([\w.-]{1,32})[：:]\s*)?"
    r"(本期|上期|本月|上月|\d{4}-(?:0[1-9]|1[0-2]))\s*"
    r"([^的。\n]{1,48})的(.{1,100}?)按([A-Za-z\u4e00-\u9fff%％]{1,16})统计"
    r"(?:[（(](已批准|已驳回|驳回|待审批|未审批|审批不明|草案)[）)])?"
)


def _json(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(value):
    return sha256(_json(value).encode()).hexdigest()


def _name(text):
    return text.strip().casefold()


def _aliases(field):
    return {_name(x) for x in [field.field_id, field.display_name, *field.aliases]}


def _pages(text):
    start = 0
    while start < len(text):
        piece = text[start : start + 2048].encode()[:2048].decode(errors="ignore")
        if start + len(piece) < len(text):
            split = max(piece.rfind(c) for c in "。；;\n！？")
            if split >= 0:
                piece = piece[: split + 1]
        yield start, piece
        start += len(piece)


def report_scope(scope, requirements, definitions, schema):
    """Confirmed input definitions can make a field mandatory. Display labels are not evidence."""
    numeric = {f.field_id for f in schema.fields if f.data_type in NUMERIC}
    units = set(scope["required_units"])
    metrics = set()
    for row in requirements:
        if not row.get("required"):
            continue
        for metric in row.get("metrics", []):
            rule = definitions.get(metric, {})
            refs = {v for v in (rule.get("field"), rule.get("other_field")) if v}
            metrics.update(refs)
            if rule.get("method") not in {
                "count",
                "count_distinct",
                "distinct_count",
            } and (
                rule.get("unit")
                or row.get("comparisons")
                or any(s.get("unit") for s in row.get("display", []))
            ):
                units.update(refs & numeric)
    return scope | {"required_units": sorted(units), "metric_fields": sorted(metrics)}


SCOPE_TERMS = (
    "完整",
    "全部",
    "仅含",
    "仅包含",
    "有效期",
    "范围",
    "不含",
    "不完整",
    "缺失",
    "剔除",
)


def catalog_for(
    documents, schema, scope, digests, goal, requirements, *, filenames=None
):
    """The caller supplies owner-checked documents, not paths or user-provided hashes."""
    fields = {f.field_id: f for f in schema.fields}
    headers = []
    fragments = []
    gaps = set()
    packet = {
        "goal": goal,
        "schema": schema.model_dump(mode="json"),
        "tables": headers,
        "fragments": fragments,
        "source_scope": {k: v for k, v in scope.items() if k != "metric_fields"},
        "report_requirements": requirements,
    }
    catalog = {
        "documents": {},
        "tables": {},
        "schema": schema,
        "fragments": fragments,
        "scope": scope,
        "hashes": digests,
        "filenames": {
            k: v
            for k, v in (filenames or {}).items()
            if k in digests and v and not re.search(r"[\\/:\x00-\x1f]", v)
        },
        "gaps": gaps,
        "requirements": requirements,
    }
    labels = set().union(*(_aliases(f) for f in fields.values()))
    if not set(scope["identity_fields"] + scope["required_units"]) <= fields.keys():
        raise EvidenceError("schema_mismatch")

    def add(document, location, text):
        if not text.strip() or "unread_fragments" in gaps:
            return
        loc = location.model_dump(mode="json", exclude_none=True)
        for start, piece in _pages(text):
            if len(fragments) >= 96:
                gaps.add("unread_fragments")
                break
            fragments.append(
                {
                    "document_id": str(document.document_id),
                    "logical_record_id": str(uuid5(document.document_id, _json(loc))),
                    "source_location": loc,
                    "text": piece,
                    "offset": start,
                }
            )

    for doc in sorted(documents, key=lambda d: d.document_id.hex):
        src = str(doc.document_id)
        if src in catalog["documents"] or not re.fullmatch(
            r"[a-f0-9]{64}", digests.get(src, "")
        ):
            raise EvidenceError("source_unavailable")
        catalog["documents"][src] = doc
        if doc.parse_status != "ok":
            gaps.add("unread_source:" + src)
            continue
        for t in sorted(doc.tables, key=lambda t: t.table_id):
            h = (
                [
                    {"text": str(c.value), "column": c.location.column}
                    for c in t.rows[0].cells
                    if c.value is not None and c.location.column
                ]
                if t.rows and t.header
                else []
            )
            if not h or not any(
                _name(m[1] if (m := HEADER.fullmatch(c["text"])) else c["text"])
                in labels
                for c in h
            ):
                # A note-only sheet may contain declarations; never send unknown datasets.
                if (
                    not t.rows
                    or len(t.rows) > 24
                    or any(len(row.cells) > 4 for row in t.rows)
                ):
                    gaps.add("unmapped_table:" + t.table_id)
                    continue
                notes = 0
                for row in t.rows:
                    for cell in row.cells:
                        if (
                            cell.data_type in {"string", "text"}
                            and isinstance(cell.value, str)
                            and "统计" in cell.value
                        ):
                            add(doc, cell.location, cell.value)
                            notes += 1
                if not notes:
                    gaps.add("unmapped_table:" + t.table_id)
                continue
            ref = (src, t.table_id)
            if (
                ref in catalog["tables"]
                or len(headers) >= 80
                or len(h) > 100
                or any(len(x["text"]) > 255 for x in h)
            ):
                gaps.add("catalog_limit")
                continue
            if not scope["identity_fields"] or len(h) * len(t.rows) <= 20000:
                by_column = defaultdict(list)
                for row in t.rows[1:]:
                    for cell in row.cells:
                        if cell.value is not None and str(cell.value).strip():
                            by_column[cell.location.column].append(str(cell.value))
                for header in h:
                    observed = by_column[header["column"]]
                    header.update(
                        rows=len(t.rows) - 1,
                        distinct=len(set(observed)),
                        missing=len(t.rows) - 1 - len(observed),
                    )
            catalog["tables"][ref] = t
            entry = {"document_id": src, "table_id": t.table_id, "headers": h}
            if filename := catalog["filenames"].get(src):
                entry["source_name"] = filename
            if sheet := getattr(t.rows[0].cells[0].location, "sheet", None):
                entry["sheet"] = sheet
            headers.append(entry)
        for section in doc.sections:
            folded = section.text.casefold()
            if any(term in folded for term in labels) or any(
                term in folded
                for term in ("审批", "批准", "生效", "统计", "单位", *SCOPE_TERMS)
            ):
                add(doc, section.location, section.text)
        if not doc.sections and not doc.tables:
            gaps.add("unread_source:" + src)
    # Keep headers before optional pages. Exceeding a cap is never a successful partial read.
    while fragments and len(_json(packet).encode()) > 52000:
        gaps.add("unread_fragments")
        fragments.pop()
    if len(_json(packet).encode()) > 52000:
        gaps.add("catalog_limit")
    if not headers:
        gaps.add("missing_detail")
    if set(digests) != set(catalog["documents"]):
        raise EvidenceError("source_unavailable")
    return catalog, packet


def _ref(item):
    return str(item["document_id"]), item["table_id"]


def _proof(cat, src, location, field, unit, quote, **details):
    proof = {
        "document_id": src,
        "sha256": cat["hashes"][src],
        "location": location,
        "field_id": field,
        "quote": quote,
        "unit": unit,
        **details,
    }
    return proof | {"id": digest(proof)}


def _units(cat, binding, headers, blockers, mapping):
    scope = cat["scope"]
    fields = {f.field_id: f for f in cat["schema"].fields}
    proposals = {
        (u["fragment"], u["field_id"], u["unit"], u["quote"])
        for u in binding.get("units", [])
    }
    if sorted(binding.get("read_indices", [])) != list(range(len(cat["fragments"]))):
        blockers.add("unread_fragments")
    for i, fragment in enumerate(cat["fragments"]):
        for part in SENTENCE.finditer(fragment["text"]):
            quote = part[0].strip()
            match = DECLARATION.fullmatch(quote)
            if not match:
                if (
                    "按" in quote
                    and "统计" in quote
                    and any(f.display_name in quote for f in fields.values())
                ):
                    blockers.add("ambiguous_unit_declaration")
                continue
            prefix, version, period, subject, label, unit, suffix = match.groups()
            matches = [k for k, f in fields.items() if _name(label) in _aliases(f)]
            if len(matches) != 1:
                continue
            field = matches[0]
            key = (i, field, unit, quote)
            status = prefix or suffix or "stated"
            applicable = subject.strip() == scope["subject"] and period in {
                "本期",
                scope["period"],
            }
            approval = status in {"已批准", "stated"} and not (
                prefix and suffix and prefix != suffix
            )
            current = version == scope.get("version")
            if applicable and status not in {"驳回", "已驳回"}:
                if not approval or (version is not None and not scope.get("version")):
                    blockers.add("ambiguous_approval:" + field)
                if scope.get("version") and version is None:
                    blockers.add("unversioned_unit:" + field)
                if key not in proposals:
                    blockers.add("unread_declaration:" + field)
            proposed = key in proposals
            proposals.discard(key)
            headers[field].append(
                _proof(
                    cat,
                    fragment["document_id"],
                    fragment["source_location"],
                    field,
                    unit,
                    quote,
                    origin="document",
                    offset=fragment["offset"]
                    + part.start()
                    + len(part[0])
                    - len(part[0].lstrip()),
                    subject=subject.strip(),
                    period=period,
                    approval=status,
                    version=version,
                    eligible=applicable and current and approval and proposed,
                )
            )
    if proposals:
        blockers.add("unit_quote_mismatch")
    result = {}
    for key, field in fields.items():
        proofs = headers[key]
        values = {p["unit"] for p in proofs if p["eligible"]}
        header_values = {p["unit"] for p in proofs if p["origin"] == "header"}
        covered_by_document = any(
            p["eligible"] and p["origin"] == "document" and p["unit"] in header_values
            for p in proofs
        )
        mapped_count = sum(m["field_id"] == key for m in mapping)
        label_count = sum(p["origin"] == "header" for p in proofs)
        if len(header_values) > 1 or (
            header_values and mapped_count > label_count and not covered_by_document
        ):
            blockers.add("incompatible_source_units:" + key)
            values = set()
        declared = field.unit
        conflict = len(values) > 1 or bool(
            values and declared and declared not in values
        )
        unit = next(iter(values)) if len(values) == 1 and not conflict else None
        if conflict:
            blockers.add("conflicting_unit:" + key)
        elif unit is None and (declared or key in scope["required_units"]):
            blockers.add("missing_unit:" + key)
        result[key] = {"unit": unit, "evidence": proofs, "decision": None}
    return result


def _key(row, fields):
    return tuple(row["values"].get(k) for k in fields)


def _map(cat, proposals, blockers, header_units):
    schema = cat["schema"]
    fields = {f.field_id: f for f in schema.fields}
    # A proposed target unit is a requirement, not evidence. Keep raw extraction units separate.
    raw_schema = ExtractionSchema(
        fields=[f.model_copy(update={"unit": None}) for f in fields.values()]
    )
    mapping = []
    tables = {}
    count = 0
    for item in proposals.get("table_mappings", []):
        ref = _ref(item)
        if ref not in cat["tables"] or ref in tables:
            blockers.add("unavailable_table")
            continue
        table = cat["tables"][ref]
        src, tid = ref
        columns = {int(k): v for k, v in item["columns"].items()}
        labels = {c.location.column: c for c in table.rows[0].cells}
        if not columns or len(set(columns.values())) != len(columns):
            blockers.add("ambiguous_mapping")
            continue
        for col, cell in labels.items():
            text = str(cell.value).strip()
            match = HEADER.fullmatch(text)
            label = _name(match[1] if match else text)
            matches = [k for k, f in fields.items() if label in _aliases(f)]
            if len(matches) > 1:
                blockers.add("ambiguous_mapping")
            elif matches and col not in columns:
                blockers.add("unmapped_column:" + matches[0])
        for col, field in columns.items():
            cell = labels.get(col)
            if not cell or field not in fields:
                blockers.add("unmapped_column")
                continue
            text = str(cell.value).strip()
            match = HEADER.fullmatch(text)
            if _name(match[1] if match else text) not in _aliases(fields[field]):
                blockers.add("unproven_mapping:" + field)
            loc = cell.location.model_dump(mode="json", exclude_none=True)
            if match:
                header_units[field].append(
                    _proof(
                        cat,
                        src,
                        loc,
                        field,
                        match[2],
                        text,
                        origin="header",
                        eligible=True,
                    )
                )
            mapping.append(
                {
                    "document_id": src,
                    "sha256": cat["hashes"][src],
                    "table_id": tid,
                    "location": loc,
                    "header": text,
                    "field_id": field,
                }
            )
        count += (len(table.rows) - 1) * len(columns)
        if (
            count > 20000
            or not set(columns.values()) <= fields.keys()
            or not set(columns) <= labels.keys()
        ):
            blockers.add("mapping_or_record_limit")
            continue
        records = table_records(
            cat["documents"][src],
            tid,
            columns,
            raw_schema,
            header_row=table.rows[0].row,
        )
        rows = {}
        for record in records:
            if record.review_status != "proposed":
                blockers.add("invalid_value:" + record.field_id)
            row = rows.setdefault(
                record.logical_record_id,
                {"id": str(record.logical_record_id), "values": {}, "records": []},
            )
            row["values"][record.field_id] = record.normalized_value
            row["records"].append(record)
        tables[ref] = (set(columns.values()), list(rows.values()))
        if not rows:
            blockers.add("empty_table")
    if tables.keys() != cat["tables"].keys():
        blockers.add("incomplete_mapping")
    return mapping, tables


def _sum(rows, field):
    return sum((Decimal(r["values"][field]) for r in rows), Decimal(0))


def _totals(rows, fields):
    return {k: str(_sum(rows, k)) for k in fields}


def _group(rows, keys, blockers):
    groups = defaultdict(list)
    for row in rows:
        key = _key(row, keys)
        if not keys or any(v is None or not str(v).strip() for v in key):
            blockers.add("missing_key")
        groups[key].append(row)
    return groups


def _reduce_rows(rows, field, rule, period, blockers):
    if not rows:
        return None
    method = rule["method"]
    if method == "latest":
        order = rule["order_by"]
        dates = [r["values"][order] for r in rows]
        if any(
            not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or day[:7] > period
            for day in dates
        ):
            blockers.add("outside_period:" + field)
            return None
        last = max(dates)
        if dates.count(last) != 1:
            blockers.add("ambiguous_latest:" + field)
            return None
        return rows[dates.index(last)]["values"][field]
    if method == "sum":
        return str(_sum(rows, field))
    values = [Decimal(r["values"][field]) for r in rows]
    return str({"min": min, "max": max}[method](values))


def _relations(tables, roles, scope, fields, blockers):
    detail = []
    primary = set()
    auxiliary = defaultdict(list)
    declared = set()
    policies = {}
    for item in roles:
        ref = _ref(item)
        if ref not in tables or ref in declared:
            blockers.add("invalid_relation")
            continue
        declared.add(ref)
        cols, rows = tables[ref]
        keys = item["keys"]
        on = item["on"]
        if (
            not keys
            or len(set(keys)) != len(keys)
            or len(set(on)) != len(on)
            or not set(keys + on) <= cols
        ):
            blockers.add("invalid_key")
            continue
        if item["role"] == "detail":
            if (
                item.get("reducers")
                or item.get("include_fields") is not None
                or item.get("unmatched", "reject") != "reject"
                or keys != scope["identity_fields"]
                or on
                or (primary and primary != cols)
            ):
                blockers.add("detail_grain")
            primary = cols
            detail.extend(rows)
        elif item["role"] == "related" and on:
            group = (tuple(on), tuple(keys), tuple(sorted(cols)))
            policy = (
                item.get("reducers", {}),
                item.get("unmatched", "reject"),
                item.get("include_fields"),
            )
            if policies.setdefault(group, policy) != policy:
                blockers.add("conflicting_join_policy")
            auxiliary[group].extend(rows)
        else:
            blockers.add("invalid_relation")
    if tables.keys() != declared or not detail:
        blockers.add("missing_detail")
    if any(
        len(rows) > 1
        for rows in _group(detail, scope["identity_fields"], blockers).values()
    ):
        blockers.add("duplicate_detail")
    if any(f.required and k not in primary for k, f in fields.items()):
        blockers.add("required_column")
    if any(
        row["values"].get(k) is None
        for row in detail
        for k in primary
        if fields[k].required
    ):
        blockers.add("required_value_missing")
    amounts = sorted(
        k
        for k in primary
        if fields[k].data_type in NUMERIC
        and k not in scope["identity_fields"]
        and k in scope.get("additive_fields", [])
    )
    views: dict[str, dict[str, Any]] = {}
    reports = []
    extra = set()
    used = set(primary)
    for idx, ((on, keys, cols), right) in enumerate(sorted(auxiliary.items()), 1):
        rules, join, selected = policies[(on, keys, cols)]
        available = set(cols) - set(on) - set(keys)
        # A match indicator is a different question from aggregating every
        # numeric column on the right. Never infer either intent from the data.
        presence = selected == [] and join == "retain_left"
        if selected is not None:
            required = set(scope.get("metric_fields", [])) | set(
                scope.get("required_units", [])
            )
            if (
                not isinstance(selected, list)
                or not all(isinstance(k, str) for k in selected)
                or len(selected) != len(set(selected))
                or not set(selected) <= available
                or (available - set(selected)) & required
                or (not selected and not presence)
            ):
                blockers.add("invalid_projection")
                continue
        measures = sorted(available if selected is None else selected)
        if (
            join not in {"reject", "retain_left"}
            or not isinstance(rules, dict)
            or any(
                name not in measures
                or fields[name].data_type not in NUMERIC
                or not isinstance(rule, dict)
                or rule.get("method") not in {"sum", "min", "max", "latest"}
                or (
                    rule["method"] == "latest"
                    and (
                        set(rule) != {"method", "order_by"}
                        or rule.get("order_by") not in measures
                        or fields[rule["order_by"]].data_type != "date"
                    )
                )
                or (rule["method"] != "latest" and set(rule) != {"method"})
                or (
                    name in scope.get("additive_fields", []) and rule["method"] != "sum"
                )
                for name, rule in rules.items()
            )
        ):
            blockers.add("invalid_reducer")
            continue
        retain = join == "retain_left"
        if (
            not set(on) <= primary
            or set(cols) & primary != set(on)
            or (not measures and not presence)
            or used.intersection(measures)
        ):
            blockers.add("ambiguous_join")
            continue
        used.update(measures)
        left_groups = _group(detail, on, blockers)
        right_groups = _group(right, on, blockers)
        right_ids = _group(right, keys, blockers)
        duplicates = len(right) - len(right_ids)
        if duplicates:
            blockers.add("duplicate_related_key")
        common = left_groups.keys() & right_groups.keys()
        missing_left = len(left_groups) - len(common)
        missing_right = len(right_groups) - len(common)
        if (missing_left and not retain) or missing_right or not common:
            blockers.add("incomplete_join")
        fanout = sum(
            len(left_groups[key]) * (len(right_groups[key]) - 1) for key in common
        )
        metrics = [k for k in measures if fields[k].data_type in NUMERIC]
        additive = set(scope.get("additive_fields", [])) | set(rules)
        if (
            any(len(group) > 1 for group in right_groups.values())
            and set(metrics) - additive
        ):
            blockers.update(
                "aggregation_unconfirmed:" + k for k in set(metrics) - additive
            )
            continue
        order_fields = {
            r["order_by"] for r in rules.values() if r["method"] == "latest"
        }
        attrs = sorted(set(measures) - set(metrics) - order_fields)
        if retain and (attrs or (not metrics and not presence)):
            blockers.add("ambiguous_unmatched")
        selected_keys = left_groups.keys() if retain else common
        if attrs and any(len(g) > 1 for g in right_groups.values()):
            blockers.add("ambiguous_dimension")
        if (
            len(metrics) + len(amounts) + int(retain) > 128
            or len(on) > 16
            or len(selected_keys) > 10000
        ):
            blockers.add("view_limit")
            continue
        if any(
            r["values"].get(k) is None
            for dataset, names in [(detail, amounts), (right, measures)]
            for r in dataset
            for k in names
        ):
            blockers.add("missing_measure")
            continue
        name = f"grain_{idx}"
        aliases = {k: f"{name}_{k}" for k in amounts}
        flag = f"{name}_matched" if retain else None
        if flag and (flag in fields or flag in aliases.values()):
            blockers.add("ambiguous_measure")
            continue
        if set(aliases.values()) & fields.keys() or any(
            len(v) > 63 for v in aliases.values()
        ):
            blockers.add("ambiguous_measure")
            continue
        before = _totals(detail, amounts)
        after = {k: Decimal(0) for k in amounts}
        rows = []
        for key in sorted(selected_keys, key=_json):
            lhs, rhs = left_groups[key], right_groups.get(key, [])
            values = dict(zip(on, key, strict=True))
            if flag:
                values[flag] = "1" if rhs else "0"
            for metric in metrics:
                values[metric] = _reduce_rows(
                    rhs,
                    metric,
                    rules.get(metric, {"method": "sum"}),
                    scope["period"],
                    blockers,
                )
            for field in amounts:
                subtotal = _sum(lhs, field)
                values[aliases[field]] = str(subtotal)
                after[field] += subtotal
            rows.append(
                {"values": values, "contributors": sorted(r["id"] for r in lhs + rhs)}
            )
            if len(rhs) == 1:
                for parent in lhs:
                    for rec in rhs[0]["records"]:
                        if rec.field_id in attrs:
                            parent["records"].append(
                                rec.model_copy(
                                    update={
                                        "logical_record_id": UUID(parent["id"]),
                                        "record_order": parent["records"][
                                            0
                                        ].record_order,
                                        "id": uuid5(UUID(parent["id"]), str(rec.id)),
                                    }
                                )
                            )
        after = {k: str(v) for k, v in after.items()}
        if before != after:
            blockers.add("total_changed")
        extra.update(attrs)
        # The ordering field is consumed by latest(), not projected into the view.
        # Preserve the observed interval as evidence; this does not prove completeness.
        ordering = {}
        for field in sorted(order_fields):
            dates = [row["values"][field] for row in right]
            if dates and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for d in dates):
                ordering[field] = {
                    "first": min(dates),
                    "last": max(dates),
                    "observations": len(dates),
                }
        reports.append(
            {
                "view": name,
                **({"ordering": ordering} if ordering else {}),
                "on": list(on),
                "key": list(keys),
                "left_rows": len(detail),
                "right_rows": len(right),
                "requires_confirmation": bool(rules or retain or selected is not None),
                **({"include_fields": selected} if selected is not None else {}),
                "unmatched": join,
                "reducers": rules,
                "measures": metrics,
                "matched_field": flag,
                "matched_keys": len(common),
                "left_keys": len(left_groups),
                "right_keys": len(right_groups),
                "unique": not duplicates,
                "duplicates": duplicates,
                "orphan_left": missing_left,
                "orphan_right": missing_right,
                "coverage": len(common) / max(1, len(left_groups)),
                "fanout": fanout,
                "joined_rows": len(rows),
                "before": before,
                "after": after,
                "aggregation": "by_field"
                if rules
                else "sum"
                if metrics and any(len(group) > 1 for group in right_groups.values())
                else "lookup",
            }
        )
        if metrics or presence:
            views[name] = {
                "dimensions": list(on),
                "measures": metrics + list(aliases.values()) + ([flag] if flag else []),
                "matched_field": flag,
                "aliases": aliases,
                "grain": " × ".join(on),
                "rows": rows,
            }
        if (
            sum(len(v["rows"]) for v in views.values()) > 20000
            or len(primary | extra) + sum(len(v["measures"]) for v in views.values())
            > 128
        ):
            blockers.add("view_limit")
            return [], [], [], {}
    return (
        [rec for row in detail for rec in row["records"]],
        sorted(primary | extra),
        reports,
        views,
    )


def _scope_evidence(catalog, binding):
    # Quote the parser's exact text, never the proposal. A source assertion is
    # not a verified completeness guarantee, even after a mapping is confirmed.
    read = set(binding.get("read_indices", []))
    for i, fragment in enumerate(catalog["fragments"]):
        if i not in read:
            continue
        for part in SENTENCE.finditer(fragment["text"]):
            if not any(term in part[0] for term in SCOPE_TERMS):
                continue
            src = fragment["document_id"]
            item = {
                "document_id": src,
                "sha256": catalog["hashes"][src],
                "location": fragment["source_location"],
                "offset": fragment.get("offset", 0) + part.start(),
                "quote": part[0],
                "kind": "source_statement",
            }
            yield item | {"id": digest(item)}


def bind_sources(requirements, catalog, proposals):
    """The model suggests columns and grains. Recompute everything from source locations."""
    binding = proposals.get("binding") or {}
    blockers = set(catalog["gaps"])
    fields = {f.field_id: f for f in catalog["schema"].fields}
    headers = defaultdict(list)
    mapping, tables = _map(catalog, proposals, blockers, headers)
    mapped = {item["field_id"] for item in mapping}
    scope = dict(catalog["scope"])
    if not scope["identity_fields"]:
        proposed = {
            tuple(t["keys"]) for t in binding.get("tables", []) if t["role"] == "detail"
        }
        if len(proposed) != 1 or not 1 <= len(next(iter(proposed))) <= 16:
            blockers.add("identity_unresolved")
        else:
            scope.update(
                identity_fields=list(next(iter(proposed))), identity_proposed=True
            )
    for field in (
        set(scope.get("metric_fields", [])) | set(scope["required_units"])
    ) - mapped:
        blockers.add("unmapped_metric:" + field)
    units = _units(catalog, binding, headers, blockers, mapping)
    if any(b.startswith("incompatible_source_units:") for b in blockers):
        tables = {}
    with localcontext() as ctx:
        ctx.prec = 160
        records, detail, relations, views = _relations(
            tables, binding.get("tables", []), scope, fields, blockers
        )
    if len(records) > 20000 or len(_json(views).encode()) > 1_500_000:
        blockers.add("binding_size_limit")
        records, views = [], {}
    review = {
        "profile": "report-v1",
        "scope": scope,
        "sources": catalog["hashes"],
        "filenames": catalog.get("filenames", {}),
        "source_statements": list(_scope_evidence(catalog, binding)),
        "parsers": {k: d.parser_version for k, d in catalog["documents"].items()},
        "requirements_sha256": digest(requirements),
        "mapping": mapping,
        "tables": [
            {k: t[k] for k in ("document_id", "table_id", "role", "keys", "on")}
            for t in binding.get("tables", [])
            if _ref(t) in tables
        ],
        "detail_fields": detail,
        "units": units,
        "relations": relations,
        "blockers": sorted(blockers),
    }
    if len(_json(review).encode()) > 320000:
        review.update(
            mapping=[],
            tables=[],
            source_statements=[],
            units={},
            blockers=["binding_size_limit"],
        )
    payload = {
        "review": review,
        "views": views,
        "fields": [f.model_dump(mode="json") for f in fields.values()],
    }
    return payload | {"sha256": digest(payload), "records": records}


def checked(draft, sources):
    payload = {k: draft[k] for k in ("review", "views", "fields")}
    if digest(payload) != draft["sha256"] or draft["review"]["sources"] != sources:
        raise EvidenceError("source_binding_changed")


def reviewed(draft, confirmation):
    review = draft["review"]
    if confirmation.get("review_sha256") != draft["sha256"]:
        raise EvidenceError("source_review_changed")
    if any(not code.startswith("conflicting_unit:") for code in review["blockers"]):
        raise EvidenceError("unresolved_source_binding")
    conflicts = {code.split(":", 1)[1] for code in review["blockers"]}
    proposed = review.get("scope", {}).get("identity_proposed") or any(
        r.get("requires_confirmation") for r in review["relations"]
    )
    if proposed and confirmation.get("confirm_relations") is not True:
        raise EvidenceError("confirm_relation_policy")
    choices = confirmation.get("unit_resolutions", {})
    if (
        set(choices) != conflicts
        or confirmation.get("accepted_record_ids") is not None
        or confirmation.get("resolutions")
        or confirmation.get("accept_failed_sources")
    ):
        raise EvidenceError("review_entire_binding")
    units = dict(review["units"])
    for field, decision in choices.items():
        proof = next(
            (
                p
                for p in units[field]["evidence"]
                if p["id"] == decision and p["eligible"]
            ),
            None,
        )
        if not proof:
            raise EvidenceError("invalid_unit_decision")
        units[field] = units[field] | {"unit": proof["unit"], "decision": decision}
    return review | {
        "units": units,
        "validation": "passed",
        **({"relations_confirmed": True} if proposed else {}),
        "review_sha256": draft["sha256"],
        "blockers": [],
        "reviewed_blockers": review["blockers"],
    }


def bound_schema(draft, quality):
    return {
        "fields": [
            f | {"unit": quality["units"][f["field_id"]]["unit"]}
            for f in draft["fields"]
            if f["field_id"] in quality["detail_fields"]
        ]
    }


def binding_preview(version, sources):
    draft = version.schema_definition.get("source_binding")
    if not draft:
        return {}
    if draft["review"].get("version_id") != str(version.id) or any(
        src.input_sha256 != doc.sha256 for src, doc in sources
    ):
        raise EvidenceError("source_binding_changed")
    checked(draft, {str(doc.id): doc.sha256 for _, doc in sources})
    return {"review": draft["review"], "review_sha256": draft["sha256"]}


def check_version(session, source):
    from app.services.workflow_records import version_sources
    from app.workflow_models import ExtractionVersion

    version = session.get(ExtractionVersion, source.extraction_version_id)
    if (
        not version
        or version.user_id != source.user_id
        or version.status != "confirmed"
    ):
        raise EvidenceError("source_binding_changed")
    draft = version.schema_definition.get("source_binding")
    sources = version_sources(session, version, source.user_id)
    if not draft or any(src.input_sha256 != doc.sha256 for src, doc in sources):
        raise EvidenceError("source_binding_changed")
    binding_preview(version, sources)
    quality = reviewed(draft, version.confirmation)
    if (
        quality != source.quality_json
        or bound_schema(draft, quality) != source.schema_definition
    ):
        raise EvidenceError("source_binding_changed")
    return draft


def _retained_rows(current, original, identity, dimensions):
    # A P2 child may filter or change measures. Never carry a relationship over
    # to a new identity or silently assign an order to a different store/day.
    known = {_key(row, identity): _key(row, dimensions) for row in original}
    seen = set()
    for row in current:
        key = _key(row, identity)
        if key in seen or key not in known or known[key] != _key(row, dimensions):
            raise EvidenceError("source_binding_changed")
        seen.add(key)


def authorized_views(source, draft, schema, quality, current, original):
    identity = quality["scope"]["identity_fields"]
    active = {f["field_id"]: f for f in schema["fields"]}
    for key in quality["detail_fields"]:
        if (
            key not in active
            or active[key].get("unit") != quality["units"][key]["unit"]
        ):
            raise EvidenceError("source_binding_changed")
    _retained_rows(current, original, identity, [])
    fields = {f["field_id"]: f for f in draft["fields"]}
    views: dict[str, dict[str, Any]] = {}
    for name, view in draft["views"].items():
        dims = view["dimensions"]
        _retained_rows(current, original, identity, dims)
        grouped = _group(current, dims, issues := set())
        if issues:
            raise EvidenceError("source_binding_changed")
        for key in view["measures"]:
            if key == view.get("matched_field"):
                schema["fields"].append(
                    {
                        "field_id": key,
                        "display_name": name + " 关联命中标志",
                        "description": "1=匹配，0=未匹配",
                        "semantic_definition": "已确认关联范围内的命中标志，按关联键计",
                        "data_type": "decimal",
                        "unit": None,
                    }
                )
                continue
            origin_field = next(
                (k for k, v in view["aliases"].items() if v == key), key
            )
            schema["fields"].append(
                fields[origin_field]
                | {
                    "field_id": key,
                    "display_name": name + " " + fields[origin_field]["display_name"],
                    "data_type": "decimal",
                    "unit": quality["units"][origin_field]["unit"],
                }
            )
        views[name] = {k: view[k] for k in ("dimensions", "measures", "grain")}
        views[name]["rows"] = []
        with localcontext() as ctx:
            ctx.prec = 160
            for row in view["rows"]:
                retained = grouped.pop(_key(row, dims), None)
                if not retained:
                    continue
                values = dict(row["values"])
                for field, alias in view["aliases"].items():
                    if any(r["values"].get(field) is None for r in retained):
                        raise EvidenceError("source_binding_changed")
                    values[alias] = str(_sum(retained, field))
                views[name]["rows"].append(
                    {
                        "id": str(uuid5(source.id, name + digest(values))),
                        "values": values,
                    }
                )
            if grouped or not views[name]["rows"]:
                raise EvidenceError("source_binding_changed")
    return views
