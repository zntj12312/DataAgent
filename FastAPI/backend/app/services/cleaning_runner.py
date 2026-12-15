"""Fenced P2 worker: frozen snapshots, private execution and verified publication."""

import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from threading import Event
from time import sleep
from typing import Any
from uuid import UUID, uuid5

from sqlmodel import Session, col, select

from app.cleaning_models import CleaningPlan, CleaningPlanVersion, ExecutionAttempt
from app.core.config import settings
from app.core.db import database_now, engine
from app.models import Dataset
from app.schemas.workflow_documents import ExtractionSchema
from app.services.cleaning_storage import (
    DATA_LIMIT,
    WIRE_LIMIT,
    CleaningFailure,
    Snapshot,
    clean_artifacts,
    digest,
    source_snapshot,
    wire,
)
from app.services.dataset_csv import inspect_csv
from app.services.dataset_storage import DatasetFile, LocalDatasetStorage, owned_file
from app.services.execution_lease import LeaseLost, WorkflowLease
from app.services.workflow_context import advance_revision
from app.services.workflow_gateway import GatewayFailure, P1Gateway
from app.services.workflow_storage import artifact_file, storage_root
from app.workflow_models import (
    DataVersion,
    WorkflowArtifact,
    WorkflowJob,
)

PHASES = {"clean_preview", "clean_execute"}
SAFE_FAILURES = {
    "cleaning_disabled",
    "cleaning_input_limit",
    "cleaning_source_missing",
    "cleaning_source_mismatch",
    "cleaning_output_limit",
    "cleaning_candidate_invalid",
    "cleaning_context_missing",
    "cleaning_preview_changed",
    "cleaning_validation_failed",
    "runner_cleanup_unconfirmed",
    "runner_candidate_failed",
    "runner_execution_timeout",
    "runner_output_limit",
    "runner_invalid_request",
    "runner_invalid_response",
    "runner_resource_limit",
    "runner_executor_unavailable",
}
RUNNER_CODE = "p2-fixed-cleaning-1"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Execution:
    source: DataVersion
    version: CleaningPlanVersion
    snapshot: Snapshot
    attempt_id: UUID
    gateway_receipt: dict[str, Any]


def prefix(thread_id: UUID, attempt: UUID) -> str:
    return f"/api/dataagent/v1/p2/threads/{thread_id}/attempts/{attempt}"


def retire(gateway: P1Gateway, job_id: UUID, attempt_id: UUID) -> bool:
    result = gateway.request(
        "POST", prefix(job_id, attempt_id) + "/retire", max_bytes=1024, read_timeout=4
    )
    return (
        isinstance(result, dict)
        and result.get("attempt_id") == str(attempt_id)
        and result.get("released") is True
    )


def prior_attempt(job: WorkflowJob) -> UUID | None:
    intent = job.remote_intent or {}
    if intent.get("step") not in {"cleaning_pending", "cleaning_complete"}:
        return None
    try:
        return UUID(intent["attempt_id"])
    except TypeError, KeyError, ValueError:
        return None


def load_plan(
    session: Session, job: WorkflowJob, context: dict[str, Any], *, lock: bool = False
) -> tuple[CleaningPlanVersion, DataVersion]:
    try:
        expected = UUID(context["cleaning_plan_version_id"])
    except TypeError, KeyError, ValueError:
        raise CleaningFailure("cleaning_context_missing") from None
    version = session.get(CleaningPlanVersion, expected, with_for_update=lock)
    if (
        version is None
        or version.user_id != job.user_id
        or context.get("cleaning_plan_hash") != version.plan_sha256
    ):
        raise CleaningFailure("cleaning_context_missing")
    plan = session.get(CleaningPlan, version.plan_id)
    authorized_job = (
        version.preview_job_id
        if job.phase == "clean_preview"
        else version.execute_job_id
    )
    if (
        plan is None
        or plan.user_id != job.user_id
        or plan.workflow_id != job.workflow_id
        or plan.active_number != version.number
        or authorized_job != job.id
    ):
        raise CleaningFailure("cleaning_context_missing")
    source = session.get(DataVersion, plan.input_data_version_id)
    if (
        source is None
        or source.user_id != job.user_id
        or source.content_sha256 != version.input_sha256
    ):
        raise CleaningFailure("cleaning_source_mismatch")
    if job.phase == "clean_execute" and (
        version.confirmed_at is None
        or (version.risk_level == "high" and not version.approved_high_risk)
        or not version.preview_fingerprint
        or (version.preview or {}).get("passed") is not True
    ):
        raise CleaningFailure("cleaning_context_missing")
    return version, source


