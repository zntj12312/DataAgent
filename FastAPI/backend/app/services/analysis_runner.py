"""Reconcile P3 attempts and persist plan and submission receipts."""

import base64
import binascii
import logging
import re
import struct
from dataclasses import dataclass
from hashlib import sha256
from threading import Event
from uuid import UUID, uuid5

from sqlmodel import Session, col, select

from app.analysis_models import (
    AnalysisClaim,
    AnalysisPlan,
    AnalysisPlanVersion,
    ClaimVerification,
    submitted,
)
from app.cleaning_models import ExecutionAttempt
from app.core.db import database_now, engine
from app.schemas.analysis_workflow import (
    AnalysisRequest,
    ClaimPayload,
    MetricScope,
    assert_scope,
)
from app.schemas.workflow_documents import ExtractionSchema
from app.services.analysis_gateway import TERMINAL, WIRE_LIMIT, AnalysisGateway
from app.services.analysis_sources import verified_facts
from app.services.cleaning_runner import staged
from app.services.cleaning_storage import digest, source_snapshot, wire
from app.services.dataset_storage import DatasetFile, owned_file
from app.services.execution_lease import LeaseLost, WorkflowLease
from app.services.report_requirements import projection
from app.services.source_discovery import BUNDLE
from app.services.workflow_context import advance_revision, analysis_steps, input_steps
from app.services.workflow_gateway import GatewayFailure
from app.services.workflow_progress import publish_progress
from app.services.workflow_storage import artifact_file, storage_root
from app.workflow_models import DataVersion, WorkflowArtifact, WorkflowJob

ARTIFACT_MODE = "model-cli.v2"
CLI_MODES = ("model-cli.v1", ARTIFACT_MODE)
LIMIT = 192 * 1024
ARTIFACT_LIMIT = 512 * 1024
SCOPE_KEYS = (
    "metric_definitions",
    "dimensions",
    "filters",
    "time_range",
    "assumptions",
    "expected_outputs",
)
LOGGER = logging.getLogger(__name__)


class AnalysisFailure(ValueError):
    """P3 failure with stable business taxonomy."""


MODEL_FAILURES = {
    "model_call_uncertain": "analysis_model_uncertain",
    "model_connect_failed": "analysis_model_connect_failed",
    "model_delivery_uncertain": "analysis_model_delivery_uncertain",
    "model_response_interrupted": "analysis_model_response_interrupted",
    **{
        f"model_http_{status}": f"analysis_model_http_{status}"
        for status in (401, 402, 403, 429, 500, 502, 503, 504)
    },
}

PUBLIC_ERRORS = {
    *MODEL_FAILURES.values(),
    "analysis_incomplete",
    "analysis_budget_exhausted",
    "analysis_receipt_invalid",
    "analysis_context_invalid",
    "analysis_input_limit",
    "analysis_submission_uncertain",
    "analysis_run_mismatch",
    "analysis_thread_mismatch",
    "analysis_cleanup_unconfirmed",
    "analysis_disabled",
    "analysis_unavailable",
}


@dataclass(frozen=True)
class Artifact:
    id: UUID
    kind: str
    media: str
    file: DatasetFile
    raw: bytes


def artifact(
    owner: UUID, key: UUID, kind: str, raw: bytes, media: str = "application/json"
) -> Artifact:
    if len(raw) > (ARTIFACT_LIMIT if kind == "analysis_verification" else LIMIT):
        raise AnalysisFailure("analysis_receipt_invalid")
    suffix = {"image/png": ".png", "text/plain": ".txt"}.get(media)
    path = (
        owned_file(storage_root("artifacts"), owner, key, suffix)
        if suffix
        else artifact_file(owner, key)
    )
    return Artifact(key, kind, media, path, raw)


def png(raw_b64: str) -> bytes:
    try:
        raw = base64.b64decode(raw_b64, validate=True)
    except ValueError, binascii.Error:
        raise AnalysisFailure("analysis_receipt_invalid") from None
    if (
        len(raw) > LIMIT
        or len(raw) < 40
        or not raw.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    ):
        raise AnalysisFailure("analysis_receipt_invalid")
    width, height = struct.unpack("!II", raw[16:24])
    if not (1 <= width <= 2000 and 1 <= height <= 2000 and raw[-8:-4] == b"IEND"):
        raise AnalysisFailure("analysis_receipt_invalid")
    return raw


def optional_digest(value: object) -> str | None:
    return (
        value
        if isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)
        else None
    )


