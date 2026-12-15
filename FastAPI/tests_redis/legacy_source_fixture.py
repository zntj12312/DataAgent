"""Recreate pre-planning snapshots for read compatibility and tampering tests only."""

import csv
from collections import Counter, defaultdict
from hashlib import sha256
from io import StringIO
from typing import Literal
from uuid import uuid5

from app.schemas.workflow_documents import Record
from app.services.document_evidence import EvidenceError
from app.services.source_discovery import fields_for, wire
from app.services.workflow_storage import ARTIFACT_LIMIT
from pydantic import Field, StrictInt, ValidationError


class Link(Record):
    left: str
    right: str
    left_on: list[str] = Field(min_length=1)
    right_on: list[str] = Field(min_length=1)
    mode: Literal["exact", "derived"]
    cardinality: Literal["1:1", "1:n", "n:1", "n:m"]
    reason: str = Field(min_length=1)
    pairs: list[list[StrictInt]] | None = None


class Rule(Record):
    ref: str
    quote: str = Field(min_length=1)
    meaning: str = Field(min_length=1)
    status: Literal["active", "historical", "rejected", "uncertain", "evidence"]


class Proposal(Record):
    primary: str
    tables: dict[str, str]
    links: list[Link]
    rules: list[Rule]
    questions: list[str]


def proof(data, item):
    ref = item.ref
    if ref in data["sections"]:
        source = data["sections"][ref]
        uid = source["document_id"]
        text = source["text"]
        location = source["location"]
    else:
        table, row, col = ref.split(".")
        if not row.isdecimal() or not col.isdecimal():
            raise ValueError("source_position")
        t = data["tables"][table]
        uid = t["document_id"]
        text = t["rows"][int(row)][int(col)]
        location = t["location"] | {
            "row": t["positions"][int(row)],
            "column": t["columns"][int(col)],
        }
    if (
        not item.meaning.strip()
        or not item.quote.strip()
        or text.count(item.quote) != 1
    ):
        raise ValueError("unanchored_rule")
    offset = text.index(item.quote)
    identifier = sha256(wire([uid, ref, offset, item.quote])).hexdigest()
    return {
        "id": "src_" + identifier[:28],
        "document_id": uid,
        "sha256": data["files"][uid]["sha256"],
        "kind": "rule",
        "scope": item.meaning,
        "ref": ref,
        "location": location,
        "offset": offset,
        "quote": item.quote,
        "meaning": item.meaning,
        "approval": item.status,
        "chosen": item.status == "active",
    }


def inspect_link(data, link):
    if link.left == link.right or not link.reason.strip():
        raise ValueError("invalid_link")
    left, right = (data["tables"][key] for key in (link.left, link.right))

    def keys(t, cols):
        if len(set(cols)) != len(cols):
            raise ValueError("duplicate_key")
        indexes = [list(t["fields"]).index(c) for c in cols]
        return [tuple(row[i] for i in indexes) for row in t["rows"]]

    a, b = keys(left, link.left_on), keys(right, link.right_on)
    if link.mode == "exact":
        if link.pairs is not None or len(link.left_on) != len(link.right_on):
            raise ValueError("invalid_exact_link")
        lookup = defaultdict(list)
        for j, k in enumerate(b):
            if all(v.strip() for v in k):
                lookup[k].append(j)
        pairs = []
        for i, k in enumerate(a):
            matches = lookup.get(k, [])
            if len(pairs) + len(matches) > 150_000:
                raise ValueError("link_budget")
            pairs.extend([i, j] for j in matches)
    else:
        pairs = link.pairs
    if not pairs or any(
        len(p) != 2 or not 0 <= p[0] < len(a) or not 0 <= p[1] < len(b) for p in pairs
    ):
        raise ValueError("invalid_link_positions")
    if len({tuple(p) for p in pairs}) != len(pairs):
        raise ValueError("duplicate_link")
    x = Counter(p[0] for p in pairs)
    y = Counter(p[1] for p in pairs)
    if (link.cardinality.endswith(":1") and max(x.values()) > 1) or (
        link.cardinality.startswith("1:") and max(y.values()) > 1
    ):
        raise ValueError("cardinality_mismatch")
    stats = link.model_dump(exclude={"pairs"}) | {
        "left_rows": len(a),
        "right_rows": len(b),
        "matched_pairs": len(pairs),
        "matched_left": len(x),
        "orphan_left": len(a) - len(x),
        "orphan_right": len(b) - len(y),
        "fanout": max(x.values()),
        "left_duplicates": len(a) - len(set(a)),
        "right_duplicates": len(b) - len(set(b)),
        "coverage": len(x) / len(a),
        "examples": [
            [left["positions"][i], right["positions"][j]] for i, j in pairs[:5]
        ],
    }
    return stats, pairs