def close_old_attempt(session: Session, previous: UUID) -> None:
    row = session.get(ExecutionAttempt, previous, with_for_update=True)
    if row and row.status == "running":
        row.status = "superseded"
        row.failure_code = "worker_attempt_superseded"
        row.finished_at = database_now(session)
        session.add(row)


def reserve_attempt(
    lease: WorkflowLease,
    version: CleaningPlanVersion,
    attempt_id: UUID,
    previous: UUID | None,
) -> None:
    with Session(engine) as session:
        current = lease.lock(session)
        if previous is not None:
            close_old_attempt(session, previous)
        current.remote_capacity_held = True
        current.gateway_thread_id = current.id
        current.remote_intent = {
            "step": "cleaning_pending",
            "attempt_id": str(attempt_id),
        }
        session.add(current)
        session.add(
            ExecutionAttempt(
                id=attempt_id,
                user_id=current.user_id,
                job_id=current.id,
                plan_version_id=version.id,
                generation=current.generation,
                stage=current.phase,
                input_sha256=version.input_sha256,
                executor_sha256=digest(RUNNER_CODE),
            )
        )
        session.commit()


def mark_released(lease: WorkflowLease, attempt_id: UUID, image: str) -> None:
    with Session(engine) as session:
        current = lease.lock(session)
        row = session.get(ExecutionAttempt, attempt_id, with_for_update=True)
        if (
            row is None
            or row.generation != current.generation
            or prior_attempt(current) != attempt_id
        ):
            raise LeaseLost
        current.remote_capacity_held = False
        current.remote_intent = {
            "step": "cleaning_complete",
            "attempt_id": str(attempt_id),
        }
        row.environment = f"{RUNNER_CODE}@{image}"
        row.executor_sha256 = digest({"executor": RUNNER_CODE, "image": image})
        session.add(current)
        session.add(row)
        session.commit()


def record_failure(lease: WorkflowLease, attempt_id: UUID, code: str) -> None:
    with Session(engine) as session:
        current = lease.lock(session)
        row = session.get(ExecutionAttempt, attempt_id, with_for_update=True)
        if row and row.generation == current.generation and row.status == "running":
            row.status = "failed"
            row.failure_code = code
            row.finished_at = database_now(session)
            session.add(row)
            session.commit()


def execute(
    lease: WorkflowLease, job: WorkflowJob, context: dict[str, Any], attempt_id: UUID
) -> Execution:
    with Session(engine) as session:
        version, source = load_plan(session, lease.lock(session), context)
        session.expunge(version)
        session.expunge(source)
    snapshot = source_snapshot(source)
    payload = wire(
        {
            "rows": snapshot.rows,
            "schema": snapshot.schema.model_dump(mode="json"),
            "operations": version.definition["operations"],
            "rules": version.rules,
        }
    )
    if len(payload) > WIRE_LIMIT:
        raise CleaningFailure("cleaning_input_limit")
    checksum = sha256(payload).hexdigest()
    gateway = P1Gateway(job.user_id, job.id)
    previous = prior_attempt(job)
    with gateway.client:
        gateway.ensure_thread()
        if job.remote_capacity_held:
            if previous is None:
                raise CleaningFailure("runner_cleanup_unconfirmed")
            for _ in range(5):
                if retire(gateway, job.id, previous):
                    break
                sleep(0.6)
            else:
                raise CleaningFailure("runner_cleanup_unconfirmed")
        reserve_attempt(lease, version, attempt_id, previous)
        receipt = gateway.request(
            "POST",
            prefix(job.id, attempt_id) + "/clean",
            max_bytes=WIRE_LIMIT,
            read_timeout=75,
            content=payload,
            extra_headers={
                "Content-Type": "application/json",
                "X-DataAgent-Packet-SHA256": checksum,
                "X-DataAgent-Input-SHA256": source.content_sha256,
            },
        )
    image = receipt.get("image") if isinstance(receipt, dict) else None
    if (
        not isinstance(image, str)
        or len(image) != 71
        or not image.startswith("sha256:")
        or any(ch not in "0123456789abcdef" for ch in image[7:])
        or receipt.get("protocol") != 1
        or receipt.get("attempt_id") != str(attempt_id)
        or receipt.get("packet_sha256") != checksum
        or receipt.get("input_sha256") != source.content_sha256
    ):
        raise CleaningFailure("runner_invalid_response")
    mark_released(lease, attempt_id, image)
    if receipt.get("failure"):
        failure = "runner_" + str(receipt["failure"])
        raise CleaningFailure(
            failure if failure in SAFE_FAILURES else "runner_candidate_failed"
        )
    return Execution(source, version, snapshot, attempt_id, receipt)


@contextmanager
def staged(
    data: list[tuple[DatasetFile, bytes, int]],
) -> Iterator[list[tuple[DatasetFile, Any]]]:
    with ExitStack() as stack:
        entries = []
        for target, raw, limit in data:
            temporary, _ = stack.enter_context(target.stage_upload(BytesIO(raw), limit))
            entries.append((target, temporary))
        yield entries


