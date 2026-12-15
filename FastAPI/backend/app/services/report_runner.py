"""Execute P4 jobs with durable version bindings and a release-before-publish fence."""

from hashlib import sha256
from threading import Event
from time import monotonic
from typing import Any
from uuid import uuid5

from pydantic import ValidationError
from sqlmodel import Session, col, select

from app.core.db import database_now, engine
from app.report_models import GeneratedReport, ReportTemplate
from app.schemas.report_workflow import TemplateEdit
from app.services.cleaning_storage import digest
from app.services.execution_lease import WorkflowLease
from app.services.report_content import (
    ReportFailure,
    as_uuid,
    build_report,
    sections_for_model,
)
from app.services.report_evidence import (
    MEDIA,
    OFFICE_LIMIT,
    approved_analysis,
    freeze_claims,
    manifest_evidence,
    report_file,
    template_spec,
    verified_charts,
)
from app.services.report_fidelity import writing_context
from app.services.report_gateway import ReportGateway, candidate_bytes
from app.services.report_requirements import check_sources, presentation, scope_report
from app.services.workflow_context import advance_revision
from app.services.workflow_gateway import GatewayFailure
from app.services.workflow_storage import checked_bytes, document_file, publish_bytes
from app.workflow_models import (
    SourceDocument,
    WorkflowArtifact,
    WorkflowJob,
)

PHASES = {"report_template", "report"}
FAILURES = {
    "report_disabled",
    "report_review_unavailable",
    "report_unit_evidence_invalid",
    "report_scope_invalid",
    "report_template_unconfirmed",
    "report_analysis_unverified",
    "report_claim_unverified",
    "report_chart_invalid",
    "report_format_invalid",
    "report_metric_scope_mismatch",
    "report_rules_unresolved",
    "report_section_evidence_missing",
    "report_cell_limit",
    "report_row_limit",
    "report_value_missing",
    "report_invalid_draft",
    "report_unbound_content",
    "report_model_failed",
    "report_gateway_receipt",
    "report_template_render_rejected",
    "report_thread_mismatch",
    "report_model_budget",
    "report_candidate_invalid",
    "report_verification_failed",
    "report_release_unconfirmed",
    "report_source_unavailable",
    "report_template_invalid",
    "report_storage_unavailable",
}


def template_candidate(layout: dict, candidate: dict) -> TemplateEdit:
    physical, semantic = layout.get("sections"), candidate.get("sections")
    if (
        not isinstance(physical, list)
        or not isinstance(semantic, list)
        or not 1 <= len(physical) <= 36
    ):
        raise ReportFailure("report_template_invalid")
    if any(not isinstance(item, dict) for item in physical + semantic) or (
        [item.get("id") for item in semantic] != [item.get("id") for item in physical]
    ):
        raise ReportFailure("report_template_invalid")
    sections: list[dict[str, Any]] = []
    for raw, reading in zip(physical, semantic, strict=True):
        sections.append(
            {
                "id": raw.get("id"),
                "title": raw.get("title"),
                "level": min(3, raw.get("level", 1)),
                "required": reading.get("required", True),
                "metric_ids": reading.get("metric_ids", []),
                "chart_required": bool(
                    raw.get("chart_slots")
                    or reading.get("chart_requirements")
                    or reading.get("chart_required")
                ),
                "headers": raw["headers"] if len(raw.get("headers", [])) == 7 else [],
                "column_widths": [
                    width
                    for width in raw.get("column_widths", [])[:7]
                    if isinstance(width, (int, float)) and 1 <= width <= 100
                ],
            }
        )
    metrics = list(
        dict.fromkeys(
            candidate.get("metrics", [])
            + [item for section in sections for item in section["metric_ids"]]
        )
    )
    rules = candidate.get("unresolved_rules", [])
    if metrics:
        rules = list(
            dict.fromkeys(
                [
                    *rules,
                    "Confirm the definitions, units and time windows for inferred metrics.",
                ]
            )
        )
    try:
        return TemplateEdit.model_validate(
            {
                "report_sections": sections,
                "writing_style": candidate.get("writing_style", "concise"),
                "metrics": metrics,
                "dimensions": candidate.get("dimensions", []),
                "comparison_methods": candidate.get("comparison_methods", []),
                "chart_requirements": candidate.get("chart_requirements", []),
                "unresolved_rules": rules,
            }
        )
    except ValidationError:
        raise ReportFailure("report_template_invalid") from None