def prepared(job: WorkflowJob, context: dict) -> tuple[dict, DataVersion]:
    with Session(engine) as session:
        source = session.get(DataVersion, UUID(context["source_data_version_id"]))
        scope = context["analysis_scope"]
        if source is None or source.user_id != job.user_id:
            raise AnalysisFailure("analysis_context_invalid")
        if (
            digest(
                {
                    "version": str(source.id),
                    "csv": source.content_sha256,
                    "lineage": source.lineage_sha256,
                    "scope": scope,
                }
            )
            != context["input_fingerprint"]
        ):
            raise AnalysisFailure("analysis_context_invalid")
        snapshot = source_snapshot(source)
        schema = snapshot.schema.model_dump(mode="json")
        views = {}
        source_links={}
        from app.services.cleaning_storage import original_version

        root = (
            original_version(session, source)
            if source.parent_version_id is not None
            else source
        )
        if root.quality_json.get("profile") == "report-v1":
            from app.services import source_bindings

            try:
                binding = source_bindings.check_version(session, root)
                if autonomous(scope):
                    baseline = (
                        source_snapshot(root) if root.id != source.id else snapshot
                    )
                    views = source_bindings.authorized_views(
                        source,
                        binding,
                        schema,
                        root.quality_json,
                        snapshot.rows,
                        baseline.rows,
                    )
            except ValueError:
                raise AnalysisFailure("analysis_context_invalid") from None
        elif root.quality_json.get("profile") in ("source-cli-v1", BUNDLE) and autonomous(scope):
            from app.services.source_snapshot import authorized_views
            try:
                views,source_links=authorized_views(session,root,source,snapshot.rows,schema)
            except ValueError:
                raise AnalysisFailure("analysis_context_invalid") from None
        review = {}
        if context.get("analysis_review_version") == 1 and autonomous(scope):
            from app.services.report_coverage import review_contract

            quality = root.quality_json or {}
            if source_links and quality.get("profile") == BUNDLE:
                quality = quality | {"tables": source_links["tables"]}
            elif source_links:
                quality = quality | {
                    "relations": [{k:v for k,v in link.items() if k!="pairs"} for link in source_links["links"]],
                    "tables":[t | {"rows":len(snapshot.rows)} if t["role"]=="primary" else t for t in quality["tables"]],
                }
            review = review_contract(context, quality, schema)
            history = input_steps(context)
            if quality.get("profile") == BUNDLE:
                from app.services.workflow_context import role_step
                history = [x for x in history if x["role"] != "EXTRACT"]
                history.insert(max(0, len(history)-1), role_step(
                    "EXTRACT", 1, "已解析",
                    f"{len(quality['files'])} 份资料，{len(quality['tables'])} 张原表，{quality['section_count']} 段原文。口径和关联待规划。",
                ))
            elif views:
                from app.services.workflow_context import role_step
                history.append(role_step("LINK",1,"已加载",f"{len(views)} 个授权关联视图"))
            review["workflow_steps"] = history
            if context.get("analysis_result_protocol") == ARTIFACT_MODE:
                review["result_protocol"] = ARTIFACT_MODE
        facts = verified_facts(session, source, scope["fact_refs"])
        facts = {
            ref: facts.get(ref, {"ref": ref, "status": "unverifiable"})
            for ref in scope["fact_refs"]
        }
        session.expunge(source)
    result = {
        "workflow_id": str(job.workflow_id),
        "job_id": str(job.id),
        "source_data_version_id": str(source.id),
        "input_sha256": source.content_sha256,
        "analysis_goal": context["analysis_goal"],
        **projection(context, job.user_id),
        **({"review_context": review} if review else {}),
        "scope": scope,
        "schema": schema,
        **({"views": views} if views else {}),
        **({"source_links": source_links} if source_links else {}),
        "rows": snapshot.rows,
        "facts": facts,
        # Older queued jobs still have the original key in their immutable revision.
        "budget": {
            ("submissions" if k == "verifications" else k): v
            for k, v in context["remaining_budget"].items()
        },
        **(
            {"batch_policy": context["analysis_batch_policy"]}
            if "analysis_batch_policy" in context
            else {}
        ),
    }
    if len(wire(result)) > WIRE_LIMIT:
        raise AnalysisFailure("analysis_input_limit")
    return result, source


def valid_complete(packet: dict, plans: list, claims: list) -> bool:
    if not plans:
        return False
    scope = packet["scope"]
    active = plans[-1].id
    if batches := plans[-1].definition.get("metric_batches"):
        latest = {
            row.claim["metric_id"]: (row, check)
            for row, check in claims
            if row.plan_version_id == active and row.claim_type != "fact"
        }
        bindings = {}
        for i, ids in enumerate(batches):
            batch_attempt = None
            for key in ids:
                if key not in latest:
                    return False
                row, check = latest[key]
                attempt = row.execution_attempt_id
                if plans[-1].definition.get("result_tables") or plans[-1].definition.get("verification_mode") in CLI_MODES:
                    if batch_attempt and batch_attempt != attempt:
                        return False
                    batch_attempt = attempt
                if (
                    not attempt
                    or not submitted(check)
                    or check.claim_id != row.id
                    or row.claim["evidence_refs"] != [str(attempt)]
                    or bindings.setdefault(attempt, i) != i
                ):
                    return False
    final = [
        row
        for row, check in claims
        if row.plan_version_id == active and submitted(check)
    ]
    active_chart = any(
        check.result.get("chart_artifact_id")
        for row, check in claims
        if row.plan_version_id == active and submitted(check)
    )
    metrics = (
        scope["metric_definitions"]
        if not autonomous(scope)
        else plans[-1].definition["metric_definitions"]
    )
    wanted_metrics = {item["id"] for item in metrics}
    wanted_facts = set(scope["fact_refs"])
    seen_metrics = {row.claim.get("metric_id") for row in final}
    fact_status = {
        ref: submitted(check)
        for row, check in claims
        if row.plan_version_id == active and row.claim_type == "fact"
        for ref in row.claim["evidence_refs"]
    }
    seen_facts = {ref for ref, status in fact_status.items() if status}
    return (
        bool(final)
        and wanted_metrics <= seen_metrics
        and wanted_facts <= seen_facts
        and ("chart" not in scope["expected_outputs"] or active_chart)
    )


