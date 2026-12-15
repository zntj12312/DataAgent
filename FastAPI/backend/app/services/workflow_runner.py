"""Lease-fenced extraction and immutable standard dataset publication."""

import json
import logging
from collections import defaultdict
from hashlib import sha256
from threading import Event
from typing import Any
from uuid import UUID, uuid4, uuid5

from sqlmodel import Session, col, select

from app.core.config import settings
from app.core.db import database_now, engine
from app.core.observability import exception_event
from app.models import Dataset
from app.schemas.workflow_documents import DocumentParseResult, ExtractionSchema
from app.services.cleaning_storage import CleaningFailure
from app.services.dataset_csv import InvalidCSV, inspect_csv
from app.services.dataset_storage import LocalDatasetStorage, owned_file
from app.services.document_evidence import EvidenceError, EvidenceIndex
from app.services.execution_lease import LeaseLost, WorkflowLease
from app.services.report_requirements import projection
from app.services.workflow_context import advance_revision, read_revision
from app.services.workflow_extraction import (
    ExtractionOutcome,
    direct_csv_mapping,
    prepare_catalog,
    validated_records,
)
from app.services.workflow_gateway import GatewayFailure, P1Gateway
from app.services.workflow_progress import publish_progress
from app.services.workflow_records import materialize_selection, version_sources
from app.services.workflow_storage import (
    ARTIFACT_LIMIT,
    DOCUMENT_LIMIT,
    artifact_file,
    checked_bytes,
    document_file,
    publish_bytes,
    storage_root,
)
from app.workflow_models import (
    DataVersion,
    Extraction,
    ExtractionRecord,
    ExtractionSource,
    ExtractionVersion,
    SourceDocument,
    WorkflowArtifact,
    WorkflowJob,
    WorkflowRun,
)

logger = logging.getLogger(__name__)
VERSION_RESULTS = {"ready", "confirmed"}
PUBLIC_ERRORS = {
    "empty_extraction",
    "legacy_extraction_pending",
    "snapshot_version_mismatch",
    "csv_fast_path_schema_mismatch",
    "empty_dataset",
    "required_value_missing",
    "unresolved_conflict",
    "unresolved_review",
    "source_unavailable",
    "schema_mismatch",
    "gateway_deadline",
    "gateway_unavailable",
    "gateway_submit_unconfirmed",
    "gateway_extraction_failed",
    "context_budget",
    "dataset_budget",
    "parser_cleanup_unconfirmed",
    "gateway_cleanup_unconfirmed",
}


def locked_workflow(session: Session, job: WorkflowJob) -> WorkflowRun:
    workflow = session.get(WorkflowRun, job.workflow_id, with_for_update=True)
    if workflow is None or workflow.user_id != job.user_id:
        raise EvidenceError("workflow_context_missing")
    return workflow


def finish(
    session: Session,
    job: WorkflowJob,
    workflow: WorkflowRun,
    status: str,
    failure: str | None = None,
) -> WorkflowJob:
    job.status = status
    job.failure_code = failure
    job.finished_at = database_now(session)
    if failure:
        workflow.status = (
            "needs_review" if failure == "analysis_needs_review" else "failed"
        )
    session.add(job)
    session.add(workflow)
    session.flush()
    if (
        status == "succeeded"
        and workflow.status == "succeeded"
        and job.phase in {"publish", "analysis"}
    ):
        from app.services.delivery_flow import handoff

        handoff(session, workflow, job)
        session.flush()
    session.expunge(job)
    session.commit()
    return job


def persist_remote(
    lease: WorkflowLease,
    *,
    step: str,
    hold: bool,
    run_id: UUID | None = None,
    document_id: UUID | None = None,
) -> None:
    with Session(engine) as session:
        job = lease.lock(session)
        job.gateway_thread_id = job.id
        if run_id is not None:
            job.gateway_run_id = run_id
        job.remote_intent = {
            "step": step,
            "document_id": str(document_id) if document_id else None,
        }
        job.remote_capacity_held = hold
        session.add(job)
        session.commit()


def saved_parse(
    job: WorkflowJob,
    document_id: UUID,
) -> DocumentParseResult | None:
    with Session(engine) as session:
        artifact = session.exec(
            select(WorkflowArtifact)
            .where(
                col(WorkflowArtifact.job_id) == job.id,
                col(WorkflowArtifact.user_id) == job.user_id,
                col(WorkflowArtifact.document_id) == document_id,
                col(WorkflowArtifact.kind) == "document_parse",
            )
            .order_by(col(WorkflowArtifact.generation).desc())
            .limit(1)
        ).first()
        if artifact is None:
            return None
        target = artifact_file(job.user_id, artifact.id)
        if artifact.storage_key != target.key:
            raise EvidenceError("source_unavailable")
        return DocumentParseResult.model_validate_json(
            checked_bytes(target, artifact.sha256, ARTIFACT_LIMIT)
        )