def artifact(
    session: Session,
    job: WorkflowJob,
    artifact_id: UUID,
    target: DatasetFile,
    kind: str,
    raw: bytes,
) -> None:
    session.add(
        WorkflowArtifact(
            id=artifact_id,
            user_id=job.user_id,
            job_id=job.id,
            generation=job.generation,
            kind=kind,
            media_type="application/json",
            storage_key=target.key,
            size_bytes=len(raw),
            sha256=sha256(raw).hexdigest(),
        )
    )


def review_and_persist(
    lease: WorkflowLease,
    job: WorkflowJob,
    context: dict[str, Any],
    execution: Execution,
) -> WorkflowJob:
    from app.services.workflow_runner import finish, locked_workflow

    candidate = execution.gateway_receipt.get("candidate")
    verification = execution.gateway_receipt.get("verification")
    if not isinstance(candidate, dict) or not isinstance(verification, dict):
        raise CleaningFailure("cleaning_candidate_invalid")
    summary = candidate.get("summary")
    if not isinstance(summary, dict):
        raise CleaningFailure("cleaning_candidate_invalid")
    if not isinstance(verification.get("comparison"), dict) or not isinstance(
        verification.get("quality"), dict
    ):
        raise CleaningFailure("cleaning_candidate_invalid")
    preview = {
        "summary": summary,
        "comparison": verification["comparison"],
        "quality": verification["quality"],
        "passed": verification.get("passed") is True and bool(candidate.get("rows")),
        "environment": execution.gateway_receipt["image"],
    }
    candidate_bytes, verification_bytes = wire(candidate), wire(verification)
    fingerprint = digest(
        {
            "input": str(execution.source.id),
            "input_sha256": execution.source.content_sha256,
            "lineage_sha256": execution.source.lineage_sha256,
            "plan": execution.version.plan_sha256,
            "image": preview["environment"],
            "executor": RUNNER_CODE,
            "candidate_sha256": sha256(candidate_bytes).hexdigest(),
            "rules": digest(execution.version.rules),
        }
    )
    actual_schema = ExtractionSchema.model_validate(execution.version.output_schema)
    candidate_id, verification_id = (
        uuid5(execution.attempt_id, label) for label in ("candidate", "verification")
    )
    candidate_file = artifact_file(job.user_id, candidate_id)
    verification_file = artifact_file(job.user_id, verification_id)
    staged_files = [
        (candidate_file, candidate_bytes, WIRE_LIMIT),
        (verification_file, verification_bytes, WIRE_LIMIT),
    ]
    publish_dataset = job.phase == "clean_execute"
    dataset: tuple[UUID, DatasetFile, DatasetFile, bytes, bytes] | None = None
    failure = None
    if publish_dataset:
        if not preview["passed"]:
            failure = "cleaning_validation_failed"
        elif fingerprint != execution.version.preview_fingerprint:
            failure = "cleaning_preview_changed"
        else:
            csv_bytes, lineage = clean_artifacts(
                candidate, actual_schema, execution.snapshot, execution.source
            )
            dataset_id = uuid5(execution.attempt_id, "dataset")
            data_id = uuid5(execution.attempt_id, "data_version")
            data_file = LocalDatasetStorage(settings.DATASET_STORAGE_ROOT).dataset(
                job.user_id, dataset_id
            )
            lineage_file = owned_file(
                storage_root("lineage"), job.user_id, data_id, ".json"
            )
            dataset = (data_id, data_file, lineage_file, csv_bytes, lineage)
            staged_files.extend(
                [
                    (data_file, csv_bytes, DATA_LIMIT),
                    (lineage_file, lineage, WIRE_LIMIT),
                ]
            )
    elif preview["passed"]:
        clean_artifacts(candidate, actual_schema, execution.snapshot, execution.source)

    with staged(staged_files) as files:
        metadata = inspect_csv(files[2][1]).model_dump(mode="json") if dataset else None
        with Session(engine) as session:
            current = lease.lock(session)
            workflow = locked_workflow(session, current)
            version, source = load_plan(session, current, context, lock=True)
            attempt = session.get(
                ExecutionAttempt, execution.attempt_id, with_for_update=True
            )
            if (
                attempt is None
                or attempt.generation != current.generation
                or current.remote_capacity_held
            ):
                raise LeaseLost
            linked = []
            try:
                for target, temporary in files:
                    target.publish(temporary)
                    linked.append(target)
                artifact(
                    session,
                    current,
                    candidate_id,
                    candidate_file,
                    "cleaning_candidate",
                    candidate_bytes,
                )
                artifact(
                    session,
                    current,
                    verification_id,
                    verification_file,
                    "cleaning_verification",
                    verification_bytes,
                )
                session.flush()
                attempt.candidate_id, attempt.verification_id = (
                    candidate_id,
                    verification_id,
                )
                attempt.finished_at = database_now(session)
                attempt.status = "failed" if failure else "succeeded"
                attempt.failure_code = failure
                session.add(attempt)
                context_changes: dict[str, Any] = {
                    "cleaning_attempt_id": str(attempt.id),
                    "evidence_refs": context.get("evidence_refs", {})
                    | {
                        f"{attempt.id}:candidate": str(candidate_id),
                        f"{attempt.id}:verification": str(verification_id),
                    },
                    "decision_summary_refs": context.get("decision_summary_refs", {})
                    | {
                        str(attempt.id): str(verification_id),
                    },
                    "expired_tool_outputs": [
                        {
                            "stage": job.phase,
                            "verified": preview["passed"],
                            "verification_ref": str(verification_id),
                        }
                    ],
                }
                if dataset:
                    data_id, data_file, lineage_file, csv_bytes, lineage = dataset
                    assert metadata is not None
                    assert len(files) == 4
                    dataset_id = uuid5(execution.attempt_id, "dataset")
                    session.add(
                        Dataset(
                            id=dataset_id,
                            user_id=current.user_id,
                            file_name="cleaned.csv",
                            file_path=data_file.key,
                            file_size=len(csv_bytes),
                            file_metadata=metadata,
                        )
                    )
                    session.flush()
                    session.add(
                        DataVersion(
                            id=data_id,
                            user_id=current.user_id,
                            parent_version_id=source.id,
                            dataset_id=dataset_id,
                            schema_definition=version.output_schema,
                            row_count=len(candidate["rows"]),
                            content_sha256=sha256(csv_bytes).hexdigest(),
                            storage_key=data_file.key,
                            lineage_key=lineage_file.key,
                            lineage_sha256=sha256(lineage).hexdigest(),
                            quality_json=preview["quality"],
                        )
                    )
                    session.flush()
                    version.published_version_id = data_id
                    workflow.status = "succeeded"
                    context_changes["data_version_id"] = str(data_id)
                elif not publish_dataset:
                    version.preview, version.preview_fingerprint = preview, fingerprint
                    workflow.status = "needs_review"
                    context_changes.update(
                        preview_fingerprint=fingerprint, next_action="confirm_cleaning"
                    )
                if not preview["passed"] or failure:
                    context_changes["failed_checks"] = [
                        *context.get("failed_checks", []),
                        {
                            "code": failure or "cleaning_validation_failed",
                            "verification_ref": str(verification_id),
                        },
                    ]
                session.add(version)
                advance_revision(
                    session,
                    workflow,
                    "clean_complete" if dataset else "clean_review",
                    context_changes,
                    expected_revision=current.context_revision,
                )
            except Exception:
                session.rollback()
                for target in linked:
                    target.discard_upload()
                raise
            return finish(
                session,
                current,
                workflow,
                "failed" if failure else "succeeded",
                failure,
            )