def summarize_layout(layout: dict) -> dict:
    return {
        "sections": layout.get("sections", []),
        "diagnostics": [
            {"code": item.get("code")}
            for item in layout.get("diagnostics", [])
            if isinstance(item, dict)
        ],
    }


def semantic(
    gateway: ReportGateway,
    job: WorkflowJob,
    lease: WorkflowLease,
    operation: str,
    packet: dict,
) -> tuple[dict, dict]:
    from app.services.workflow_runner import persist_remote

    return gateway.recognize(
        operation,
        packet,
        job.gateway_run_id,
        (job.remote_intent or {}).get("step") in {"p4_submit", "p4_run", "p4_released"},
        lambda: persist_remote(lease, step="p4_submit", hold=True),
        lambda run: persist_remote(lease, step="p4_run", hold=True, run_id=run),
    )


def release(gateway: ReportGateway, lease: WorkflowLease) -> None:
    from app.services.workflow_runner import persist_remote

    if not gateway.retire():
        raise ReportFailure("report_release_unconfirmed")
    persist_remote(lease, step="p4_released", hold=False)


def run_template(
    gateway: ReportGateway, lease: WorkflowLease, job: WorkflowJob, context: dict
) -> WorkflowJob:
    from app.api.routes.reports import snapshot_spec, version_by_number
    from app.services.workflow_runner import finish, locked_workflow

    template_id = as_uuid(context.get("report_template_id"))
    with Session(engine) as session:
        template = session.get(ReportTemplate, template_id)
        document = (
            session.get(SourceDocument, template.source_document_id)
            if template
            else None
        )
        if (
            template is None
            or template.user_id != job.user_id
            or template.workflow_id != job.workflow_id
            or document is None
            or document.user_id != job.user_id
            or document.sha256 != template.source_sha256
            or document.sha256 != context.get("source_digest")
            or document.size_bytes > OFFICE_LIMIT
        ):
            raise ReportFailure("report_scope_invalid")
        original_path = document_file(job.user_id, document.id, document.document_type)
        if original_path.key != document.storage_key:
            raise ReportFailure("report_source_unavailable")
        try:
            raw = checked_bytes(original_path, document.sha256, OFFICE_LIMIT)
        except ValueError, OSError:
            raise ReportFailure("report_source_unavailable") from None
        fmt, template_type = template.output_format, template.template_type
    layout = gateway.office("inspect", fmt, raw=raw, template_type=template_type)
    candidate, usage = semantic(
        gateway,
        job,
        lease,
        "template",
        summarize_layout(layout)
        | {"template_type": template_type}
        | ({"goal": context["template_goal"]} if context.get("template_goal") else {}),
    )
    edit = template_candidate(layout, candidate)
    release(gateway, lease)
    with Session(engine) as session:
        current = lease.lock(session)
        workflow = locked_workflow(session, current)
        template = session.get(ReportTemplate, template_id, with_for_update=True)
        if template is None or template.workflow_id != workflow.id:
            raise ReportFailure("report_scope_invalid")
        row = version_by_number(session, template, 1)
        if row.status != "pending":
            raise ReportFailure("report_scope_invalid")
        row.spec = snapshot_spec(template, 1, edit, "draft") | {
            "source_layout": layout.get("layout", {}),
            "source_sections": layout["sections"],
            "interpretation": {
                k: candidate[k]
                for k in ("audience", "sections", "additional_requests")
                if k in candidate
            },
            "forbidden_regions": [
                fact["location"] for fact in layout.get("historical_facts", [])
            ],
        }
        row.spec_sha256 = digest(row.spec)
        row.historical_facts = layout.get("historical_facts", [])
        row.diagnostics = summarize_layout(layout)["diagnostics"]
        row.status = "draft"
        session.add(row)
        workflow.status = "needs_review"
        advance_revision(
            session,
            workflow,
            "report_template",
            {
                "report_template_version": str(row.id),
                "report_unresolved_rules": edit.unresolved_rules,
                "report_usage": usage,
                "report_layout_diagnostics": row.diagnostics,
                "last_committed_effect_id": str(current.id),
            },
            expected_revision=current.context_revision,
        )
        return finish(session, current, workflow, "succeeded")