def save_parse(
    lease: WorkflowLease,
    source_id: UUID,
    result: DocumentParseResult,
) -> None:
    encoded = result.model_dump_json().encode()
    with Session(engine) as session:
        try:
            job = lease.lock(session)
        except LeaseLost:
            from app.services.workflow_cancel import confirm_parser_cancellation

            confirm_parser_cancellation(session, lease, result.document_id)
            raise
        source = session.get(ExtractionSource, source_id, with_for_update=True)
        if (
            source is None
            or source.user_id != job.user_id
            or source.document_id != result.document_id
        ):
            raise EvidenceError("source_unavailable")
        artifact_id = uuid4()
        target = artifact_file(job.user_id, artifact_id)
        digest = publish_bytes(target, encoded, ARTIFACT_LIMIT)
        session.add(
            WorkflowArtifact(
                id=artifact_id,
                user_id=job.user_id,
                job_id=job.id,
                generation=job.generation,
                document_id=source.document_id,
                kind="document_parse",
                media_type="application/json",
                storage_key=target.key,
                size_bytes=len(encoded),
                sha256=digest,
            )
        )
        source.parse_status = result.parse_status
        source.parser_version = result.parser_version
        source.warnings = result.warnings
        job.remote_intent = {"step": "parse_complete"}
        job.remote_capacity_held = False
        session.add(source)
        session.add(job)
        session.commit()


def parse_sources(
    lease: WorkflowLease,
    gateway: P1Gateway,
    job: WorkflowJob,
    inputs: list[tuple[ExtractionSource, SourceDocument]],
    *,
    batch: bool = False,
    paged: bool = False,
) -> list[DocumentParseResult]:
    from app.schemas.workflow_requests import DOCUMENT_PAGE_SIZE

    if len(inputs) > DOCUMENT_PAGE_SIZE:
        # Account for the entire version (including completed pages on recovery).
        if sum(doc.size_bytes for _, doc in inputs) > DOCUMENT_LIMIT:
            raise EvidenceError("dataset_budget")
        results = []
        size = cells = 0
        for start in range(0, len(inputs), DOCUMENT_PAGE_SIZE):
            page = inputs[start : start + DOCUMENT_PAGE_SIZE]
            parsed = parse_sources(lease, gateway, job, page, batch=batch, paged=True)
            if len(parsed) != len(page):
                raise EvidenceError("source_unavailable")
            for result in parsed:
                size += len(result.model_dump_json().encode())
                count = result.document_metadata.get("cells", 0)
                if type(count) is not int or count < 0:
                    raise EvidenceError("dataset_budget")
                cells += count
                if size > 3 * 1024 * 1024 or cells > 150_000:
                    raise EvidenceError("dataset_budget")
            results.extend(parsed)
        return results
    if batch or paged:
        cached = {doc.id: saved_parse(job, doc.id) for _, doc in inputs}
        pending = [(src, doc) for src, doc in inputs if cached[doc.id] is None]
        if pending:

            def streams():
                total = 0
                for source, doc in pending:
                    path = document_file(job.user_id, doc.id, doc.document_type)
                    if path.key != doc.storage_key or source.input_sha256 != doc.sha256:
                        raise EvidenceError("source_unavailable")
                    raw = checked_bytes(path, doc.sha256, DOCUMENT_LIMIT)
                    total += len(raw)
                    if total > DOCUMENT_LIMIT:
                        raise EvidenceError("dataset_budget")
                    yield doc, raw

            persist_remote(
                lease, step="parse_pending", hold=True, document_id=pending[0][1].id
            )
            parsed_batch = gateway.parse_batch(streams(), blocks=batch)
            for (source, doc), parsed_doc in zip(pending, parsed_batch, strict=True):
                save_parse(lease, source.id, parsed_doc)
                cached[doc.id] = parsed_doc
        return [result for _, doc in inputs if (result := cached[doc.id]) is not None]
    results = []
    for source, document in inputs:
        cached = saved_parse(job, document.id)
        if cached is not None:
            results.append(cached)
            continue
        target = document_file(job.user_id, document.id, document.document_type)
        if document.storage_key != target.key or source.input_sha256 != document.sha256:
            raise EvidenceError("source_unavailable")
        raw = checked_bytes(target, source.input_sha256, DOCUMENT_LIMIT)
        persist_remote(lease, step="parse_pending", hold=True, document_id=document.id)
        parsed = gateway.parse(document, raw)
        save_parse(lease, source.id, parsed)
        results.append(parsed)
    return results


