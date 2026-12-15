"""One process owns background execution and repairs interrupted work at startup."""

import json
import logging
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import BoundedSemaphore
from time import monotonic, perf_counter
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select

from app.agents.contracts import (
    AnalysisAgent,
    AnalysisError,
    AnalysisInput,
    AnalysisOutput,
    AnalysisType,
    ArtifactName,
)
from app.agents.deerflow import DeerFlowAnalysisAgent, RemoteAnalysisError, RemoteRun
from app.agents.scope import AnalysisOptions
from app.core.config import settings
from app.core.db import database_now, engine
from app.core.observability import event, exception_event
from app.models import AnalysisResult, AnalysisTask, Dataset, get_datetime_utc
from app.schemas.datasets import DatasetMetadata
from app.services.dataset_storage import (
    DatasetFile,
    LocalDatasetStorage,
    UploadTooLarge,
)
from app.services.execution_lease import ExecutionLease, LeaseLost
from app.services.report_storage import (
    REPORT_MAX_BYTES,
    RESULT_MAX_BYTES,
    artifact_file,
    report_file,
    task_files,
)

logger = logging.getLogger(__name__)
INTERRUPTED = "Analysis was interrupted by a service restart"
EXECUTION_FAILED = "Analysis could not process the dataset"
SAVE_FAILED = "Analysis result or report could not be saved"
OUTPUT_TOO_LARGE = "Analysis output exceeds its size limit"
analysis_types: TypeAdapter[AnalysisType] = TypeAdapter(AnalysisType)
RECONCILE_STATES = ("cancel_requested", "cancel_unconfirmed", "reconcile_unconfirmed")


class ExecutionFailure(Exception):
    """A backend-defined message that can be stored on the task."""


def persist_remote(
    task_id: UUID,
    owner_id: UUID,
    tracking: RemoteRun,
    *,
    lease: ExecutionLease | None = None,
) -> None:
    with Session(engine) as session:
        if lease is not None and task_id != lease.task_id:
            raise LeaseLost()
        task = (
            lease.lock(session)
            if lease is not None
            else session.get(AnalysisTask, task_id, with_for_update=True)
        )
        if task is None or task.user_id != owner_id or task.status != "running":
            raise ExecutionFailure(EXECUTION_FAILED)
        task.remote_execution = tracking.model_dump(mode="json")
        if lease is not None and tracking.phase == "remote_submission":
            # Reserve capacity before the network request can create an AIO.
            task.remote_capacity_held = True
        session.commit()
    event(
        logger,
        "remote_state",
        task_id=task_id,
        trace_id=task_id,
        thread_id=tracking.thread_id,
        run_id=tracking.run_id,
        phase=tracking.phase,
        status=tracking.status,
        code=tracking.failure_code,
    )


def recover_running_tasks(agent: AnalysisAgent | None = None) -> None:
    with Session(engine) as session:
        interrupted = session.exec(
            select(
                AnalysisTask.id,
                AnalysisTask.dataset_id,
                AnalysisTask.user_id,
                AnalysisTask.remote_execution,
            ).where(
                col(AnalysisTask.status) == "running",
                col(AnalysisTask.queue_generation) == 0,
            )
        ).all()
    recovered = {}
    if isinstance(agent, DeerFlowAnalysisAgent):
        end = monotonic() + 5
        for task_id, _, owner_id, tracking in interrupted:
            if not tracking or monotonic() >= end:
                continue
            try:
                recovered[task_id] = agent.reconcile(
                    owner_id, tracking, end
                ).model_dump(mode="json")
            except TypeError, ValueError:
                event(logger, "remote_reconcile_invalid_record", task_id=task_id)
    with Session(engine) as session:
        for task_id, tracking in recovered.items():
            session.exec(
                update(AnalysisTask)
                .where(
                    col(AnalysisTask.id) == task_id,
                    col(AnalysisTask.status) == "running",
                )
                .values(remote_execution=tracking)
            )
        for task_id, _, owner_id, _ in interrupted:
            if (
                session.exec(
                    select(AnalysisResult.id).where(AnalysisResult.task_id == task_id)
                ).first()
                is None
            ):
                try:
                    for file in task_files(owner_id, task_id):
                        file.discard_upload()
                        for temporary in file.live.parent.glob(
                            f".{file.live.stem}.upload-*"
                        ):
                            temporary.unlink(missing_ok=True)
                except OSError as error:
                    exception_event(
                        logger,
                        "task_recovery_storage_failed",
                        error,
                        task_id=task_id,
                        trace_id=task_id,
                    )
        session.exec(
            update(AnalysisTask)
            .where(
                col(AnalysisTask.status) == "running",
                col(AnalysisTask.queue_generation) == 0,
            )
            .values(
                status="failed",
                finished_at=get_datetime_utc(),
                error_message=INTERRUPTED,
                failure_stage="recovery",
                failure_code="process_interrupted",
            )
        )
        session.commit()
    for task_id, dataset_id, _, _ in interrupted:
        event(
            logger,
            "task_recovered",
            level=logging.WARNING,
            task_id=task_id,
            trace_id=task_id,
            dataset_id=dataset_id,
            status="failed",
        )