def run_cleaning(
    lease: WorkflowLease, job: WorkflowJob, context: dict[str, Any]
) -> WorkflowJob:
    attempt_id = uuid5(job.id, f"cleaning:{job.generation}")
    try:
        executed = execute(lease, job, context, attempt_id)
        return review_and_persist(lease, job, context, executed)
    except (CleaningFailure, GatewayFailure) as error:
        record_failure(lease, attempt_id, str(error)[:48])
        raise


def reconcile_cleaning_capacity(stop: Event) -> None:
    with Session(engine) as session:
        pending = session.exec(
            select(WorkflowJob)
            .where(
                col(WorkflowJob.phase).in_(tuple(PHASES)),
                col(WorkflowJob.status).in_(("failed", "cancelled")),
                col(WorkflowJob.remote_capacity_held).is_(True),
            )
            .order_by(col(WorkflowJob.finished_at))
            .limit(4)
        ).all()
    for old in pending:
        if stop.is_set():
            return
        attempt_id = prior_attempt(old)
        if attempt_id is None:
            continue
        try:
            gateway = P1Gateway(old.user_id, old.id)
            with gateway.client:
                if not retire(gateway, old.id, attempt_id):
                    continue
        except GatewayFailure:
            continue
        with Session(engine) as session:
            row = session.get(WorkflowJob, old.id, with_for_update=True)
            if (
                row
                and row.generation == old.generation
                and prior_attempt(row) == attempt_id
                and row.status in {"failed", "cancelled"}
                and row.remote_capacity_held
            ):
                close_old_attempt(session, attempt_id)
                row.remote_capacity_held = False
                session.add(row)
                session.commit()