def extract_workflow(
    lease: WorkflowLease,
    job: WorkflowJob,
    version_id: UUID,
    context: dict[str, Any],
) -> WorkflowJob:
    with Session(engine) as session:
        version = session.get(ExtractionVersion, version_id)
        if (
            version is None
            or version.user_id != job.user_id
            or version.status != "pending"
        ):
            raise EvidenceError("workflow_context_missing")
        inputs = list(version_sources(session, version, job.user_id))
    gateway = P1Gateway(job.user_id, job.id)
    with gateway.client:
        gateway.ensure_thread()
        delivery = None
        if context.get("delivery"):
            from app.services.delivery_flow import decide
            from app.services.report_content import ReportFailure
            from app.services.report_evidence import template_spec
            from app.services.report_requirements import make_binding

            delivery = decide(gateway, context, inputs)
            binding = None
            if delivery["purpose"] == "report" and not delivery["stop"]:
                with Session(engine) as session:
                    try:
                        _, confirmed = template_spec(
                            session, job.user_id, UUID(delivery["template"])
                        )
                        binding = make_binding(job.user_id, confirmed, context["goal"])
                    except ValueError, ReportFailure:
                        delivery["stop"] = "template_required"
            context = context | {"report_binding": binding, "delivery": delivery}
            if delivery["stop"]:
                with Session(engine) as session:
                    job = lease.lock(session)
                    workflow = locked_workflow(session, job)
                    version = session.get(
                        ExtractionVersion, version_id, with_for_update=True
                    )
                    if (
                        not version
                        or version.user_id != job.user_id
                        or version.status != "pending"
                    ):
                        raise EvidenceError("workflow_context_missing")
                    version.status = "needs_review"
                    session.add(version)
                    workflow.status = "needs_review"
                    advance_revision(
                        session,
                        workflow,
                        "review",
                        {"delivery": delivery, "next_action": "confirm_delivery"},
                        expected_revision=job.context_revision,
                    )
                    return finish(session, job, workflow, "succeeded")
        bundle = not context.get("target_schema") and not context.get("source_scope")
        if bundle and [str(doc.id) for _, doc in inputs] != context["document_ids"]:
            raise EvidenceError("source_unavailable")
        if bundle and (
            job.gateway_run_id
            or (job.remote_intent or {}).get("step") in {"submit_started", "run_bound"}
        ):
            # Never replace an in-flight legacy extraction with an automatic publication.
            raise EvidenceError("legacy_extraction_pending")
        batch = bundle and (
            len(inputs) > 1 or inputs[0][1].document_type != "csv" or not delivery
        )
        if batch:
            gateway.enable_batch_parse()
        source_scope = context.get("source_scope")
        catalog = None
        documents = parse_sources(lease, gateway, job, inputs, batch=batch)
        target_schema = (
            ExtractionSchema.model_validate(context["target_schema"])
            if context["target_schema"]
            else None
        )
        quick = False
        if delivery and not batch and not target_schema:
            from app.services.delivery_flow import import_schema

            target_schema = import_schema(documents)
            quick = target_schema is not None
        draft = None
        if bundle and not quick:
            from app.services.source_discovery import build, packet

            draft = build(packet(documents, inputs, blocks=batch), version_id)
        elif (quick or context.get("csv_fast_path")) and target_schema is not None:
            output = direct_csv_mapping(documents, target_schema)
            index = EvidenceIndex(documents)
        else:
            if source_scope and target_schema is not None:
                from app.services.source_bindings import catalog_for

                hashes = {
                    str(doc.id): doc.sha256
                    for src, doc in inputs
                    if src.input_sha256 == doc.sha256
                }
                catalog, preparation = catalog_for(
                    documents,
                    target_schema,
                    source_scope,
                    hashes,
                    context["goal"],
                    projection(context, job.user_id).get("report_requirements", []),
                    filenames={str(doc.id): doc.file_name for _, doc in inputs},
                )
            else:
                preparation, index = prepare_catalog(
                    context["goal"], documents, target_schema
                )
                preparation.update(projection(context, job.user_id))
            if (
                not source_scope
                and not preparation["tables"]
                and not preparation["fragments"]
            ):
                raise EvidenceError("empty_extraction")
            already_started = (job.remote_intent or {}).get("step") in {
                "submit_started",
                "run_bound",
            }
            if catalog is not None and catalog["gaps"]:
                outcome = {
                    "schema": preparation["schema"],
                    "candidates": [],
                    "table_mappings": [],
                }
            else:
                outcome = gateway.extract(
                    preparation,
                    job.gateway_run_id,
                    already_started,
                    lambda: persist_remote(lease, step="submit_started", hold=True),
                    lambda run_id: persist_remote(
                        lease, step="run_bound", hold=True, run_id=run_id
                    ),
                    lambda: persist_remote(lease, step="run_terminal", hold=False),
                )
            output = ExtractionOutcome.model_validate(outcome)
    source_binding = None
    if catalog is not None:
        from app.services.source_bindings import bind_sources, digest

        if output.extraction_schema != target_schema or output.candidates:
            raise EvidenceError("schema_mismatch")
        source_binding = bind_sources(
            catalog["requirements"], catalog, output.model_dump(mode="json")
        )
        records = source_binding.pop("records")
        source_binding["review"]["version_id"] = str(version_id)
        source_binding["sha256"] = digest(
            {k: v for k, v in source_binding.items() if k != "sha256"}
        )
    elif draft is not None:
        records = []
    else:
        records = validated_records(
            output, target_schema, documents, index, context["identity_fields"]
        )
    sources = {source.document_id: source.id for source, _ in inputs}
    sizes: dict[UUID, int] = defaultdict(int)
    with Session(engine) as session:
        job = lease.lock(session)
        workflow = locked_workflow(session, job)
        version = session.get(ExtractionVersion, version_id, with_for_update=True)
        if (
            version is None
            or version.user_id != job.user_id
            or version.status != "pending"
        ):
            raise EvidenceError("workflow_context_missing")
        extraction = session.get(
            Extraction, version.extraction_id, with_for_update=True
        )
        if (
            not extraction
            or extraction.user_id != job.user_id
            or extraction.workflow_id != workflow.id
        ):
            raise EvidenceError("workflow_context_missing")
        for record in records:
            values = record.model_dump(
                mode="json",
                exclude={"id", "document_id", "logical_record_id"},
            )
            sizes[record.logical_record_id] += (
                len(record.model_dump_json().encode()) + 96
            )
            if sizes[record.logical_record_id] > 480 * 1024:
                raise EvidenceError("dataset_budget")
            session.add(
                ExtractionRecord(
                    id=uuid5(version.id, str(record.id)),
                    user_id=job.user_id,
                    extraction_version_id=version.id,
                    extraction_source_id=sources[record.document_id],
                    logical_record_id=str(record.logical_record_id),
                    **values,
                )
            )
        if draft is not None:
            from app.services.source_snapshot import persist

            persist(session, job, version, draft)
        else:
            version.schema_definition = output.extraction_schema.model_dump(
                mode="json"
            ) | ({"source_binding": source_binding} if source_binding else {})
        version.status = "ready"
        extraction.active_version_id = version.id
        workflow.status = "needs_review"
        guided = {}
        if delivery:
            from app.services.delivery_flow import exact_table

            guided = {
                "delivery": delivery | {"next": "analysis"},
                "report_binding": context.get("report_binding"),
            }
        if (draft is not None and not draft["review"]["blockers"]) or (
            quick and delivery and exact_table(documents, output, records)
        ):
            from app.api.routes.workflows import enqueue

            confirmation = {
                "accepted_record_ids": None,
                "resolutions": {},
                "accept_failed_sources": False,
                "request_key": f"delivery-{job.id}",
            }
            if draft is not None:
                confirmation["review_sha256"] = version.schema_definition[
                    "source_snapshot"
                ]["sha256"]
            session.add(version)
            session.flush()
            try:
                materialize_selection(session, version, confirmation)
            except EvidenceError:
                if draft is not None:
                    raise  # No manual override of a broken source snapshot.
            else:
                version.status = "confirmed"
                version.confirmed_at = database_now(session)
                version.confirmation = confirmation
                session.add(version)
                workflow.status = "queued"
                advance_revision(
                    session,
                    workflow,
                    "publish",
                    guided
                    | {
                        "record_count": draft["review"]["row_count"]
                        if draft
                        else len(sizes),
                        "next_action": "build_standard_csv",
                    },
                    expected_revision=job.context_revision,
                )
                enqueue(session, workflow, "publish")
                return finish(session, job, workflow, "succeeded")
        advance_revision(
            session,
            workflow,
            "review",
            {
                **guided,
                "next_action": "confirm_extraction",
                "extraction_version_id": str(version.id),
                "record_count": draft["review"]["row_count"] if draft else len(sizes),
            },
            expected_revision=job.context_revision,
        )
        return finish(session, job, workflow, "succeeded")