def autonomous(scope: dict) -> bool:
    return not (scope["metric_definitions"] or scope["fact_refs"])


def _table_batches(definition: dict, width: int) -> list[list[str]]:
    """Rebuild whole-table batches. A wide table must never split across attempts."""
    tables = definition["result_tables"]
    narrative = definition.get("intent")
    if (
        not isinstance(tables, list)
        or not tables
        or not isinstance(narrative, str)
        or not narrative.strip()
        or len(narrative.encode()) > 65536
        or sha256(narrative.encode()).hexdigest() != definition.get("markdown_sha256")
        or type(definition.get("markdown_revision")) is not int
        or definition["markdown_revision"] < 1
    ):
        raise AnalysisFailure("analysis_receipt_invalid")
    batches: list[list[str]] = []
    names: set[str] = set()
    for table in tables:
        if not isinstance(table, dict) or set(table) != {"id", "by", "columns"}:
            raise AnalysisFailure("analysis_receipt_invalid")
        name, by, columns = table["id"], table["by"], table["columns"]
        if (
            not isinstance(columns, list)
            or not columns
            or not isinstance(by, list)
            or not all(isinstance(k, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", k)
                       for k in [name, *columns])
            or name in names
            or set(columns).intersection(by)
        ):
            raise AnalysisFailure("analysis_receipt_invalid")
        names.add(name)
        ids = [f"{name}.{k}" for k in columns]
        if any(definition.get("metric_scopes", {}).get(k, {}).get("dimensions", []) != by for k in ids):
            raise AnalysisFailure("analysis_receipt_invalid")
        if not batches or len(batches[-1]) + len(ids) > width:
            batches.append([])
        batches[-1].extend(ids)
    if [key for batch in batches for key in batch] != [
        m["id"] for m in definition["metric_definitions"]
    ]:
        raise AnalysisFailure("analysis_receipt_invalid")
    return batches


def _check_alignment(tables: list[dict], results: dict) -> None:
    for table in tables:
        name, by = table["id"], table["by"]
        columns = [f"{name}.{key}" for key in table["columns"]]
        if columns[0] not in results:
            continue
        expected = None
        for key in columns:
            values = results[key]
            if not by:
                if not isinstance(values, str):
                    raise AnalysisFailure("analysis_receipt_invalid")
                continue
            if not isinstance(values, list) or not values:
                raise AnalysisFailure("analysis_receipt_invalid")
            groups = []
            for point in values:
                if (not isinstance(point, dict) or not isinstance(point.get("groups"), dict)
                        or set(point["groups"]) != set(by) or point.get("period") is not None):
                    raise AnalysisFailure("analysis_receipt_invalid")
                groups.append(digest(point["groups"]))
            if len(groups) != len(set(groups)) or (expected is not None and expected != groups):
                raise AnalysisFailure("analysis_receipt_invalid")
            expected = groups


def check_plan_binding(packet: dict, definition: dict) -> None:
    original = packet["scope"]
    policy = packet.get("batch_policy")
    direct = definition.get("verification_mode") in CLI_MODES
    if "verification_mode" in definition and not direct:
        raise AnalysisFailure("analysis_receipt_invalid")
    if direct and (
        "result_tables" in definition
        or not isinstance(definition.get("intent"), str)
        or not definition["intent"].strip()
        or len(definition["intent"].encode()) > 65536
        or sha256(definition["intent"].encode()).hexdigest() != definition.get("markdown_sha256")
        or type(definition.get("markdown_revision")) is not int or definition["markdown_revision"] < 1
    ):
        raise AnalysisFailure("analysis_receipt_invalid")
    if {"draft_id", "markdown_sha256", "markdown_revision", "result_tables"} & definition.keys() and (
        not autonomous(original) or not policy or policy.get("version") != 2
        or (not direct and "result_tables" not in definition) or not packet.get("review_context")
    ):
        raise AnalysisFailure("analysis_receipt_invalid")
    if policy:
        metrics = definition["metric_definitions"]
        size = policy["size"]
        ids_ordered = [m["id"] for m in metrics]
        expected = (
            ([ids_ordered] if ids_ordered else None)
            if direct
            else _table_batches(definition, size)
            if "result_tables" in definition
            else [ids_ordered[i : i + size] for i in range(0, len(metrics), size)]
        )
        if (
            policy["version"] not in (1, 2)
            or definition.get("metric_batches") != expected
            or (
                policy["version"] == 1
                and (
                    expected is None
                    or len(expected) > packet["budget"]["executions"]
                    or len(metrics) + len(original["fact_refs"])
                    > packet["budget"]["submissions"]
                )
            )
        ):
            raise AnalysisFailure("analysis_receipt_invalid")
    elif "metric_batches" in definition:
        raise AnalysisFailure("analysis_receipt_invalid")
    if not autonomous(original):
        if definition.get("metric_scopes") or any(
            definition.get(key) != original.get(key) for key in SCOPE_KEYS
        ):
            raise AnalysisFailure("analysis_receipt_invalid")
        return
    if (
        definition["analysis_goal"] != packet["analysis_goal"]
        or definition["source_data_version_id"] != packet["source_data_version_id"]
        or definition["expected_outputs"] != original["expected_outputs"]
        or any(
            original[key] and definition[key] != original[key]
            for key in ("dimensions", "filters", "time_range", "assumptions")
        )
    ):
        raise AnalysisFailure("analysis_receipt_invalid")
    metrics = definition["metric_definitions"]
    ids = {metric["id"] for metric in metrics}
    overrides = definition.get("metric_scopes", {})
    if (not direct and not metrics) or len(ids) != len(metrics) or overrides.keys() - ids:
        raise AnalysisFailure("analysis_receipt_invalid")
    schema = ExtractionSchema.model_validate(packet["schema"])
    narrative = definition.get("intent")
    if narrative and (
        not isinstance(narrative, str)
        or not narrative.strip()
        or not packet.get("review_context")
        or (packet["review_context"].get("definitions") and definition.get("verification_mode") != ARTIFACT_MODE)
        or "chart" in original["expected_outputs"]
        or any(
            original.get(k) or definition.get(k)
            for k in ("dimensions", "time_range", "filters")
        )
        or not isinstance(definition.get("limitations"), list)
        or not all(isinstance(x, str) for x in definition["limitations"])
    ):
        raise AnalysisFailure("analysis_receipt_invalid")
    if definition.get("verification_mode") == ARTIFACT_MODE:
        from app.schemas.analysis_workflow import Metric

        if (packet["review_context"].get("result_protocol") != ARTIFACT_MODE or overrides
                or metrics != [Metric(id="analysis", method="artifact").model_dump(mode="json")]):
            raise AnalysisFailure("analysis_receipt_invalid")
        return
    for metric in metrics:
        scoped = MetricScope.model_validate(
            overrides.get(
                metric["id"],
                {
                    "dimensions": definition["dimensions"],
                    "time_range": definition["time_range"],
                },
            )
        ).model_dump(mode="json")
        if any(
            original[key] and scoped[key] != original[key]
            for key in ("dimensions", "time_range")
        ):
            raise AnalysisFailure("analysis_receipt_invalid")
        request = AnalysisRequest.model_validate(
            {
                "kind": "analysis",
                "source_data_version_id": packet["source_data_version_id"],
                "analysis_goal": packet["analysis_goal"],
                "metric_definitions": [metric],
                "filters": definition["filters"],
                "assumptions": definition["assumptions"],
                "expected_outputs": definition["expected_outputs"],
                **scoped,
            }
        )
        if narrative:
            # Only immutable authorized columns and result identities cross the boundary.
            # No presumed single-view reduction or method inference.
            output = request.metric_definitions[0]
            fields = {f.field_id for f in schema.fields}
            if (
                output.method != "open_python"
                or not output.parameters.get("definition")
                or request.time_range
                or set(output.input_fields()) - fields
                or (not direct and set(request.dimensions) - fields)
            ):
                raise AnalysisFailure("analysis_receipt_invalid")
        else:
            if metric.get("method") == "open_python":
                raise AnalysisFailure("analysis_receipt_invalid")
            assert_scope(request, schema)


def plan_rows(
    job: WorkflowJob,
    packet: dict,
    source: DataVersion,
    bundle: dict,
    plan: AnalysisPlan,
) -> list[AnalysisPlanVersion]:
    items = bundle["plans"]
    if len(items) > packet["budget"]["executions"] + 1:
        raise AnalysisFailure("analysis_receipt_invalid")
    plans = []
    for ordinal, row in enumerate(items, 1):
        definition = row["definition"]
        if row["plan_version"] != ordinal:
            raise AnalysisFailure("analysis_receipt_invalid")
        check_plan_binding(packet, definition)
        if "result_tables" in definition or definition.get("verification_mode") in CLI_MODES:
            sha = definition["markdown_sha256"]
            version = definition["markdown_revision"]
            source_id, source_sha = packet["source_data_version_id"], packet["input_sha256"]
            draft = str(uuid5(UUID(bundle["run_id"]), digest([source_id, source_sha, version, sha])))
            review = row.get("review") or {}
            basis = [source_id, source_sha, packet["review_context"], packet.get("report_requirements", [])]
            if (
                draft != definition.get("draft_id")
                or (definition.get("verification_mode") in CLI_MODES and draft != row["plan_version_id"])
                or review.get("decision") != "pass"
                or review.get("issues") != []
                or review.get("draft_fingerprint") != digest(
                    [*basis, draft, {"intent": definition["intent"], "markdown_sha256": sha}]
                )
                or review.get("plan_version_id") != row["plan_version_id"]
                or review.get("fingerprint") != digest([*basis, row["plan_version_id"], definition])
            ):
                raise AnalysisFailure("analysis_receipt_invalid")
        if len(wire(definition)) > 96 * 1024:
            raise AnalysisFailure("analysis_receipt_invalid")
        plans.append(
            AnalysisPlanVersion(
                id=UUID(row["plan_version_id"]),
                user_id=job.user_id,
                plan_id=plan.id,
                workflow_id=job.workflow_id,
                source_data_version_id=source.id,
                number=ordinal,
                definition=definition,
                plan_sha256=digest(definition),
            )
        )
    if len({row.id for row in plans}) != len(plans):
        raise AnalysisFailure("analysis_receipt_invalid")
    return plans


def attempt_rows(
    job: WorkflowJob,
    source: DataVersion,
    bundle: dict,
    allowed: dict[UUID, dict],
    budget: dict,
    files: list[Artifact],
) -> tuple[dict[UUID, ExecutionAttempt], dict[UUID, dict]]:
    attempts, candidates = {}, {}
    rows = bundle["attempts"]
    if len(rows) > budget["executions"]:
        raise AnalysisFailure("analysis_receipt_invalid")
    for ordinal, row in enumerate(rows, 1):
        version, attempt_id = UUID(row["plan_version_id"]), UUID(row["attempt_id"])
        if version not in allowed or attempt_id in attempts:
            raise AnalysisFailure("analysis_receipt_invalid")
        code, candidate = row["source"].encode(), row.get("candidate")
        code_digest = sha256(code).hexdigest()
        direct = allowed[version].get("verification_mode") in CLI_MODES
        if direct and candidate is not None and not allowed[version].get("metric_batches"):
            raise AnalysisFailure("analysis_receipt_invalid")
        if len(code) > (64 * 1024 if direct else 8192) or code_digest != row["code_sha256"] or not code.strip():
            raise AnalysisFailure("analysis_receipt_invalid")
        batches = allowed[version].get("metric_batches")
        if batches or direct:
            index = row.get("batch_index")
            if type(index) is not int or not 0 <= index < (len(batches) if batches else 1):
                raise AnalysisFailure("analysis_receipt_invalid")
            run_id = UUID(bundle["run_id"])
            ref = uuid5(run_id, f"code:{version}:{code_digest}:{index}")
            if str(ref) != row["code_ref"] or attempt_id != uuid5(
                run_id, f"execute:{version}:{ref}"
            ):
                raise AnalysisFailure("analysis_receipt_invalid")
            if candidate is not None and (
                not isinstance(candidate, dict)
                or not isinstance(candidate.get("results"), dict)
                or not batches
                or set(candidate["results"]) != set(batches[index])
            ):
                raise AnalysisFailure("analysis_receipt_invalid")
        if candidate is not None and allowed[version].get('result_tables'):
            _check_alignment(allowed[version]['result_tables'], candidate['results'])
        code_entry = artifact(
            job.user_id, uuid5(attempt_id, "code"), "analysis_code", code, "text/plain"
        )
        files.append(code_entry)
        candidate_entry = None
        if candidate is not None:
            if (
                not isinstance(candidate, dict)
                or set(candidate) != {"results"}
                or digest(candidate) != row["candidate_sha256"]
            ):
                raise AnalysisFailure("analysis_receipt_invalid")
            candidate_entry = artifact(
                job.user_id,
                uuid5(attempt_id, "candidate"),
                "analysis_candidate",
                wire(candidate),
            )
            files.append(candidate_entry)
            candidates[attempt_id] = candidate["results"]
        environment = row.get("environment")
        if environment is not None and (
            not isinstance(environment, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", environment)
        ):
            raise AnalysisFailure("analysis_receipt_invalid")
        status = row["status"]
        if status not in {"succeeded", "failed", "execution_uncertain"} or (
            (status == "succeeded") != (candidate_entry is not None)
        ):
            raise AnalysisFailure("analysis_receipt_invalid")
        attempts[attempt_id] = ExecutionAttempt(
            id=attempt_id,
            user_id=job.user_id,
            job_id=job.id,
            generation=job.generation,
            analysis_plan_version_id=version,
            attempt_number=ordinal,
            stage="analysis",
            status=status,
            failure_code=str(row.get("failure_code", ""))[:48] or None,
            input_sha256=source.content_sha256,
            environment=environment,
            executor_sha256=code_digest,
            code_id=code_entry.id,
            candidate_id=candidate_entry.id if candidate_entry else None,
        )
    return attempts, candidates


def claim_rows(
    job: WorkflowJob,
    source: DataVersion,
    packet: dict,
    bundle: dict,
    plans: list[AnalysisPlanVersion],
    attempts: dict[UUID, ExecutionAttempt],
    candidates: dict[UUID, dict],
    files: list[Artifact],
) -> list[tuple[AnalysisClaim, ClaimVerification]]:
    claims = []
    seen: set[UUID] = set()
    allowed = {row.id: row.definition for row in plans}
    if len(bundle["claims"]) > packet["budget"]["submissions"]:
        raise AnalysisFailure("analysis_receipt_invalid")
    for entry in bundle["claims"]:
        key, version = UUID(entry["claim_id"]), UUID(entry["plan_version_id"])
        if key in seen or version not in allowed:
            raise AnalysisFailure("analysis_receipt_invalid")
        seen.add(key)
        payload = ClaimPayload.model_validate(entry["claim"])
        if payload.source_dataset_version != source.id:
            raise AnalysisFailure("analysis_receipt_invalid")
        if (payload.claim_type == "analysis") != (allowed[version].get("verification_mode") == ARTIFACT_MODE):
            raise AnalysisFailure("analysis_receipt_invalid")
        if payload.claim_type == "analysis" and (not payload.formula or payload.formula.method != "artifact"
                or payload.metric_id != "analysis" or not isinstance(payload.value, str) or not payload.value.strip()
                or not entry.get("attempt_id") or payload.unit is not None):
            raise AnalysisFailure("analysis_receipt_invalid")
        raw = entry["receipt"]
        attempt_id = UUID(entry["attempt_id"]) if entry.get("attempt_id") else None
        run = UUID(bundle["run_id"])
        verification_id = uuid5(run, f"submission:{key}")
        body = payload.model_dump(mode="json")
        identity = [str(version), str(attempt_id), body]
        proof = digest([str(verification_id), *identity])
        method = "source" if payload.claim_type == "fact" else "execution"
        if (
            key != uuid5(run, "claim:" + digest(identity))
            or entry["receipt_id"] != str(verification_id)
            or raw.get("status") != "submitted"
            or raw.get("method") != method
            or raw.get("code") != "submission_recorded"
            or raw.get("evidence_sha256") != proof
            or set(raw) - {"status", "method", "code", "evidence_sha256", "chart_png"}
        ):
            raise AnalysisFailure("analysis_receipt_invalid")
        if payload.claim_type == "fact":
            refs = payload.evidence_refs
            if attempt_id or not refs or not set(refs) <= set(packet["scope"]["fact_refs"]):
                raise AnalysisFailure("analysis_receipt_invalid")
            for ref in refs:
                item = packet["facts"].get(ref, {})
                if not item.get("source_sha256") or item["value"] != payload.value or item["unit"] != payload.unit:
                    raise AnalysisFailure("analysis_receipt_invalid")
        else:
            definition = allowed[version]
            effective = definition | definition.get("metric_scopes", {}).get(payload.metric_id, {})
            approved = [m for m in definition["metric_definitions"] if m["id"] == payload.metric_id]
            if (
                not attempt_id or attempt_id not in attempts
                or attempts[attempt_id].analysis_plan_version_id != version
                or attempts[attempt_id].status != "succeeded"
                or not attempts[attempt_id].environment
                or payload.evidence_refs != [str(attempt_id)]
                or payload.metric_id not in candidates.get(attempt_id, {})
                or wire(candidates[attempt_id][payload.metric_id]) != wire(body["value"])
                or approved != [body["formula"]]
                or body["unit"] != approved[0].get("unit")
                or any(body[k] != effective[scope_key] for k, scope_key in (
                    ("group_by", "dimensions"), ("time_period", "time_range"), ("filters", "filters")
                ))
            ):
                raise AnalysisFailure("analysis_receipt_invalid")
        verdict = {k: v for k, v in raw.items() if k != "chart_png"}
        if payload.claim_type == "fact":
            verdict["evidence_locations"] = [
                {
                    key: descriptor[key]
                    for key in ("ref", "document_id", "source_sha256", "location")
                }
                for ref in payload.evidence_refs
                if (descriptor := packet["facts"].get(ref, {})).get("source_sha256")
            ]
        audited_claim = payload.model_dump(mode="json") | {
            "candidate_text": payload.claim_text,
            "claim_text": (
                "原始来源核对"
                if payload.claim_type == "fact"
                else "自主分析成果" if payload.claim_type == "analysis" else f"指标 {payload.metric_id} 的候选结论"
            ),
        }
        if chart_data := raw.get("chart_png"):
            if not attempt_id or "chart" not in allowed[version]["expected_outputs"]:
                raise AnalysisFailure("analysis_receipt_invalid")
            rendered = artifact(
                job.user_id,
                uuid5(verification_id, "chart"),
                "analysis_chart",
                png(chart_data),
                "image/png",
            )
            files.append(rendered)
            verdict["chart_artifact_id"] = str(rendered.id)
        verification_file = artifact(
            job.user_id,
            uuid5(verification_id, "verification"),
            "analysis_verification",
            wire(verdict),
        )
        files.append(verification_file)
        if attempt_id:
            attempts[attempt_id].verification_id = verification_file.id
        claims.append(
            (
                AnalysisClaim(
                    id=key,
                    user_id=job.user_id,
                    workflow_id=job.workflow_id,
                    plan_version_id=version,
                    source_data_version_id=source.id,
                    execution_attempt_id=attempt_id,
                    claim_type=payload.claim_type,
                    claim=audited_claim,
                ),
                ClaimVerification(
                    id=verification_id,
                    user_id=job.user_id,
                    claim_id=key,
                    ordinal=1,
                    status="needs_review",  # Existing storage enum. API exposes submitted.
                    method=method,
                    result=verdict,
                    evidence_sha256=proof,
                ),
            )
        )
    # The Gateway exports claims in submission order. Preserve each submission
    # but keep replaced batch evidence out of subsequent report snapshots.
    latest = {}
    for attempt in bundle["attempts"]:
        latest[(attempt["plan_version_id"], attempt.get("batch_index", 0))] = attempt["attempt_id"]
    current: dict[tuple[UUID, str], ClaimVerification] = {}
    for row, check in claims:
        if row.claim_type == "fact":
            continue
        metric = row.claim["metric_id"]
        batches = allowed[row.plan_version_id].get("metric_batches") or []
        index = next((i for i, ids in enumerate(batches) if metric in ids), 0)
        if latest.get((str(row.plan_version_id), index)) != str(row.execution_attempt_id):
            check.result = check.result | {"superseded": True}
        identity = (row.plan_version_id, metric)
        if previous := current.get(identity):
            previous.result = previous.result | {"superseded": True}
        current[identity] = check
    return claims


def pending_analysis(packet: dict, plans: list, claims: list, reason: str) -> dict:
    """Describe only the last plan and latest evidence. This never authorizes publication."""
    scope = packet["scope"]
    active = plans[-1] if plans else None
    metrics = (
        active.definition["metric_definitions"]
        if active
        else scope["metric_definitions"]
    )
    latest = {}
    facts = {}
    for row, check in claims:
        if not active or row.plan_version_id != active.id:
            continue
        valid = (
            check.claim_id == row.id
            and submitted(check)
            and not check.result.get("superseded")
        )
        if row.claim_type == "fact":
            for ref in row.claim["evidence_refs"]:
                facts[ref] = valid
        else:
            latest[row.claim["metric_id"]] = valid
    missing = [m["id"] for m in metrics if not latest.get(m["id"])]
    return {
        "version": packet["source_data_version_id"],
        "plan_id": str(active.id) if active else None,
        "reason": reason,
        "missing_metrics": missing,
        "submitted_count": len(metrics) - len(missing),
        "missing_facts": [ref for ref in scope["fact_refs"] if not facts.get(ref)],
    }


def clarification_question(usage: dict) -> str | None:
    """Only relay an explicit question, never provider diagnostics or the raw review."""
    text = usage.get("clarification")
    if (usage.get("stopped_reason") == "review_needs_clarification"
            and isinstance(text, str) and text.strip() and len(text.encode()) <= 8192):
        return text.strip()
    return None


def final_failure(complete: bool, stopped: object, remaining: dict) -> str | None:
    if complete:
        return None
    if isinstance(stopped, str) and stopped in MODEL_FAILURES:
        return MODEL_FAILURES[stopped]
    if stopped in (
        "model_budget_exhausted",
        "analysis_deadline_exceeded",
        "analysis_batch_budget_exhausted",
    ) or any(
        remaining.get(key) == 0
        for key in ("executions", "submissions", "model_calls", "seconds", "tokens")
    ):
        return "analysis_budget_exhausted"
    return "analysis_incomplete"


def persist(
    job: WorkflowJob,
    lease: WorkflowLease,
    packet: dict,
    source: DataVersion,
    context: dict,
    bundle: dict,
) -> WorkflowJob:
    from app.services.workflow_runner import finish, locked_workflow

    if any(
        packet[key] != bundle.get(key)
        for key in (
            "workflow_id",
            "job_id",
            "source_data_version_id",
            "input_sha256",
        )
    ):
        raise AnalysisFailure("analysis_receipt_invalid")
    files: list[Artifact] = []
    plan = AnalysisPlan(
        id=uuid5(job.id, "analysis-plan"),
        user_id=job.user_id,
        workflow_id=job.workflow_id,
        workflow_job_id=job.id,
        source_data_version_id=source.id,
        input_fingerprint=context["input_fingerprint"],
    )
    try:
        plans = plan_rows(job, packet, source, bundle, plan)
        attempts, candidates = attempt_rows(
            job,
            source,
            bundle,
            {item.id: item.definition for item in plans},
            packet["budget"],
            files,
        )
        claims = claim_rows(
            job, source, packet, bundle, plans, attempts, candidates, files
        )
    except KeyError, TypeError, ValueError, AttributeError:
        raise AnalysisFailure("analysis_receipt_invalid") from None
    plan.active_number = max(1, len(plans))
    complete = bundle.get("complete") is True and valid_complete(packet, plans, claims)
    evidence = {}
    verdict = None
    if packet.get("review_context"):
        from app.services.report_coverage import from_receipt

        evidence = from_receipt(packet, plans, claims)
        if plans:
            last = bundle["plans"][-1]
            review = last.get("review") or {}
            fp = digest(
                [
                    packet["source_data_version_id"],
                    packet["input_sha256"],
                    packet["review_context"],
                    packet.get("report_requirements", []),
                    last["plan_version_id"],
                    last["definition"],
                ]
            )
            if review and (
                review.get("fingerprint") != fp
                or review.get("plan_version_id") != last["plan_version_id"]
            ):
                raise AnalysisFailure("analysis_receipt_invalid")
            if claims or attempts:
                if review.get("decision") != "pass" or review.get("issues") != []:
                    raise AnalysisFailure("analysis_receipt_invalid")
            verdict = {
                k: review[k]
                for k in ("decision", "fingerprint", "plan_version_id")
                if k in review
            }
        complete = (
            complete
            and evidence["complete"]
            and bool(verdict and verdict.get("decision") == "pass")
        )
    usage = bundle.get("usage", {})
    remaining = bundle.get("remaining_budget", {})
    stopped = usage.get("stopped_reason")
    failure = final_failure(complete, stopped, remaining)
    pending = None
    if (
        not complete
        and (packet.get("batch_policy") or {}).get("version") == 2
        and (
            failure == "analysis_budget_exhausted" or stopped == "analysis_no_progress"
        )
    ):
        pending = pending_analysis(
            packet,
            plans,
            claims,
            "no_progress" if stopped == "analysis_no_progress" else "resource_limit",
        )
    clarification = not complete and (
        pending is not None
        or stopped in {"review_needs_clarification", "analysis_no_progress"}
        or bool(evidence and not evidence["complete"] and bundle.get("complete"))
    )
    if clarification:
        failure = "analysis_needs_review"
    if complete:
        publish_progress(job, "artifacts_validated")
    with staged([(item.file, item.raw, ARTIFACT_LIMIT if item.kind == "analysis_verification" else LIMIT) for item in files]) as paths:
        with Session(engine) as session:
            current = lease.lock(session)
            workflow = locked_workflow(session, current)
            if (
                current.remote_capacity_held
                or str(current.gateway_run_id) != bundle["run_id"]
            ):
                raise LeaseLost
            linked = []
            try:
                for item, (target, temp) in zip(files, paths, strict=True):
                    target.publish(temp)
                    linked.append(target)
                    session.add(
                        WorkflowArtifact(
                            id=item.id,
                            user_id=job.user_id,
                            job_id=job.id,
                            generation=current.generation,
                            kind=item.kind,
                            media_type=item.media,
                            storage_key=item.file.key,
                            size_bytes=len(item.raw),
                            sha256=sha256(item.raw).hexdigest(),
                        )
                    )
                if plans:
                    session.add(plan)
                    session.flush()
                    session.add_all(plans)
                    session.flush()
                for attempt in attempts.values():
                    attempt.finished_at = database_now(session)
                    session.add(attempt)
                session.flush()
                for claim, verification in claims:
                    session.add(claim)
                    session.flush()
                    session.add(verification)
                    session.flush()
                    claim.latest_verification_id = verification.id
                    claim.verification_status = verification.status
                    session.add(claim)
                workflow.status = (
                    "needs_review"
                    if clarification
                    else "succeeded"
                    if complete
                    else "failed"
                )
                changes = {
                    "analysis_steps": analysis_steps(packet, bundle, complete),
                    "analysis_coverage": evidence or None,
                    "analysis_pending": pending,
                    "analysis_question": clarification_question(usage) if clarification else None,
                    "plan_review": verdict,
                    "active_analysis_plan": str(plan.id) if plans else None,
                    "active_plan_version": str(plans[-1].id) if plans else None,
                    "execution_attempt_ref": next(
                        (str(key) for key in reversed(attempts)), None
                    ),
                    "code_ref": next(
                        (str(row.code_id) for row in reversed(list(attempts.values()))),
                        None,
                    ),
                    "claim_refs": [str(row.id) for row, _ in claims],
                    "verification_refs": [str(row.id) for _, row in claims],
                    "remaining_budget": remaining,
                    "last_committed_effect_id": str(job.id),
                    "analysis_stop_reason": stopped
                    if isinstance(stopped, str) and len(stopped) <= 48
                    else None,
                    "analysis_usage": {
                        key: value
                        for key, value in usage.items()
                        if isinstance(value, int) and 0 <= value
                        and (key == "tokens" or value <= 10_000_000)
                    },
                    "execution_metrics": [
                        {"attempt_id": row["attempt_id"], "wall_ms": row["wall_ms"]}
                        for row in bundle["attempts"]
                        if isinstance(row.get("wall_ms"), int)
                        and 0 <= row["wall_ms"] <= 120_000
                    ],
                    "failed_checks": [
                        *context.get("failed_checks", []),
                        *(
                            {"code": item.status, "verification_ref": str(item.id)}
                            for _, item in claims
                            if not submitted(item)
                        ),
                    ],
                    "expired_tool_outputs": [
                        {
                            "stage": "analysis",
                            "submitted": complete,
                            "claim_count": len(claims),
                        }
                    ],
                }
                advance_revision(
                    session,
                    workflow,
                    "analysis_done",
                    changes,
                    expected_revision=current.context_revision,
                )
                session.flush()
            except Exception:
                session.rollback()
                for target in linked:
                    target.discard_upload()
                raise
            return finish(
                session,
                current,
                workflow,
                "succeeded" if complete else "failed",
                failure,
            )


def run_analysis(lease: WorkflowLease, job: WorkflowJob, context: dict) -> WorkflowJob:
    from app.services.workflow_runner import persist_remote

    packet, source = prepared(job, context)
    gateway = AnalysisGateway(job.user_id, job.id)
    started = (job.remote_intent or {}).get("step") in {
        "analysis_submit",
        "analysis_run",
        "analysis_released",
    }
    with gateway.client:
        gateway.ensure_thread()
        bundle = gateway.analyze(
            packet,
            job.gateway_run_id,
            started,
            lambda: persist_remote(lease, step="analysis_submit", hold=True),
            lambda run: persist_remote(
                lease, step="analysis_run", hold=True, run_id=run
            ),
            lambda: persist_remote(lease, step="analysis_released", hold=False),
        )
    return persist(job, lease, packet, source, context, bundle)


def reconcile_analysis_capacity(stop: Event) -> None:
    with Session(engine) as session:
        pending = session.exec(
            select(WorkflowJob)
            .where(
                col(WorkflowJob.phase) == "analysis",
                col(WorkflowJob.status).in_(("failed", "cancelled")),
                col(WorkflowJob.remote_capacity_held).is_(True),
            )
            .order_by(col(WorkflowJob.finished_at))
            .limit(4)
        ).all()
    for job in pending:
        if stop.is_set():
            return
        try:
            gateway = AnalysisGateway(job.user_id, job.id)
            with gateway.client:
                remote = job.gateway_run_id or gateway.resolve_run()
                if gateway.get_status(remote) not in TERMINAL or not gateway.released(
                    remote
                ):
                    continue
        except GatewayFailure:
            continue
        with Session(engine) as session:
            current = session.get(WorkflowJob, job.id, with_for_update=True)
            if (
                current
                and current.generation == job.generation
                and current.status in {"failed", "cancelled"}
            ):
                current.remote_capacity_held = False
                current.gateway_run_id = remote
                session.add(current)
                session.commit()