def reconcile_failed_remotes(agent: DeerFlowAnalysisAgent) -> None:
    status = col(AnalysisTask.remote_execution)["status"].as_string()
    with Session(engine) as session:
        statement = select(
            AnalysisTask.id, AnalysisTask.user_id, AnalysisTask.remote_execution
        ).where(col(AnalysisTask.status) == "failed", status.in_(RECONCILE_STATES))
        if settings.ANALYSIS_EXECUTION == "celery":
            cutoff = database_now(session) - timedelta(minutes=10)
            statement = statement.where(
                col(AnalysisTask.queue_generation) > 0,
                col(AnalysisTask.finished_at) >= cutoff,
            )
        candidates = session.exec(
            statement.order_by(col(AnalysisTask.finished_at).desc()).limit(12)
        ).all()
    end = monotonic() + 4
    for task_id, owner, snapshot in candidates:
        if not snapshot or monotonic() >= end:
            return
        try:
            tracking = RemoteRun.model_validate(snapshot)
            if tracking.thread_id != task_id:
                continue
            checked = agent.reconcile(owner, snapshot, min(end, monotonic() + 1.0))
        except ValueError:
            continue
        if checked == tracking:
            continue
        with Session(engine) as session:
            task = session.get(AnalysisTask, task_id, with_for_update=True)
            if task and task.status == "failed" and task.remote_execution == snapshot:
                task.remote_execution = checked.model_dump(mode="json")
                session.commit()
                event(
                    logger,
                    "remote_reconciled",
                    task_id=task_id,
                    trace_id=task_id,
                    thread_id=tracking.thread_id,
                    run_id=checked.run_id,
                    status=checked.status,
                )


@dataclass(frozen=True)
class FailedTransition:
    task_id: UUID
    reason: str
    started_at: datetime | None
    phase: str | None = None
    code: str | None = None


