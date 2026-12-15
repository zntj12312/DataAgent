"""Digest-bound draft and publication. Reuse the workflow artifact store, not one DB row per source cell."""

import json
from uuid import UUID, uuid4

from app.services.document_evidence import EvidenceError
from app.services.source_discovery import BUNDLE, fields_for, wire
from app.services.workflow_storage import (
    ARTIFACT_LIMIT,
    DOCUMENT_LIMIT,
    artifact_file,
    checked_bytes,
    document_file,
    publish_bytes,
)
from app.workflow_models import WorkflowArtifact


def persist(session, job, version, draft):
    target_id = uuid4()
    path = artifact_file(job.user_id, target_id)
    body = wire(draft)
    digest = publish_bytes(path, body, ARTIFACT_LIMIT)
    session.add(
        WorkflowArtifact(
            id=target_id,
            user_id=job.user_id,
            job_id=job.id,
            generation=job.generation,
            kind="source_snapshot",
            media_type="application/json",
            storage_key=path.key,
            size_bytes=len(body),
            sha256=digest,
        )
    )
    version.schema_definition = {
        "fields": draft["fields"],
        "source_snapshot": {"id": str(target_id), "sha256": digest},
    }


def load(session, version, sources):
    kind = (
        "source_snapshot"
        if "source_snapshot" in version.schema_definition
        else "retail_snapshot"
    )
    ref = version.schema_definition[kind]
    item = session.get(WorkflowArtifact, UUID(ref["id"]))
    if (
        not item
        or item.user_id != version.user_id
        or item.kind != kind
        or item.sha256 != ref["sha256"]
    ):
        raise EvidenceError("snapshot_missing")
    target = artifact_file(version.user_id, item.id)
    if item.storage_key != target.key:
        raise EvidenceError("snapshot_path")
    try:
        body = json.loads(checked_bytes(target, item.sha256, ARTIFACT_LIMIT))
    except OSError, ValueError:
        raise EvidenceError("snapshot_integrity") from None
    report = body["review"]
    if (
        report["version_id"] != str(version.id)
        or len(sources) != len(report["sources"])
        or any(
            src.input_sha256 != doc.sha256
            or src.user_id != version.user_id
            or doc.user_id != version.user_id
            or report["sources"].get(str(doc.id), {}).get("sha256") != doc.sha256
            or src.parser_version != report["sources"][str(doc.id)]["parser"]
            for src, doc in sources
        )
    ):
        raise EvidenceError("snapshot_version_mismatch")
    return body


def preview(session, version, sources):
    ref = version.schema_definition.get(
        "source_snapshot"
    ) or version.schema_definition.get("retail_snapshot")
    if not ref:
        return {}
    draft = load(session, version, sources)
    if "source_snapshot" not in version.schema_definition:
        return {
            "review": {
                "profile": "archive",
                "row_count": draft["review"]["row_count"],
                "blockers": ["历史版本只读，请用原始资料重新提取。"],
                "archive": draft["review"],
            }
        }
    return {"review_sha256": ref["sha256"], "review": draft["review"]}


def selection(session, version, sources, confirmation):
    draft = load(session, version, sources)
    if (
        confirmation.get("review_sha256")
        != version.schema_definition["source_snapshot"]["sha256"]
        or confirmation["accept_failed_sources"]
        or confirmation["accepted_record_ids"] is not None
        or confirmation["resolutions"]
    ):
        raise EvidenceError("review_confirmation_required")
    report = draft["review"]
    if (
        report["blockers"]
        or report["status"]
        != (
            "snapshot_ready" if report["profile"] == BUNDLE else "awaiting_confirmation"
        )
        or not draft["content"]
        or not sources
        or draft["fields"] != version.schema_definition["fields"]
        or len(draft["lineage"]) != report["row_count"]
    ):
        raise EvidenceError("needs_review")
    for src, doc in sources:
        path = document_file(version.user_id, doc.id, doc.document_type)
        if src.parse_status != "ok" or path.key != doc.storage_key:
            raise EvidenceError("source_unavailable")
        try:
            checked_bytes(path, doc.sha256, DOCUMENT_LIMIT)
        except OSError, ValueError:
            raise EvidenceError("source_unavailable") from None
    return draft["content"].encode(), draft["lineage"]


def quality(session, version, sources):
    raw = preview(session, version, sources)
    if not raw:
        return {}
    report = raw["review"]
    if report["profile"] == BUNDLE:
        # Confirmation here covers immutable parser output only. No human approval is inferred.
        return report | {
            "files": report["sources"],
            "sources": {k: v["sha256"] for k, v in report["sources"].items()},
            "status": "published",
            "validation": "source_integrity",
            "review_sha256": raw["review_sha256"],
        }
    for item in report["source_statements"]:
        item["review_status"] = "confirmed"
    return report | {
        "files": report["sources"],
        "sources": {k: v["sha256"] for k, v in report["sources"].items()},
        "status": "confirmed",
        "review_sha256": raw["review_sha256"],
        "confirmed_by": str(version.user_id),
        "confirmed_at": version.confirmed_at.isoformat(),
        "validation": "passed",
    }


