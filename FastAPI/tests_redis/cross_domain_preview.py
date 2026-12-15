"""Read-only synthetic preview for the cross-domain evaluation, with no admission or publication."""

import json
import sys
from types import SimpleNamespace
from uuid import UUID, uuid5

from app.services.report_coverage import review_contract
from app.services.source_bindings import _relations, authorized_views


def preview(data):
    spec, proposal = data["schema"]["fields"], data["proposal"]["tables"]
    fields = {f["field_id"]: f for f in spec}
    tables = {}
    for table in data["tables"]:
        ref = (table["document_id"], table["table_id"])
        rows = [
            {"id": str(uuid5(UUID(ref[0]), str(i))), "values": row, "records": []}
            for i, row in enumerate(table["values"])
        ]
        tables[ref] = (set(rows[0]["values"]), rows)
    primary = [t for t in proposal if t["role"] == "detail"]
    if len(primary) != 1:
        return {"blocked": ["unresolved_primary"]}
    scope = {
        "identity_fields": primary[0]["keys"],
        "period": data["period"],
        "additive_fields": [],
    }
    errors = set()
    _, cols, reports, views = _relations(
        tables,
        proposal,
        scope,
        {k: SimpleNamespace(**v) for k, v in fields.items()},
        errors,
    )
    if errors or not views:
        return {"blocked": sorted(errors) or ["no_association"]}
    rows = [
        {"id": r["id"], "values": r["values"]}
        for r in tables[primary[0]["document_id"], primary[0]["table_id"]][1]
    ]
    schema = {"fields": [fields[k] for k in cols]}
    quality = {
        "scope": scope,
        "tables": proposal,
        "mapping": [
            {"document_id": ref[0], "table_id": ref[1], "field_id": k}
            for ref, (names, _) in tables.items() for k in sorted(names)
        ],
        "detail_fields": cols,
        "relations": reports,
        "units": {k: {"unit": f.get("unit")} for k, f in fields.items()},
    }
    active = authorized_views(
        SimpleNamespace(id=UUID(data["version"])),
        {"views": views, "fields": spec},
        schema,
        quality,
        rows,
        rows,
    )
    return {
        "rows": rows,
        "schema": schema,
        "views": active,
        "review_context": review_contract(
            {"analysis_goal": data["goal"]}, quality, schema
        ),
    }


if __name__ == "__main__":
    sys.stdout.buffer.write(
        json.dumps(
            preview(json.load(sys.stdin)), ensure_ascii=False, allow_nan=False
        ).encode("utf8")
    )