def load_report(
    job: WorkflowJob, context: dict
) -> tuple[GeneratedReport, dict, str, str, bytes]:
    with Session(engine) as session:
        report = session.get(GeneratedReport, as_uuid(context.get("report_id")))
        if (
            report is None
            or report.user_id != job.user_id
            or report.job_id != job.id
            or report.workflow_id != job.workflow_id
            or report.status != "pending"
            or report.evidence_sha256 != digest(report.claim_snapshot)
            or report.evidence_sha256 != context.get("report_evidence_sha256")
        ):
            raise ReportFailure("report_scope_invalid")
        template, version = template_spec(
            session, report.user_id, report.template_version_id
        )
        plan = approved_analysis(
            session,
            report.user_id,
            report.workflow_id,
            report.data_version_id,
            report.analysis_plan_version_id,
        )
        facts = freeze_claims(
            session,
            plan,
            report.analysis_plan_version_id,
            [as_uuid(item["claim_id"]) for item in report.claim_snapshot],
        )
        if digest(facts) != report.evidence_sha256:
            raise ReportFailure("report_claim_unverified")
        labels = check_sources(
            session, report.user_id, report.data_version_id, template
        )
        spec = scope_report(
            version, context.get("report_binding"), report.user_id, facts, labels
        )
        document = session.get(SourceDocument, template.source_document_id)
        if (
            not document
            or document.user_id != job.user_id
            or template.user_id != job.user_id
            or document.sha256 != template.source_sha256
            or document.document_type != template.output_format
            or document.size_bytes > OFFICE_LIMIT
        ):
            raise ReportFailure("report_scope_invalid")
        origin = document_file(job.user_id, document.id, document.document_type)
        if origin.key != document.storage_key:
            raise ReportFailure("report_source_unavailable")
        try:
            template_bytes = checked_bytes(origin, document.sha256, OFFICE_LIMIT)
        except (ValueError, OSError):
            raise ReportFailure("report_source_unavailable") from None
        return (
            report,
            spec
            | {
                "template_type": template.template_type,
                "_history": version.historical_facts,
            },
            template.output_format,
            version.spec_sha256 or "",
            template_bytes,
        )


def live_evidence(session, row, spec_sha, units_sha):
    from app.services.report_review import source_context

    template, version = template_spec(session, row.user_id, row.template_version_id)
    plan = approved_analysis(
        session,
        row.user_id,
        row.workflow_id,
        row.data_version_id,
        row.analysis_plan_version_id,
    )
    check_sources(session, row.user_id, row.data_version_id, template)
    facts = freeze_claims(
        session,
        plan,
        row.analysis_plan_version_id,
        [as_uuid(c["claim_id"]) for c in row.claim_snapshot],
        lock=True,
    )
    if version.spec_sha256 != spec_sha or digest(facts) != row.evidence_sha256:
        raise ReportFailure("report_claim_unverified")
    if digest(source_context(session, row, facts)) != units_sha:
        raise ReportFailure("report_unit_evidence_invalid")


