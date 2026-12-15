"""Freeze original tables and document text. Business interpretation belongs to planning."""

import csv
import json
from hashlib import sha256
from io import StringIO
from uuid import uuid5

from app.schemas.workflow_documents import ExtractionSchema
from app.services.document_evidence import EvidenceError
from app.services.workflow_storage import ARTIFACT_LIMIT


def wire(data, *, sort=False):
    return json.dumps(
        data, sort_keys=sort, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def packet(documents, inputs, *, blocks=True):
    files, tables, sections = {}, {}, {}
    cells = 0
    for doc, (source, original) in zip(documents, inputs, strict=True):
        uid = str(doc.document_id)
        meta = doc.document_metadata
        if (
            original.id != doc.document_id
            or original.sha256 != source.input_sha256
            or original.sha256 != meta.get("sha256")
            or uid in files
        ):
            raise EvidenceError("source_unavailable")
        files[uid] = {
            "name": original.file_name,
            "sha256": original.sha256,
            "parser": doc.parser_version,
            "status": doc.parse_status,
            "type": doc.document_type,
            "warnings": doc.warnings,
        }
        if doc.parse_status != "ok":
            continue
        for section in doc.sections:
            if section.text.strip():
                sections[f"s{len(sections) + 1}"] = {
                    "document_id": uid,
                    "text": section.text,
                    "location": section.location.model_dump(
                        mode="json", exclude_none=True
                    ),
                }
        blocked = blocks and doc.document_type in {"csv", "xlsx"}
        manifest = meta.get("tables", {})
        if blocked and (
            set(manifest) != {t.table_id for t in doc.tables}
            or len(manifest) != len(doc.tables)
        ):
            raise EvidenceError("table_manifest")
        start = cells
        for table in doc.tables:
            if not table.rows:
                raise EvidenceError("empty_table")
            name = f"t{len(tables) + 1}"
            head = table.rows[0]
            width = len(head.cells)
            columns = [c.location.column or i for i, c in enumerate(head.cells, 1)]
            if not width or len(set(columns)) != width:
                raise EvidenceError("row_integrity")
            labels = [
                str(c.value) if table.header and c.value is not None else ""
                for c in head.cells
            ]
            fields = {
                f"{name}_c{i}": label for i, label in zip(columns, labels, strict=True)
            }
            rows, positions = [], []
            if blocked:
                spec = manifest[table.table_id]
                for block in spec["blocks"]:
                    values = block["rows"]
                    if (
                        not 0 < len(values) <= 256
                        or block["start"] != len(rows) + 2
                        or sha256(wire(values)).hexdigest() != block["sha256"]
                    ):
                        raise EvidenceError("block_integrity")
                    rows.extend(values)
                if spec["count"] != len(rows) or spec["width"] != width:
                    raise EvidenceError("table_manifest")
                positions = list(range(2, len(rows) + 2))
            else:
                for row in table.rows[int(table.header) :]:
                    if [
                        c.location.column or i for i, c in enumerate(row.cells, 1)
                    ] != columns:
                        raise EvidenceError("row_integrity")
                    rows.append(
                        ["" if c.value is None else str(c.value) for c in row.cells]
                    )
                    positions.append(row.row)
            if any(
                len(r) != width or any(not isinstance(v, str) for v in r) for r in rows
            ):
                raise EvidenceError("row_integrity")
            cells += width * (len(rows) + int(table.header))
            tables[name] = {
                "document_id": uid,
                "table_id": table.table_id,
                "location": table.location.model_dump(mode="json", exclude_none=True),
                "fields": fields,
                "columns": columns,
                "positions": positions,
                "rows": rows,
            }
        if blocked and cells - start != meta.get("cells"):
            raise EvidenceError("cell_count")
    if cells > 150_000:
        raise EvidenceError("dataset_budget")
    # A document-only task still has a reversible row grain. No invented measurements.
    if not tables and sections:
        refs = list(sections)
        tables["t1"] = {
            "document_id": None,
            "table_id": "paragraphs",
            "location": {},
            "fields": {"t1_c1": "原文编号", "t1_c2": "原文"},
            "columns": [1, 2],
            "positions": list(range(1, len(refs) + 1)),
            "rows": [[r, sections[r]["text"]] for r in refs],
        }
    data = {"files": files, "tables": tables, "sections": sections}
    if len(wire(data)) > ARTIFACT_LIMIT:
        raise EvidenceError("dataset_budget")
    return data


def fields_for(table):
    labels = list(table["fields"].values())
    fields = []
    used = set()
    for key, label in table["fields"].items():
        title = label.strip()
        if not title or len(title) > 255 or labels.count(label) > 1 or title != label:
            title = key
        if title in used:
            title = f"{key} · {title}"[:255].strip()
        if title in used:
            raise EvidenceError("schema_mismatch")
        used.add(title)
        fields.append(
            {
                "field_id": key,
                "display_name": title,
                "description": label[:1024],
                "semantic_definition": title,
                "data_type": "text",
                "unit": None,
                "required": False,
            }
        )
    return ExtractionSchema.model_validate({"fields": fields}).model_dump(mode="json")[
        "fields"
    ]


BUNDLE = "source-bundle-v2"


def build(data, version_id):
    """The CSV is a storage projection. It never fixes the analysis population."""
    raw = data["tables"]
    blockers = [
        f"{x['name']}: {x['status']}"
        for x in data["files"].values()
        if x["status"] != "ok"
    ]
    if sum(len(t["fields"]) for t in raw.values()) > 128 or any(
        len(t["rows"]) > 10_000
        or any(len(value) > 8192 for row in t["rows"] for value in row)
        for t in raw.values()
    ):
        raise EvidenceError("dataset_budget")
    # Stable upload/sheet order. No scoring by row count or business column names.
    carrier = next((k for k, t in raw.items() if t["rows"]), None)
    fields, lineage = [], []
    buf = StringIO(newline="")
    if carrier:
        table = raw[carrier]
        fields = fields_for(table)
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow([f["display_name"] for f in fields])
        writer.writerows(table["rows"])
        lineage = [
            {
                "row": i + 1,
                "row_id": str(uuid5(version_id, f"{carrier}:{i}")),
                "table": carrier,
                "position": pos,
            }
            for i, pos in enumerate(table["positions"])
        ]
    else:
        blockers.append("没有可用的表格或正文，请补充可读取的资料。")
    tables = [
        {k: v for k, v in t.items() if k not in ("rows", "positions")}
        | {
            "view": name,
            "role": "storage" if name == carrier else "source",
            "grain": "原表逐行保留，业务粒度由方案说明",
            "rows": len(t["rows"]),
        }
        for name, t in raw.items()
    ]
    review = {
        "profile": BUNDLE,
        "version_id": str(version_id),
        "sources": data["files"],
        "mode": "parsed",
        "commands": 0,
        "primary": carrier,
        "tables": tables,
        "section_count": len(data["sections"]),
        "packet_sha256": sha256(wire(data, sort=True)).hexdigest(),
        "blockers": blockers,
        "status": "needs_review" if blockers else "snapshot_ready",
        "row_count": len(lineage),
    }
    draft = {
        "review": review,
        "content": buf.getvalue(),
        "lineage": lineage,
        "fields": fields,
        "views": {k: t for k, t in raw.items() if k != carrier},
        "source_links": {
            "primary": carrier,
            "sections": data["sections"],
            "positions": {k: t["positions"] for k, t in raw.items()},
        },
    }
    if len(wire(draft)) > ARTIFACT_LIMIT:
        raise EvidenceError("dataset_budget")
    return draft