def publish_workflow(
    lease: WorkflowLease, job: WorkflowJob, version_id: UUID
) -> WorkflowJob:
    with Session(engine) as session:
        version = session.get(ExtractionVersion, version_id)
        if (
            version is None
            or version.user_id != job.user_id
            or not version.confirmation
        ):
            raise EvidenceError("workflow_context_missing")
        content, lineage = materialize_selection(session, version, version.confirmation)
        quality_data = {}
        published_schema = version.schema_definition
        if "source_binding" in version.schema_definition:
            from app.services.source_bindings import bound_schema, reviewed

            draft = version.schema_definition["source_binding"]
            quality_data = reviewed(draft, version.confirmation)
            published_schema = bound_schema(draft, quality_data)
        elif "source_snapshot" in version.schema_definition:
            published_schema = {"fields": version.schema_definition["fields"]}
            from app.services.source_snapshot import quality

            quality_data = quality(
                session, version, version_sources(session, version, job.user_id)
            )
    dataset_id, data_id = uuid4(), uuid4()
    dataset_file = LocalDatasetStorage(settings.DATASET_STORAGE_ROOT).dataset(
        job.user_id, dataset_id
    )
    lineage_file = owned_file(storage_root("lineage"), job.user_id, data_id, ".json")
    lineage_bytes = json.dumps(
        lineage, ensure_ascii=False, separators=(",", ":")
    ).encode()
    if len(lineage_bytes) > DOCUMENT_LIMIT:
        raise EvidenceError("dataset_budget")
    publish_bytes(dataset_file, content, DOCUMENT_LIMIT)
    try:
        metadata = inspect_csv(dataset_file.live)
        publish_bytes(lineage_file, lineage_bytes, DOCUMENT_LIMIT)
    except InvalidCSV, OSError, ValueError:
        dataset_file.discard_upload()
        lineage_file.discard_upload()
        raise

    with Session(engine) as session:
        try:
            job = lease.lock(session)
            workflow = locked_workflow(session, job)
            version = session.get(ExtractionVersion, version_id)
            if (
                version is None
                or version.user_id != job.user_id
                or version.status != "confirmed"
            ):
                raise EvidenceError("workflow_context_missing")
            session.add(
                Dataset(
                    id=dataset_id,
                    user_id=job.user_id,
                    file_name="standardized.csv",
                    file_path=dataset_file.key,
                    file_size=len(content),
                    file_metadata=metadata.model_dump(mode="json"),
                )
            )
            session.flush()
            session.add(
                DataVersion(
                    id=data_id,
                    user_id=job.user_id,
                    extraction_version_id=version_id,
                    dataset_id=dataset_id,
                    schema_definition=published_schema,
                    quality_json=quality_data,
                    row_count=len(lineage),
                    content_sha256=sha256(content).hexdigest(),
                    storage_key=dataset_file.key,
                    lineage_key=lineage_file.key,
                    lineage_sha256=sha256(lineage_bytes).hexdigest(),
                )
            )
            workflow.status = "succeeded"
            advance_revision(
                session,
                workflow,
                "complete",
                {
                    "next_action": None,
                    "data_version_id": str(data_id),
                    "dataset_id": str(dataset_id),
                },
                expected_revision=job.context_revision,
            )
        except Exception:
            session.rollback()
            dataset_file.discard_upload()
            lineage_file.discard_upload()
            raise
        # If the commit acknowledgement is lost the referenced files remain available.
        return finish(session, job, workflow, "succeeded")


