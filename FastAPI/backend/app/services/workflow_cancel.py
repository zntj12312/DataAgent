"""Cancel workflow execution while preserving its remote reservation until release."""

from datetime import timedelta
from threading import Event
from time import monotonic
from uuid import UUID

from sqlmodel import Session, col, select

from app.core.config import settings
from app.core.db import database_now, engine
from app.services.analysis_gateway import TERMINAL, AnalysisGateway
from app.services.execution_lease import WorkflowLease
from app.services.report_gateway import ReportGateway
from app.services.workflow_gateway import GatewayFailure, P1Gateway
from app.services.workflow_progress import publish_progress
from app.workflow_models import WorkflowJob

CANCELLING = "cancel_requested"
CANCELLED = "cancelled"


def commit_cancelled(
    session: Session,
    job: WorkflowJob,
    *,
    run_id: UUID | None = None,
    attempt_id: UUID | None = None,
) -> None:
    now = database_now(session)
    if attempt_id is not None:
        from app.cleaning_models import ExecutionAttempt

        attempt = session.get(ExecutionAttempt, attempt_id, with_for_update=True)
        if attempt and attempt.job_id == job.id and attempt.status == "running":
            attempt.status = CANCELLED
            attempt.finished_at = now
    if run_id is not None:
        job.gateway_run_id = run_id
    job.status = CANCELLED
    job.finished_at = now
    job.lease_expires_at = None
    job.remote_capacity_held = False
    session.flush()
    session.expunge(job)
    session.commit()
    publish_progress(job, "task_cancelled")


def request_cancellation(session: Session, job: WorkflowJob) -> None:
    if job.status in {CANCELLING, CANCELLED}:
        return
    if job.remote_capacity_held:
        job.status = CANCELLING
        job.lease_expires_at = database_now(session) + timedelta(
            seconds=settings.ANALYSIS_LEASE_SECONDS
        )
        session.commit()
    else:
        commit_cancelled(session, job)


def confirm_parser_cancellation(
    session: Session, lease: WorkflowLease, document_id: UUID
) -> None:
    job = session.get(WorkflowJob, lease.job_id, with_for_update=True)
    if (
        job is not None
        and job.status == CANCELLING
        and job.generation == lease.generation
        and job.execution_owner == lease.owner
        and job.remote_intent
        == {"step": "parse_pending", "document_id": str(document_id)}
    ):
        # A successful parser response follows destruction of its AIO.
        commit_cancelled(session, job)


def interrupt_run(gateway: P1Gateway, run_id: UUID) -> bool:
    path = "/api" + gateway.thread + f"/runs/{run_id}"
    current = gateway.request("GET", path, read_timeout=2, max_bytes=96_000)
    if gateway.run_identity(current) != run_id:
        raise GatewayFailure("gateway_run_mismatch")
    if current.get("status") in TERMINAL:
        return True
    if current.get("status") in {"pending", "running"}:
        try:
            gateway.request(
                "POST",
                path + "/cancel",
                read_timeout=2,
                max_bytes=4096,
                params={"action": "interrupt", "wait": "false"},
            )
        except GatewayFailure as error:
            if str(error) != "gateway_http_409":
                raise
    return False


def extraction_run(gateway: P1Gateway) -> UUID:
    runs = gateway.request(
        "GET", "/api" + gateway.thread + "/runs", read_timeout=2, max_bytes=96_000
    )
    if not isinstance(runs, list) or len(runs) != 1:
        raise GatewayFailure("gateway_submit_unconfirmed")
    return gateway.run_identity(runs[0])


def remote_release(job: WorkflowJob) -> tuple[bool, UUID | None, UUID | None]:
    step = (job.remote_intent or {}).get("step")
    run_id = job.gateway_run_id
    attempt_id = None
    if job.phase == "analysis":
        gateway = AnalysisGateway(job.user_id, job.id)
        gateway.deadline = monotonic() + 5
        with gateway.client:
            run_id = run_id or gateway.resolve_run()
            released = interrupt_run(gateway, run_id) and gateway.released(run_id)
    elif job.phase in {"report_template", "report"}:
        gateway = ReportGateway(job.user_id, job.id, seconds=5)
        with gateway.client:
            if run_id is None and step == "p4_submit":
                run_id = gateway.resolve_run()
            released = (
                run_id is None or interrupt_run(gateway, run_id)
            ) and gateway.retire()
    elif job.phase in {"clean_preview", "clean_execute"}:
        from app.services.cleaning_runner import prior_attempt, retire

        attempt_id = prior_attempt(job)
        if attempt_id is None:
            return False, run_id, None
        gateway = P1Gateway(job.user_id, job.id)
        gateway.deadline = monotonic() + 5
        with gateway.client:
            released = retire(gateway, job.id, attempt_id)
    elif (
        job.phase == "extract"
        and step == "parse_pending"
        and run_id is None
        and job.gateway_thread_id == job.id
    ):
        gateway = P1Gateway(job.user_id, job.id)
        with gateway.client:
            released = gateway.retire_parser()
    elif step in {"submit_started", "run_bound"}:
        gateway = P1Gateway(job.user_id, job.id)
        gateway.deadline = monotonic() + 5
        with gateway.client:
            run_id = run_id or extraction_run(gateway)
            released = interrupt_run(gateway, run_id)
            if released:
                gateway.confirm_release(run_id)
                released = gateway.retire_parser()
    else:
        # Never infer release from the absence of a Run ID.
        released = False
    return released, run_id, attempt_id


def reconcile_cancellations(stop: Event) -> None:
    with Session(engine) as session:
        pending = session.exec(
            select(WorkflowJob)
            .where(col(WorkflowJob.status) == CANCELLING)
            .order_by(col(WorkflowJob.queued_at))
            .limit(settings.ANALYSIS_EXECUTION_LIMIT)
        ).all()
    for job in pending:
        if stop.is_set():
            return
        try:
            released, run_id, attempt_id = remote_release(job)
        except GatewayFailure:
            continue
        if not released:
            continue
        with Session(engine) as session:
            current = session.get(WorkflowJob, job.id, with_for_update=True)
            if (
                current is not None
                and current.status == CANCELLING
                and current.generation == job.generation
                and current.remote_intent == job.remote_intent
                and current.gateway_run_id == job.gateway_run_id
            ):
                commit_cancelled(session, current, run_id=run_id, attempt_id=attempt_id)
