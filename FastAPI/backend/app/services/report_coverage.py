"""Coverage is computed from submitted results, never from a model verdict."""

from app.schemas.analysis_workflow import NATIVE_METHODS as SUPPORTED
from app.services.report_requirements import _has_pair


def archived_context(quality, known):
    """Project only the read-only historical snapshot. Sheet roles are not join keys."""
    if quality.get("validation") != "passed" or quality.get("blockers"):
        raise ValueError("unconfirmed_snapshot")
    documents = quality["sources"]
    tables = []
    for name, table in quality["mapping"].items():
        doc = table["document_id"]
        if documents.get(doc, {}).get("status") != "ok":
            raise ValueError("missing_source")
        tables.append(
            {
                "document_id": doc,
                "table_id": table["table"],
                "role": name,
                "sheet": table.get("sheet"),
                "rows": table["rows"],
                "keys": [
                    k
                    for k in quality.get("keys", {}).get(name, {}).get("key", [])
                    if k in known
                ],
                "fields": [
                    column["field"]
                    for column in table["columns"]
                    if column["field"] in known
                ],
            }
        )
    selected = {
        item["scope"]: item["selected_id"] for item in quality.get("decisions", [])
    }
    evidence = []
    for item in quality.get("business", []):
        doc = item["document_id"]
        identifier = item.get("rule_id") or item.get("fact_id")
        src = documents.get(doc, {})
        if (
            not identifier
            or not item.get("evidence")
            or not item.get("source_location")
            or item.get("review_status") != "confirmed"
            or src.get("status") != "ok"
            or not src.get("sha256")
            or src["sha256"] != item.get("sha256")
        ):
            raise ValueError("source_receipt_mismatch")
        conflict = item.get("conflict_id")
        evidence.append(
            {
                "id": identifier,
                "document_id": doc,
                "sha256": item["sha256"],
                "kind": item["name"],
                "approval": item["approval"],
                "chosen": item["approval"] in {"approved", "observed"}
                and (not conflict or selected.get(conflict) == identifier),
                "location": {
                    k: v for k, v in item["source_location"].items() if v is not None
                },
                "quote": item["evidence"],
                "effective_from": item.get("effective_from"),
                "effective_to": item.get("effective_to"),
            }
        )
    return tables, evidence