def confirmed(session, source):
    from hashlib import sha256

    from app.services.workflow_records import version_sources
    from app.workflow_models import ExtractionVersion

    version = session.get(ExtractionVersion, source.extraction_version_id)
    if (
        not version
        or version.user_id != source.user_id
        or version.status != "confirmed"
        or not version.confirmation
    ):
        raise EvidenceError("snapshot_missing")
    ref = version.schema_definition.get("source_snapshot", {})
    if not ref or version.confirmation.get("review_sha256") != ref.get("sha256"):
        raise EvidenceError("snapshot_version_mismatch")
    sources = version_sources(session, version, source.user_id)
    draft = load(session, version, sources)
    if (
        sha256(draft["content"].encode()).hexdigest() != source.content_sha256
        or draft["fields"] != source.schema_definition["fields"]
        or draft["review"]["blockers"]
        or quality(session, version, sources) != source.quality_json
    ):
        raise EvidenceError("snapshot_version_mismatch")
    return draft


def authorized_views(session, root, source, rows, schema):
    from uuid import uuid5

    draft = confirmed(session, root)
    views = {}
    links = draft["source_links"]
    if draft["review"].get("profile") == BUNDLE:
        links["files"] = draft["review"]["sources"]
        links["profile"] = BUNDLE
    else:
        links["rules"] = root.quality_json["source_statements"]
    links["tables"] = draft["review"]["tables"]
    names = {field["display_name"] for field in schema["fields"]}
    for name, table in draft["views"].items():
        fields = fields_for(table)
        # A single analysis schema spans multiple tables. Keep the original labels
        # in the catalog and qualify projected names even if two sheets agree.
        for field in fields:
            title = f"{field['field_id']} · {field['display_name']}"[:255].strip()
            if title in names:
                for number in range(1, len(names) + 2):
                    alt = f"{number} · {title}"[:255].strip()
                    if alt not in names:
                        title = alt
                        break
            field["display_name"] = title
            names.add(title)
        schema["fields"].extend(fields)
        keys = list(table["fields"])
        grain = next(t["grain"] for t in draft["review"]["tables"] if t["view"] == name)
        views[name] = {
            "dimensions": [],
            "measures": keys,
            "grain": grain[:120],
            "rows": [
                {
                    "id": str(uuid5(root.id, f"{name}:{i}")),
                    "values": {k: v or None for k, v in zip(keys, row, strict=True)},
                }
                for i, row in enumerate(table["rows"])
            ],
        }
    if source.id != root.id:
        # Remap by immutable row id, never by the current order in the CSV.
        by_id = {item["row_id"]: i for i, item in enumerate(draft["lineage"])}
        from app.services.cleaning_storage import source_snapshot

        base = source_snapshot(root)
        primary = links["primary"]
        keys = set()
        for link in links.get("links", []):
            if primary in (link["left"], link["right"]):
                # A derived join can depend on any value or row in the original population.
                if link["mode"] == "derived" and rows != base.rows:
                    raise EvidenceError("source_links_changed")
                keys.update(
                    link["left_on"] if link["left"] == primary else link["right_on"]
                )
        if any(
            row["id"] not in by_id
            or any(
                row["values"].get(key) != base.rows[by_id[row["id"]]]["values"].get(key)
                for key in keys
            )
            for row in rows
        ):
            raise EvidenceError("source_links_changed")
        index = {by_id[row["id"]]: i for i, row in enumerate(rows)}
        for table in links["tables"]:
            if table["view"] == primary:
                table["rows"] = len(rows)
        positions = links["positions"]
        positions[primary] = [positions[primary][i] for i in index]
        for link in links.get("links", []):
            if primary in (link["left"], link["right"]):
                side = int(link["right"] == links["primary"])
                pairs = []
                for pair in link["pairs"]:
                    if pair[side] in index:
                        pair[side] = index[pair[side]]
                        pairs.append(pair)
                from collections import Counter

                x = Counter(i for i, _ in pairs)
                y = Counter(j for _, j in pairs)
                left, right = positions[link["left"]], positions[link["right"]]
                side_key = "right" if side else "left"
                duplicate_keys = {
                    tuple(row["values"].get(k) for k in link[side_key + "_on"])
                    for row in rows
                }
                link[side_key + "_duplicates"] = len(rows) - len(duplicate_keys)
                link.update(
                    pairs=pairs,
                    matched_pairs=len(pairs),
                    matched_left=len(x),
                    left_rows=len(left),
                    right_rows=len(right),
                    fanout=max(x.values(), default=0),
                    orphan_left=len(left) - len(x),
                    orphan_right=len(right) - len(y),
                    coverage=len(x) / len(left) if left else 0,
                    examples=[[left[i], right[j]] for i, j in pairs[:5]],
                )
    return views, links