def reconcile_released_capacity(stop: Event) -> None:
    from app.services.workflow_cancel import reconcile_cancellations, remote_release

    reconcile_cancellations(stop)
    with Session(engine) as session:
        held = session.exec(
            select(WorkflowJob)
            .where(
                col(WorkflowJob.status).in_(("failed", "cancelled")),
                col(WorkflowJob.remote_capacity_held).is_(True),
                col(WorkflowJob.phase) == "extract",
            )
            .order_by(col(WorkflowJob.finished_at))
            .limit(8)
        ).all()
    for receipt in held:
        if stop.is_set():
            return
        if receipt.gateway_thread_id is None or receipt.gateway_thread_id != receipt.id:
            continue
        try:
            resolved = receipt.gateway_run_id
            if resolved is None:
                if receipt.phase != "extract":
                    continue
                released, resolved, _ = remote_release(receipt)
                if not released:
                    continue
            else:
                gateway = P1Gateway(receipt.user_id, receipt.gateway_thread_id)
                with gateway.client:
                    run_url = "/api" + gateway.thread + f"/runs/{resolved}"
                    current = gateway.request("GET", run_url, read_timeout=2)
                    if (
                        not gateway.confirm_terminal_release(current, resolved)
                        or not gateway.retire_parser()
                    ):
                        continue
        except GatewayFailure, KeyError:
            continue
        with Session(engine) as session:
            job = session.get(WorkflowJob, receipt.id, with_for_update=True)
            if (
                job is not None
                and job.status in {"failed", "cancelled"}
                and job.generation == receipt.generation
                and job.user_id == receipt.user_id
                and job.gateway_thread_id == receipt.gateway_thread_id
                and job.remote_intent == receipt.remote_intent
                and job.gateway_run_id == receipt.gateway_run_id
                and job.remote_capacity_held
            ):
                job.gateway_run_id = resolved
                job.remote_capacity_held = False
                session.add(job)
                session.commit()

    if settings.CLEANING_ENABLED and not stop.is_set():
        from app.services.cleaning_runner import reconcile_cleaning_capacity

        reconcile_cleaning_capacity(stop)

    if settings.ANALYSIS_WORKFLOWS_ENABLED and not stop.is_set():
        from app.services.analysis_runner import reconcile_analysis_capacity

        reconcile_analysis_capacity(stop)

    if settings.REPORT_WORKFLOWS_ENABLED and not stop.is_set():
        from app.services.report_runner import reconcile_report_capacity

        reconcile_report_capacity(stop)