def build(data, result, version_id):
    if result.get("input_sha256") != sha256(wire(data, sort=True)).hexdigest():
        raise EvidenceError("snapshot_version_mismatch")
    raw = data["tables"]
    blockers = [
        f"{x['name']}: {x['status']}"
        for x in data["files"].values()
        if x["status"] != "ok"
    ]
    try:
        plan = Proposal.model_validate(result["plan"])
    except KeyError, ValidationError:
        raise EvidenceError("invalid_source_proposal") from None
    if (
        plan.primary not in raw
        or set(plan.tables) != set(raw)
        or any(not s.strip() for s in plan.tables.values())
    ):
        raise EvidenceError("invalid_source_tables")
    blockers.extend(plan.questions)
    if (
        result.get("mode") not in {"offline", "model"}
        or type(result.get("commands")) is not int
        or result["commands"] < 1
    ):
        raise EvidenceError("invalid_source_proposal")
    if any(
        len(t["rows"]) > (50_000 if name == plan.primary else 10_000)
        or any(len(value) > 8192 for row in t["rows"] for value in row)
        for name, t in raw.items()
    ):
        raise EvidenceError("dataset_budget")
    if sum(len(t["fields"]) for t in raw.values()) > 128:
        raise EvidenceError("dataset_budget")
    statements = []
    for n, rule in enumerate(plan.rules, 1):
        try:
            item = proof(data, rule)
            if rule.status == "uncertain":
                blockers.append(f"{rule.ref} 口径待确认")
            statements.append(item)
        except IndexError, KeyError, ValueError:
            blockers.append(f"第 {n} 条规则无法定位原文")
    if len({x["id"] for x in statements}) != len(statements):
        blockers.append("同一来源声明重复或状态矛盾")
    relations, links = [], []
    total = 0
    for n, link in enumerate(plan.links, 1):
        try:
            counts, pairs = inspect_link(data, link)
        except (KeyError, ValueError) as exc:
            blockers.append(
                f"第 {n} 条关联字段、行号或基数不符"
                if str(exc) != "cardinality_mismatch"
                else f"第 {n} 条关联基数不符"
            )
            continue
        total += len(pairs)
        if total > 150_000:
            raise EvidenceError("dataset_budget")
        relations.append(counts)
        links.append(counts | {"pairs": pairs})
    primary = raw[plan.primary]
    if not primary["rows"]:
        blockers.append("主表没有可用行")
    fields = fields_for(primary)
    buf = StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow([f["display_name"] for f in fields])
    writer.writerows(primary["rows"])
    lineage = [
        {
            "row": i + 1,
            "row_id": str(uuid5(version_id, f"{plan.primary}:{i}")),
            "table": plan.primary,
            "position": pos,
        }
        for i, pos in enumerate(primary["positions"])
    ]
    tables = [
        {k: v for k, v in t.items() if k not in ("rows", "positions")}
        | {
            "view": name,
            "role": "primary" if name == plan.primary else "source",
            "grain": plan.tables[name],
            "rows": len(t["rows"]),
        }
        for name, t in raw.items()
    ]
    review = {
        "profile": "source-cli-v1",
        "version_id": str(version_id),
        "sources": data["files"],
        "mode": result["mode"],
        "commands": result["commands"],
        "primary": plan.primary,
        "tables": tables,
        "source_statements": statements,
        "relations": relations,
        "blockers": blockers,
        "status": "needs_review" if blockers else "awaiting_confirmation",
        "row_count": len(lineage),
    }
    draft = {
        "review": review,
        "content": buf.getvalue(),
        "lineage": lineage,
        "fields": fields,
        "views": {k: t for k, t in raw.items() if k != plan.primary},
        "source_links": {
            "primary": plan.primary,
            "links": links,
            "sections": data["sections"],
            "positions": {k: t["positions"] for k, t in raw.items()},
        },
    }
    if len(wire(draft)) > ARTIFACT_LIMIT:
        raise EvidenceError("dataset_budget")
    return draft