def hold_report(lease, report, context, review):
    """Do not expose a candidate. A safe missing calculation can queue one scoped P3 job."""
    from app.models import AnalysisQueueGate
    from app.services.report_review import queue_recalculation
    from app.services.workflow_runner import finish, locked_workflow

    with Session(engine) as session:
        retry = any(r["action"] == "recalculate" for r in review["issues"])
        if retry:
            retry = session.get(AnalysisQueueGate, 1, with_for_update=True) is not None
        current = lease.lock(session)
        workflow = locked_workflow(session, current)
        row = session.get(GeneratedReport, report.id, with_for_update=True)
        if (
            not row
            or row.user_id != current.user_id
            or row.job_id != current.id
            or row.status != "pending"
            or workflow.context_revision != current.context_revision
        ):
            raise ReportFailure("report_scope_invalid")
        failed = review["state"] == "failed"
        row.status = "failed"
        row.failure_code = (
            "report_verification_failed" if failed else "report_needs_review"
        )
        workflow.status = "failed" if failed else "needs_review"
        advance_revision(
            session,
            workflow,
            "report",
            {
                "report_review": {
                    "report_id": str(row.id),
                    "state": review["state"],
                    "issues": review["issues"],
                },
                "report_failed_check": row.failure_code,
                "published_report_ref": None,
                "last_committed_effect_id": str(current.id),
            },
            expected_revision=current.context_revision,
        )
        if retry and not failed:
            queue_recalculation(session, workflow, row, context, review)
        row.manifest = {
            "review": review,
            "revision_note": context.get("report_revision_note"),
        }
        session.add(row)
        return finish(
            session,
            current,
            workflow,
            "failed" if failed else "succeeded",
            row.failure_code if failed else None,
        )


def persist_report(
    lease: WorkflowLease,
    report: GeneratedReport,
    fmt: str,
    raw: bytes,
    verdict: dict,
    spec_sha: str,
    usage: dict,
    structured: dict,
    review: dict,
) -> WorkflowJob:
    from app.services.workflow_runner import finish, locked_workflow

    partial = review["state"] == "partial"
    if (
        not verdict.get("passed")
        or review["state"] not in ("ready_for_review", "partial")
        or sha256(raw).hexdigest() != verdict["sha256"]
    ):
        raise ReportFailure("report_verification_failed")
    valid = not partial
    with Session(engine) as session:
        current = lease.lock(session)
        workflow = locked_workflow(session, current)
        row = session.get(GeneratedReport, report.id, with_for_update=True)
        if (
            row is None
            or row.job_id != current.id
            or row.status != "pending"
            or row.user_id != current.user_id
        ):
            raise ReportFailure("report_scope_invalid")
        live_evidence(session, row, spec_sha, review["sources_sha256"])
        identifier = uuid5(row.id, f"office:{current.generation}")
        target = report_file(row.user_id, identifier, fmt)
        linked = False
        try:
            hashed = publish_bytes(target, raw, OFFICE_LIMIT)
            linked = True
            session.add(
                WorkflowArtifact(
                    id=identifier,
                    user_id=row.user_id,
                    job_id=current.id,
                    generation=current.generation,
                    kind="verified_report" if valid else "report_candidate",
                    media_type=MEDIA[fmt],
                    storage_key=target.key,
                    size_bytes=len(raw),
                    sha256=hashed,
                )
            )
            row.status = "published" if valid else "failed"
            row.failure_code = None if valid else "report_partial"
            row.published_at = database_now(session) if valid else None
            row.manifest = {
                "schema_version": 2,
                "review": review,
                "report_id": str(row.id),
                "version": row.version,
                "workflow_id": str(row.workflow_id),
                "data_version_id": str(row.data_version_id),
                "analysis_plan_version_id": str(row.analysis_plan_version_id),
                "template_version_id": str(row.template_version_id),
                "template_sha256": spec_sha,
                "evidence_sha256": row.evidence_sha256,
                "claims": manifest_evidence(row.claim_snapshot),
                "structured_sha256": digest(structured),
                "delivery": structured.get("delivery"),
                "verification": verdict,
                "usage": usage,
                "artifacts" if valid else "private_candidates": [
                    {
                        "id": str(identifier),
                        "format": fmt,
                        "size_bytes": len(raw),
                        "sha256": hashed,
                    }
                ],
            }
            session.add(row)
            workflow.status = "succeeded" if valid else "needs_review"
            advance_revision(
                session,
                workflow,
                "report",
                {
                    "published_report_ref": str(row.id) if valid else None,
                    "report_review": {
                        "report_id": str(row.id),
                        "state": review["state"],
                        "issues": review["issues"],
                    },
                    "report_usage": usage,
                    "report_failed_check": row.failure_code,
                    "last_committed_effect_id": str(current.id),
                },
                expected_revision=current.context_revision,
            )
            session.flush()
        except OSError, ValueError:
            session.rollback()
            if linked:
                target.discard_upload()
            raise ReportFailure("report_storage_unavailable") from None
        except Exception:
            session.rollback()
            if linked:
                target.discard_upload()
            raise
        # An uncertain commit can have succeeded. Leave the file in place for
        # generation-scoped reconciliation instead of deleting it after commit.
        return finish(
            session,
            current,
            workflow,
            "succeeded",
            None,
        )