def review_contract(context, quality, schema):
    binding = context.get("report_binding") or {}
    whole = context.get("analysis_purpose") == "report"
    fields = schema.get("fields", [])
    known = {f["field_id"] for f in fields}

    def name(key):
        matches = [
            f["field_id"]
            for f in fields
            if key in [f.get("display_name"), *f.get("aliases", [])]
        ]
        return key if key in known or len(matches) != 1 else matches[0]

    definitions = binding.get("metric_definitions", {})
    targets = []
    for r in binding.get("requirements", []):
        if not whole or not r.get("required") or not r.get("metrics"):
            continue
        dims = [name(x) for x in r.get("dimensions", [])]
        target = {
            k: r[k]
            for k in (
                "id",
                "metrics",
                "denominator",
                "comparisons",
                "period",
                "chart_required",
            )
            if r.get(k)
        }
        target["dimensions"] = [d for d in dims if d in known]
        unresolved = [d for d in dims if d not in known]
        if unresolved:
            target["unresolved_dimensions"] = unresolved
        targets.append(target)
    sources = []
    for field, decision in quality.get("units", {}).items():
        for proof in decision.get("evidence", []):
            if proof.get("eligible"):
                item = {
                    k: proof[k]
                    for k in (
                        "id",
                        "location",
                        "document_id",
                        "sha256",
                        "quote",
                        "unit",
                        "period",
                        "approval",
                        "subject",
                    )
                    if k in proof
                }
                sources.append(
                    item
                    | {
                        "field_id": field,
                        "chosen": decision.get("decision") == proof["id"],
                    }
                )
    for statement in quality.get("source_statements", []):
        doc = statement["document_id"]
        if (
            doc in quality.get("sources", {})
            and statement["sha256"] == quality["sources"][doc]
        ):
            sources.append(
                {
                    k: statement[k]
                    for k in (
                        "id",
                        "document_id",
                        "sha256",
                        "kind",
                        "location",
                        "offset",
                        "quote",
                        "meaning",
                        "chosen",
                        "approval",
                    )
                    if k in statement
                }
            )
    # Keep source labels separate from confirmed scope. For old versions
    # reconstruct only what is present in the immutable column mappings.
    roles = {(t["document_id"], t["table_id"]): t for t in quality.get("tables", [])}
    tables = {}
    mapping = quality.get("mapping", [])
    if quality.get("profile") == "retail-v1":
        saved_tables, receipts = archived_context(quality, known)
        tables.update({(t["document_id"], t["table_id"]): t for t in saved_tables})
        sources.extend(receipts)
        mapping = []
    if quality.get("profile") in ("source-cli-v1", "source-bundle-v2"):
        for table in quality["tables"]:
            key = table["document_id"], table["table_id"]
            tables[key] = dict(
                table,
                fields=list(table["fields"]),
                labels=table["fields"],
                source_name=quality["files"].get(key[0], {}).get("name"),
            )
    for entry in mapping:
        key = entry["field_id"]
        if key not in known:
            continue
        ref = (entry["document_id"], entry["table_id"])
        location = entry.get("location") or {}
        role = roles.get(ref, {})
        table = tables.setdefault(
            ref,
            {
                "document_id": ref[0],
                "table_id": ref[1],
                **({"sheet": location["sheet"]} if location.get("sheet") else {}),
                **({"role": role["role"]} if role else {}),
                **{
                    k: [f for f in role[k] if f in known]
                    for k in ("on", "keys")
                    if k in role
                },
                "fields": [],
            },
        )
        if label := quality.get("filenames", {}).get(ref[0]):
            table["source_name"] = label
        if key not in table["fields"]:
            table["fields"].append(key)
    relkeys = (
        "left",
        "right",
        "left_on",
        "right_on",
        "mode",
        "cardinality",
        "reason",
        "left_duplicates",
        "right_duplicates",
        "matched_pairs",
        "matched_left",
        "view",
        "left_rows",
        "right_rows",
        "joined_rows",
        "unique",
        "duplicates",
        "aggregation",
        "include_fields",
        "on",
        "key",
        "coverage",
        "fanout",
        "orphan_left",
        "orphan_right",
        "matched_keys",
        "left_keys",
        "right_keys",
        "unmatched",
        "reducers",
        "matched_field",
        "measures",
        "before",
        "after",
    )

    def lineage(relation):
        result = {k: relation[k] for k in relkeys if k in relation}
        ordering = {}
        for key, interval in relation.get("ordering", {}).items():
            if any(
                r.get("method") == "latest" and r.get("order_by") == key
                for r in relation.get("reducers", {}).values()
            ):
                ordering[key] = {
                    k: interval[k]
                    for k in ("first", "last", "observations")
                    if k in interval
                }
        return result | ({"ordering": ordering} if ordering else {})

    return {
        "purpose": "report" if whole else "task",
        **(
            {"repair": context["review_recalculation"]["feedback"]}
            if (context.get("review_recalculation") or {}).get("feedback")
            else {}
        ),
        "original_goal": binding.get("goal")
        or context.get("goal")
        or context.get("analysis_goal"),
        "sources": sources,
        "tables": list(tables.values()),
        "targets": targets,
        "definitions": {
            k: v
            for k, v in definitions.items()
            if any(k in r["metrics"] for r in targets)
        },
        "relations": [lineage(r) for r in quality.get("relations", [])],
        "decisions": {
            k: quality.get("scope", {}).get(k)
            for k in ("period", "subject", "identity_fields", "version")
            if quality.get("scope", {}).get(k)
        },
    }


def _match(req, rule, fact, bindings):
    if (
        not fact.get("id")
        or not fact.get("verification_id")
        or fact["verification_id"] != fact.get("latest_verification_id")
        or fact.get("verification_status") not in ("submitted", "passed")
        or fact.get("version") != bindings["version"]
    ):
        return "unverifiable"
    if not rule:
        return "unverifiable"
    if fact.get("method") not in SUPPORTED or rule.get("method") not in SUPPORTED:
        if (
            not fact.get("parameters", {}).get("definition")
            or rule.get("parameters") != fact["parameters"]
            or rule.get("method") != fact.get("method")
        ):
            return "unverifiable"
    for key in ("method", "field", "other_field", "unit", "time_grain", "parameters"):
        if rule.get(key) is not None and rule[key] != fact.get(key):
            return "conflict"
    if req.get("unresolved_dimensions"):
        return "unverifiable"
    if "dimensions" in req and set(req["dimensions"]) != set(
        fact.get("dimensions", [])
    ):
        return "conflict"
    if req.get("period") in {"day", "month"} and req["period"] != fact.get(
        "time_grain"
    ):
        return "conflict"
    for key in ("filters", "time_range"):
        if key in req and req[key] != fact.get(key):
            return "conflict"
    if req.get("denominator") and req["denominator"] != fact.get("other_field"):
        return "unverifiable"
    if req.get("chart_required") and not fact.get("chart"):
        return "missing"
    if req.get("comparisons"):
        for c in req["comparisons"]:
            if c in ("同比", "yoy"):
                if not _has_pair(fact):
                    return "missing"
            elif c not in (
                fact["method"],
                "环比" if fact["method"] == "growth_rate" else fact["method"],
            ):
                return "unverifiable"
    if groups := req.get("comparison_groups"):
        # Sample counts must come from separately verified group counts.
        sizes = fact.get("verified_group_sizes", {})
        if len(set(groups)) < 2 or any(
            sizes.get(k, 0) < req.get("minimum_sample", 1) for k in groups
        ):
            return "unverifiable"
    return "satisfied"