def run_workflow_job(lease: WorkflowLease) -> None:
    job = None
    try:
        with Session(engine) as session:
            job = lease.lock(session)
            revision = read_revision(
                session, job.user_id, job.workflow_id, job.context_revision
            )
            if revision is None:
                raise EvidenceError("workflow_context_missing")
            context = revision.context_json
        publish_progress(job, "task_started")
        if job.phase in {"report_template", "report"}:
            from app.services.report_runner import run_report_job

            finished = run_report_job(lease, job, context)
        elif job.phase == "analysis":
            from app.services.analysis_runner import AnalysisFailure, run_analysis

            if not settings.ANALYSIS_WORKFLOWS_ENABLED:
                raise AnalysisFailure("analysis_disabled")
            finished = run_analysis(lease, job, context)
        elif job.phase in {"clean_preview", "clean_execute"}:
            if not settings.CLEANING_ENABLED:
                raise CleaningFailure("cleaning_disabled")
            from app.services.cleaning_runner import run_cleaning

            finished = run_cleaning(lease, job, context)
        else:
            version = UUID(context["extraction_version_id"])
            finished = (
                extract_workflow(lease, job, version, context)
                if job.phase == "extract"
                else publish_workflow(lease, job, version)
            )
    except LeaseLost:
        return
    except Exception as error:
        reason = (
            str(error)
            if isinstance(error, (CleaningFailure, EvidenceError, GatewayFailure))
            else ""
        )
        if isinstance(error, CleaningFailure):
            from app.services.cleaning_runner import SAFE_FAILURES

            allowed = PUBLIC_ERRORS | SAFE_FAILURES
        else:
            allowed = PUBLIC_ERRORS
        if job is not None and job.phase == "analysis":
            from app.services.analysis_runner import PUBLIC_ERRORS as ANALYSIS_ERRORS
            from app.services.analysis_runner import AnalysisFailure

            if isinstance(error, (GatewayFailure, AnalysisFailure)):
                reason = str(error)
                allowed = allowed | ANALYSIS_ERRORS
        code = reason if reason in allowed else "workflow_processing_failed"
        exception_event(logger, "workflow_job_failed", error, task_id=lease.job_id)
        try:
            with Session(engine) as session:
                job = lease.lock(session)
                finished = finish(
                    session, job, locked_workflow(session, job), "failed", code
                )
        except LeaseLost:
            return
    publish_progress(finished, f"task_{finished.status}")