def run_report(
    gateway: ReportGateway, lease: WorkflowLease, job: WorkflowJob, context: dict
) -> WorkflowJob:
    report, spec, fmt, spec_sha, template_bytes = load_report(job, context)
    old_facts = spec.pop("_history", [])
    facts = {row["claim_id"]: row for row in report.claim_snapshot}
    from app.services.report_author import autonomous, deliver

    authored = autonomous(report.claim_snapshot)
    sections = [] if authored else sections_for_model(spec, facts)
    binding = context.get("report_binding") or {}
    from app.analysis_models import AnalysisClaim, AnalysisPlanVersion
    from app.core.config import settings
    from app.services import report_review as rr
    from app.services.report_fidelity import analysis_handoff
    from app.services.workflow_context import read_revision

    with Session(engine) as session:
        age = (
            max(0.0, (database_now(session) - job.execution_started_at).total_seconds())
            if job.execution_started_at
            else 0.0
        )
        # The first claim time survives worker replacement. Reserve time for retirement.
        review_deadline = min(
            gateway.deadline - 6, monotonic() + settings.P4_REVIEW_SECONDS - age
        )
        plan = approved_analysis(
            session,
            report.user_id,
            report.workflow_id,
            report.data_version_id,
            report.analysis_plan_version_id,
        )
        version = session.get(AnalysisPlanVersion, report.analysis_plan_version_id)
        definition = version.definition
        notes = {}
        if definition.get("intent"):
            for ref, fact in facts.items():
                claim = session.get(AnalysisClaim, as_uuid(ref))
                if (
                    not claim
                    or claim.user_id != report.user_id
                    or claim.workflow_id != report.workflow_id
                    or claim.plan_version_id != version.id
                    or claim.source_data_version_id != report.data_version_id
                    or str(claim.latest_verification_id) != fact["verification_id"]
                ):
                    raise ReportFailure("report_claim_unverified")
                notes[ref] = claim.claim.get("candidate_text")
        analysis_job = session.get(WorkflowJob, plan.workflow_job_id)
        if not analysis_job or analysis_job.user_id != report.user_id:
            raise ReportFailure("report_scope_invalid")
        revision = read_revision(
            session, job.user_id, job.workflow_id, analysis_job.context_revision + 1
        )
        original = revision.context_json if revision else {}
        plan_record = original.get("plan_review")
        requires_review = (
            original.get("analysis_purpose") == "report"
            or context.get("analysis_purpose") == "report"
        )
        prior = {}
        if report.parent_id:
            parent = session.get(GeneratedReport, report.parent_id)
            if (
                not parent
                or parent.user_id != job.user_id
                or parent.workflow_id != job.workflow_id
            ):
                raise ReportFailure("report_scope_invalid")
            if (
                parent.evidence_sha256 == report.evidence_sha256
                and parent.analysis_plan_version_id == report.analysis_plan_version_id
            ):
                prior = parent.manifest.get("review", {})
        try:
            sources = rr.source_context(session, report, report.claim_snapshot)
        except ReportFailure as exc:
            if str(exc) != "report_unit_evidence_invalid":
                raise
            sources = None
    if sources is None:
        release(gateway, lease)
        return hold_report(
            lease,
            report,
            context,
            {
                "state": "needs_review",
                "reason": "report_unit_evidence_invalid",
                "issues": [],
                "history": [],
                "plan": plan_record,
            },
        )
    original_goal = binding.get("goal") or original.get("analysis_goal")
    goal = report.request_goal
    revision_note = context.get("report_revision_note")
    if revision_note:
        goal = (
            goal + "\n" if goal != "Organize the verified analysis." else ""
        ) + revision_note
    if authored:
        refs = {"spec_sha256": spec_sha, "sources_sha256": digest(sources)}
        if (not plan_record or plan_record.get("decision") != "pass"
                or plan_record.get("plan_version_id") != str(report.analysis_plan_version_id)
                or original.get("active_plan_version") != str(report.analysis_plan_version_id)):
            release(gateway, lease)
            return hold_report(lease, report, context, refs | {
                "state": "needs_review", "reason": "plan_review_missing", "issues": [], "history": []})

        def check_active():
            with Session(engine) as session:
                lease.lock(session)

        material = {
            "goal": goal, "revision_note": revision_note, "plan": definition["intent"],
            "template_type": spec["template_type"], "sources": sources,
            "evidence": report.claim_snapshot[0],
            "requirements": {"original_goal": original_goal, "selection": binding.get("section_ids"),
                             "confirmed_template": spec, "requirements": binding.get("requirements", [])},
            "workflow_steps": original.get("analysis_steps", []),
        }
        gateway.deadline = review_deadline
        try:
            review, product = deliver(gateway, report, fmt, template_bytes, material, check_active,
                                      review_deadline, settings.P4_MAX_REVISIONS)
        finally:
            gateway.deadline = max(gateway.deadline, monotonic() + 6)
        release(gateway, lease)
        review.update(refs)
        if product is None:
            return hold_report(lease, report, context, review)
        raw, verdict, structured, usage = product
        return persist_report(lease, report, fmt, raw, verdict, spec_sha, usage, structured, review)

    agenda = spec.get("source_review", {}).get("questions", [])
    # Keep user wording separate. The writer sees every deferred requirement and
    # the independent reviewer inventories them from the confirmed template.
    writing = writing_context(goal, spec, facts, sections, original_goal)
    if handoff := analysis_handoff(definition, facts, writing, notes):
        writing["analysis"] = handoff
    for req in binding.get("requirements", []):
        if req["origin"] != "source_review":
            continue
        writing["questions"].append(
            {
                "id": f"q{len(writing['questions'])}",
                "text": req["text"],
                "origin": "template",
                "span": req["span"],
                "required": True,
                "sections": [s["id"] for s in sections],
                "condition": "verified_evidence_or_specific_gap",
            }
        )
    style = presentation(spec)
    tone = {k: style[k] for k in ("style", "audience")}
    previous = dict(prior)
    if previous or agenda:
        try:
            previous["current_mode"] = gateway.review_mode()
            if agenda and previous["current_mode"] != "deepseek":
                raise ValueError("independent_source_review_required")
        except rr.REVIEW_ERRORS:
            release(gateway, lease)
            return hold_report(
                lease,
                report,
                context,
                {
                    "state": "needs_review",
                    "reason": "review_mode_unavailable",
                    "issues": [],
                    "history": [],
                    "plan": plan_record,
                },
            )
    evidence = rr.proof_packet(writing, facts)
    evidence.update(sources=sources, scope_hash=report.evidence_sha256)
    auditor = rr.Reviewer(
        gateway.review,
        rr.initial(
            [
                original_goal,
                original.get("analysis_goal"),
                report.request_goal,
                revision_note,
                *agenda,
            ],
            writing,
        ),
        evidence,
        plan_record,
        previous,
    )
    auditor.steps = original.get("analysis_steps", [])
    refs = {
        "sources_sha256": digest(sources),
        "spec_sha256": spec_sha,
        "revision_note": revision_note,
    }

    def hold(record):
        release(gateway, lease)
        return hold_report(lease, report, context, record | refs)

    if requires_review and (
        not plan_record
        or plan_record.get("decision") != "pass"
        or plan_record.get("plan_version_id") != str(report.analysis_plan_version_id)
        or original.get("active_plan_version") != str(report.analysis_plan_version_id)
    ):
        return hold(auditor.record("needs_review", reason="plan_review_missing"))
    if monotonic() >= review_deadline:
        return hold(auditor.record("needs_review", reason="revision_deadline"))
    partial = context.get("report_allow_partial") is True
    try:
        issues = auditor.calculate()
    except rr.REVIEW_ERRORS:
        return hold(
            auditor.record("needs_review", reason="calculation_review_unavailable")
        )
    if issues and not (partial and all(i["action"] == "supply" for i in issues)):
        return hold(
            auditor.record(
                "failed"
                if any(i["action"] == "reject" for i in issues)
                else "needs_review",
                reason="calculation_gap",
            )
        )
    if monotonic() >= review_deadline:
        return hold(auditor.record("needs_review", reason="revision_deadline"))
    if auditor.steps:
        writing["workflow_steps"] = auditor.progress()
    draft, usage = semantic(
        gateway,
        job,
        lease,
        "report",
        {
            "goal": report.request_goal,
            "presentation": {k: style[k] for k in ("style", "audience")},
            "writing": writing,
            "sections": sections,
            "claims": [
                {key: row[key] for key in ("claim_id", "metric", "method")}
                for row in facts.values()
            ],
        },
    )
    charts = verified_charts(
        job.user_id,
        report.claim_snapshot,
        {ref for s in sections for ref in s["chart_refs"]},
    )

    def make(candidate):
        structured = build_report(spec, facts, candidate, writing=writing)
        if binding:
            structured["delivery"]["analysis_key"] = binding["analysis_key"]
            for question in structured["delivery"]["questions"]:
                if question["origin"] == "template":
                    question["requirements"] = [
                        req["id"]
                        for req in binding["requirements"]
                        if req["origin"] == "source_review"
                        and req["span"] == question["span"]
                        and req["text"] == question["text"]
                    ]
                    if len(question["requirements"]) != 1:
                        raise ReportFailure("report_unbound_content")
                elif (
                    question["origin"] == "workflow"
                    or binding["goal"] == report.request_goal
                ):
                    question["requirements"] = [
                        req["id"]
                        for req in binding["requirements"]
                        if req["origin"] == "user"
                        and req["span"][0] <= question["span"][0]
                        and req["span"][1] >= question["span"][1]
                    ]
        rr.check_historical_text(old_facts, structured)
        structured["template_type"] = spec["template_type"]
        structured["delivery"]["source_sha256"] = sha256(template_bytes).hexdigest()
        for section in structured["sections"]:
            section["source_index"] = next(
                (
                    i
                    for i, s in enumerate(spec.get("source_sections", []))
                    if s["id"] == section["id"]
                ),
                None,
            )
            if fmt == "docx" and section["source_index"] is not None:
                origin = spec["source_sections"][section["source_index"]]
                section["table_index"] = next(
                    (
                        s["location"]["table"] - 1
                        for s in origin.get("signals", [])
                        if s.get("location", {}).get("table")
                    ),
                    None,
                )
        return structured

    def send(structured):
        result = gateway.office(
            "render", fmt, template=template_bytes, report=structured, charts=charts
        )
        raw = candidate_bytes(result, OFFICE_LIMIT)
        verdict = gateway.office(
            "verify",
            fmt,
            raw=raw,
            template=template_bytes,
            report=structured,
            charts=charts,
        )
        if verdict.get("passed") is True and (
            verdict.get("sha256") != sha256(raw).hexdigest()
            or verdict.get("template_sha256") != structured["delivery"]["source_sha256"]
            or verdict.get("render_mode") != "safe_style_projection"
            or verdict.get("byte_size") != len(raw)
            or verdict.get("checked_sections") != len(structured["sections"])
            or verdict.get("checked_rows")
            != sum(len(item["rows"]) for item in structured["sections"])
            or verdict.get("checked_charts")
            != sum(len(item["chart_refs"]) for item in structured["sections"])
        ):
            verdict = {"passed": False, "errors": ["artifact_receipt_mismatch"]}
        return raw, verdict

    def check_owner():
        # Release MySQL locks before any provider, CLI or Office operation.
        with Session(engine) as session:
            lease.lock(session)

    try:
        original_deadline = gateway.deadline
        gateway.deadline = review_deadline
        try:
            structured, raw, verdict, review = rr.audit_delivery(
                auditor,
                facts,
                tone,
                make,
                draft,
                send,
                partial,
                deadline=review_deadline,
                check_owner=check_owner,
            )
        finally:
            gateway.deadline = original_deadline
    except ReportFailure as exc:
        if str(exc) in {
            "report_invalid_draft",
            "report_unbound_content",
            "report_historical_text",
            "report_section_evidence_missing",
            "report_template_render_rejected",
            "report_metric_scope_mismatch",
        }:
            return hold(auditor.record("needs_review", reason=str(exc)))
        raise
    if review["state"] not in ("ready_for_review", "partial"):
        return hold(review)
    review.update(refs)
    usage["reviews"] = len([r for r in auditor.history if not r.get("reused")])
    release(gateway, lease)
    return persist_report(
        lease, report, fmt, raw, verdict, spec_sha, usage, structured, review
    )