class TaskRunner:
    def __init__(
        self,
        agent: AnalysisAgent,
        capacity: int,
        *,
        lease: ExecutionLease | None = None,
    ) -> None:
        self.agent = agent
        self.lease = lease
        self.slots = BoundedSemaphore(capacity)
        self._unsettled: SimpleQueue[FailedTransition] = SimpleQueue()

    def reserve(self) -> bool:
        return self.slots.acquire(blocking=False)

    def release(self) -> None:
        self.slots.release()

    def run(self, task_id: UUID) -> None:
        phase = "input"
        try:
            loaded = self.load_input(task_id)
            if loaded is None:
                return
            owner_id, payload = loaded
            dataset_id = payload.dataset_id
            started = perf_counter()
            phase = "agent"
            event(
                logger,
                "agent_started",
                task_id=task_id,
                trace_id=task_id,
                dataset_id=dataset_id,
            )
            outcome = "failed"
            try:
                progress = None
                if self.lease is not None and isinstance(
                    self.agent, DeerFlowAnalysisAgent
                ):
                    with Session(engine) as session:
                        progress = self.lease.lock(session).remote_execution
                output = (
                    self.agent.resume(payload, progress)
                    if progress and isinstance(self.agent, DeerFlowAnalysisAgent)
                    else self.agent.execute(payload)
                )
                outcome = "succeeded"
            finally:
                event(
                    logger,
                    "agent_finished",
                    task_id=task_id,
                    trace_id=task_id,
                    dataset_id=dataset_id,
                    outcome=outcome,
                    elapsed_ms=f"{(perf_counter() - started) * 1000:.2f}",
                )
            phase = "business_persistence"
            self.save_output(task_id, owner_id, output)
            event(
                logger,
                "task_succeeded",
                task_id=task_id,
                trace_id=task_id,
                dataset_id=dataset_id,
            )
        except LeaseLost:
            event(logger, "analysis_stale_execution_discarded", task_id=task_id)
        except (ExecutionFailure, RemoteAnalysisError) as error:
            code = (
                error.code
                if isinstance(error, RemoteAnalysisError)
                else "output_save_failed"
                if phase == "business_persistence"
                else "execution_failed"
            )
            self.record_failure(task_id, str(error), phase=phase, code=code)
        except Exception as error:
            exception_event(
                logger,
                "task_execution_failed",
                error,
                task_id=task_id,
                trace_id=task_id,
                phase=phase,
            )
            self.record_failure(
                task_id, EXECUTION_FAILED, phase=phase, code="execution_failed"
            )
        finally:
            self.release()

    def load_input(self, task_id: UUID) -> tuple[UUID, AnalysisInput] | None:
        with Session(engine) as session:
            task = (
                self.lease.lock(session)
                if self.lease is not None
                else session.get(AnalysisTask, task_id)
            )
            if task is None or task.status != "running":
                return None
            dataset = session.get(Dataset, task.dataset_id)
            if dataset is None or dataset.user_id != task.user_id:
                raise AnalysisError("Dataset unavailable")
            analysis_type = analysis_types.validate_python(task.analysis_type)
            owner_id = task.user_id
            dataset_id = dataset.id
            title, instruction = task.title, task.instruction
            metadata = DatasetMetadata.model_validate(dataset.file_metadata)
            options = (
                AnalysisOptions.model_validate(task.analysis_options)
                if task.analysis_options
                else None
            )

        path = (
            LocalDatasetStorage(settings.DATASET_STORAGE_ROOT)
            .dataset(owner_id, dataset_id)
            .readable_path()
        )
        return owner_id, AnalysisInput(
            task_id=task_id,
            dataset_id=dataset_id,
            title=title,
            instruction=instruction,
            analysis_type=analysis_type,
            dataset_path=path,
            metadata=metadata,
            owner_id=owner_id,
            analysis_options=options,
        )

    def save_output(
        self, task_id: UUID, owner_id: UUID, output: AnalysisOutput
    ) -> None:
        data = output.result_data.model_dump(mode="json", exclude_unset=True)
        report = output.report.encode("utf-8")
        serialized = json.dumps(data, ensure_ascii=False, allow_nan=False).encode(
            "utf-8"
        )
        if len(serialized) > RESULT_MAX_BYTES or len(report) > REPORT_MAX_BYTES:
            raise ExecutionFailure(OUTPUT_TOO_LARGE)

        contents: dict[ArtifactName, bytes] = {"report.md": report}
        if "report.md" in output.artifacts:
            raise ExecutionFailure(SAVE_FAILED)
        contents.update(output.artifacts)
        if output.result_data.schema_version is not None:
            listed = output.result_data.artifacts or []
            manifests = {entry.name: entry for entry in listed}
            if (
                len(manifests) != len(listed)
                or manifests.keys() != contents.keys()
                or "result.json" not in contents
            ):
                raise ExecutionFailure(SAVE_FAILED)
            if any(
                len(raw) != manifests[name].size
                or sha256(raw).hexdigest() != manifests[name].sha256
                for name, raw in contents.items()
            ):
                raise ExecutionFailure(SAVE_FAILED)
        elif output.artifacts:
            raise ExecutionFailure(SAVE_FAILED)

        if self.lease is not None:
            self.publish_queued(task_id, owner_id, output.summary, data, contents)
            return

        published: list[DatasetFile] = []
        try:
            file = report_file(owner_id, task_id)
            for name, raw in contents.items():
                target = (
                    file
                    if name == "report.md"
                    else artifact_file(owner_id, task_id, name)
                )
                limit = REPORT_MAX_BYTES if name == "report.md" else 256 * 1024
                with target.stage_upload(BytesIO(raw), limit) as (temporary, _):
                    target.publish(temporary)
                    published.append(target)
            with Session(engine) as session:
                task = session.get(AnalysisTask, task_id, with_for_update=True)
                if task is None or task.status != "running":
                    raise ExecutionFailure(SAVE_FAILED)
                self.store_result(session, task, file.key, output.summary, data)
                session.commit()
        except (OSError, SQLAlchemyError, ExecutionFailure, UploadTooLarge) as error:
            exception_event(logger, "task_output_save_failed", error, task_id=task_id)
            if published and self.reconcile_output(task_id, published):
                return
            raise ExecutionFailure(SAVE_FAILED) from None

    @staticmethod
    def store_result(
        session: Session,
        task: AnalysisTask,
        report_path: str,
        summary: str,
        data: dict[str, Any],
    ) -> None:
        session.add(
            AnalysisResult(
                task_id=task.id,
                report_path=report_path,
                summary=summary,
                result_data=data,
            )
        )
        task.status = "succeeded"
        task.finished_at = get_datetime_utc()

    def publish_queued(
        self,
        task_id: UUID,
        owner_id: UUID,
        summary: str,
        data: dict[str, Any],
        contents: dict[ArtifactName, bytes],
    ) -> None:
        lease = self.lease
        if lease is None or lease.task_id != task_id:
            raise LeaseLost()
        attempt = f"{lease.generation}-{lease.owner.hex}-"
        published: list[DatasetFile] = []
        try:
            with ExitStack() as staging:
                files: list[tuple[DatasetFile, Path]] = []
                for name, raw in contents.items():
                    target = artifact_file(owner_id, task_id, name)
                    limit = REPORT_MAX_BYTES if name == "report.md" else 256 * 1024
                    temporary, _ = staging.enter_context(
                        target.stage_upload(BytesIO(raw), limit, attempt=attempt)
                    )
                    files.append((target, temporary))
                with Session(engine) as session:
                    row = lease.lock(session)
                    prior = session.exec(
                        select(AnalysisResult.id).where(
                            AnalysisResult.task_id == task_id
                        )
                    ).first()
                    if prior is not None:
                        raise ExecutionFailure(SAVE_FAILED)
                    for target, temporary in files:
                        if not lease.matches(row, database_now(session)):
                            raise LeaseLost()
                        # Only the current locked holder can replace a previous uncommitted artifact.
                        target.discard_upload()
                        prefix = f".{target.live.stem}.upload-"
                        for old in target.live.parent.glob(f"{prefix}*"):
                            if not old.name.startswith(prefix + attempt):
                                old.unlink(missing_ok=True)
                        target.publish(temporary)
                        published.append(target)
                        temporary.unlink()
                    if not lease.matches(row, database_now(session)):
                        raise LeaseLost()
                    self.store_result(
                        session, row, report_file(owner_id, task_id).key, summary, data
                    )
                    session.commit()
        except (OSError, SQLAlchemyError, ExecutionFailure, UploadTooLarge) as error:
            exception_event(logger, "task_output_save_failed", error, task_id=task_id)
            if published and self.reconcile_output(task_id, published):
                return
            raise ExecutionFailure(SAVE_FAILED) from None

    def reconcile_output(self, task_id: UUID, files: list[DatasetFile]) -> bool:
        try:
            with Session(engine) as session:
                task = session.get(AnalysisTask, task_id, with_for_update=True)
                if task is not None and task.status == "succeeded":
                    return self.lease is None or (
                        task.queue_generation == self.lease.generation
                        and task.execution_owner == self.lease.owner
                    )
                if self.lease is not None and not self.lease.matches(
                    task, database_now(session)
                ):
                    return False
                for file in files:
                    file.discard_upload()
                event(logger, "report_save_compensated", task_id=task_id)
        except (OSError, SQLAlchemyError) as error:
            # Without a confirmed database state, preserve a possibly committed report.
            exception_event(
                logger, "report_save_outcome_unknown", error, task_id=task_id
            )
        return False

    def record_failure(
        self,
        task_id: UUID,
        reason: str,
        *,
        started_at: datetime | None = None,
        phase: str | None = None,
        code: str | None = None,
    ) -> None:
        failure = FailedTransition(task_id, reason, started_at, phase, code)
        if not (self._persist_failure(failure) or self._persist_failure(failure)):
            self._unsettled.put(failure)

    def has_unsettled_failure(self) -> bool:
        return not self._unsettled.empty()

    def retry_failure(self) -> None:
        try:
            failure = self._unsettled.get_nowait()
        except Empty:
            return
        if not self._persist_failure(failure):
            self._unsettled.put(failure)

    def _persist_failure(self, failure: FailedTransition) -> bool:
        statement = update(AnalysisTask).where(
            col(AnalysisTask.id) == failure.task_id,
            col(AnalysisTask.status) == "running",
        )
        if self.lease is not None:
            statement = statement.where(*self.lease.guard())
        if failure.started_at is not None:
            statement = statement.where(
                col(AnalysisTask.started_at) == failure.started_at
            )
        try:
            with Session(engine) as session:
                result = session.exec(
                    statement.values(
                        status="failed",
                        finished_at=get_datetime_utc(),
                        error_message=failure.reason,
                        failure_stage=failure.phase,
                        failure_code=failure.code,
                    )
                )
                session.commit()
            if result.rowcount:
                event(
                    logger,
                    "task_failed",
                    level=logging.WARNING,
                    task_id=failure.task_id,
                    trace_id=failure.task_id,
                    phase=failure.phase,
                    code=failure.code,
                )
            return True
        except SQLAlchemyError as error:
            exception_event(
                logger, "task_failure_commit_failed", error, task_id=failure.task_id
            )
            return False