def coverage(requirements, claims, bindings):
    items = []
    for req in requirements:
        if not req.get("required", True):
            continue
        evidence = []
        missing = []
        metrics = req.get("metrics", [])
        statuses = set()
        if not metrics:
            statuses.add("unverifiable")
        if len(metrics) != len(set(metrics)):
            statuses.add("conflict")
        for key in metrics:
            hits = [c for c in claims if c.get("metric") == key]
            if len(hits) != 1:
                outcome = "conflict" if hits else "missing"
            else:
                row = hits[0]
                outcome = _match(req, bindings["definitions"].get(key), row, bindings)
                if outcome == "satisfied":
                    evidence.append(
                        {
                            "claim_id": row["id"],
                            "verification_id": row["verification_id"],
                        }
                    )
            if outcome != "satisfied":
                missing.append(key)
            statuses.add(outcome)
        status = next(
            (s for s in ("conflict", "unverifiable", "missing") if s in statuses),
            "satisfied",
        )
        items.append(
            {
                "id": req["id"],
                "status": status,
                "evidence": evidence,
                "missing": missing,
            }
        )
    return {
        "items": items,
        "complete": bool(items) and all(i["status"] == "satisfied" for i in items),
    }


def from_receipt(packet, plans, claims):
    policy = packet["review_context"]
    target = policy["targets"]
    facts = []
    from app.analysis_models import submitted

    final = plans[-1] if plans else None
    for row, check in claims:
        if (
            not final
            or row.plan_version_id != final.id
            or check.claim_id != row.id
            or check.result.get("superseded")
            or row.claim_type == "fact"
        ):
            continue
        c = row.claim
        facts.append(
            c["formula"]
            | {
                "metric": c["metric_id"],
                "id": str(row.id),
                "verification_id": str(check.id),
                "latest_verification_id": str(check.id),
                "verification_status": "submitted"
                if submitted(check)
                else check.status,
                "version": c["source_dataset_version"],
                "dimensions": c["group_by"],
                "time_range": c["time_period"],
                "time_grain": (c["time_period"] or {}).get("grain"),
                "filters": c["filters"],
                "value": c["value"],
                "unit": c.get("unit"),
                "chart": bool(check.result.get("chart_artifact_id")),
            }
        )
    definitions = policy["definitions"]
    if final and final.definition.get("verification_mode") == "model-cli.v2":
        evidence = [
            {"claim_id": f["id"], "verification_id": f["verification_id"]}
            for f in facts
            if f["verification_status"] == "submitted"
            and f["version"] == packet["source_data_version_id"]
            and f["metric"] == "analysis"
        ]
        return {
            "basis": "plan_only",
            "complete": len(evidence) == 1,
            "plan_id": str(final.id),
            "version": packet["source_data_version_id"],
            "items": [
                {
                    "id": "analysis",
                    "evidence": evidence,
                    "missing": [],
                    "status": "satisfied" if len(evidence) == 1 else "unverifiable",
                }
            ],
        }
    if final and not target:
        # With no machine-readable template contract, cover the plan only. Never claim
        # this proves complete natural-language coverage.
        definitions = {m["id"]: m for m in final.definition["metric_definitions"]}
        target = [{"id": "plan", "metrics": list(definitions)}]
    result = coverage(
        target,
        facts,
        {"version": packet["source_data_version_id"], "definitions": definitions},
    )
    return result | {
        "basis": "confirmed_metrics" if policy["targets"] else "plan_only",
        "version": packet["source_data_version_id"],
        "plan_id": str(final.id) if final else None,
    }