def nonpublished(session: Session, job: WorkflowJob, context: dict, code: str) -> None:
    if job.phase == "report":
        report = session.get(
            GeneratedReport, as_uuid(context.get("report_id")), with_for_update=True
        )
        if (
            report
            and report.user_id == job.user_id
            and report.job_id == job.id
            and report.status == "pending"
        ):
            report.status, report.failure_code = "failed", code
            session.add(report)
    elif context.get("report_template_id"):
        from app.api.routes.reports import version_by_number

        template = session.get(
            ReportTemplate, as_uuid(context["report_template_id"]), with_for_update=True
        )
        if (
            template
            and template.user_id == job.user_id
            and template.workflow_id == job.workflow_id
        ):
            row = version_by_number(session, template, 1)
            if row.status == "pending":
                row.status, row.diagnostics = "failed", [{"code": code}]
                session.add(row)


def run_report_job(
    lease: WorkflowLease, job: WorkflowJob, context: dict
) -> WorkflowJob:
    from app.core.config import settings
    from app.services.workflow_runner import finish, locked_workflow, persist_remote

    try:
        if not settings.REPORT_WORKFLOWS_ENABLED:
            raise ReportFailure("report_disabled")
        gateway = ReportGateway(job.user_id, job.id)
        if job.phase == "report":
            gateway.deadline = monotonic() + settings.P4_REVIEW_SECONDS + 10
        with gateway.client:
            gateway.begin_thread()
            if not job.remote_intent:
                # External work can outlive a process. Persist capacity hold
                # first; subsequent workers reuse receipts for these arguments.
                persist_remote(lease, step="p4_office", hold=True)
            operation = run_template if job.phase == "report_template" else run_report
            try:
                return operation(gateway, lease, job, context)
            except GatewayFailure, ReportFailure:
                try:
                    release(gateway, lease)
                except GatewayFailure, ReportFailure:
                    pass
                raise
    except (GatewayFailure, ReportFailure) as error:
        code = str(error)
        if code not in FAILURES:
            code = (
                "report_source_unavailable"
                if job.phase == "report_template" and code == "gateway_http_422"
                else "report_release_unconfirmed"
                if code == "gateway_http_503" and job.remote_capacity_held
                else "report_gateway_receipt"
            )
        with Session(engine) as session:
            current = lease.lock(session)
            workflow = locked_workflow(session, current)
            nonpublished(session, current, context, code)
            advance_revision(
                session,
                workflow,
                current.phase,
                {"report_failed_check": code},
                expected_revision=current.context_revision,
            )
            return finish(session, current, workflow, "failed", code)


def reconcile_report_capacity(stop: Event) -> None:
    with Session(engine) as session:
        pending = session.exec(
            select(WorkflowJob)
            .where(
                col(WorkflowJob.phase).in_(PHASES),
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
            gateway = ReportGateway(job.user_id, job.id, seconds=5)
            with gateway.client:
                if not gateway.retire():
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
                session.commit()
