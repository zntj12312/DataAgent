"""Guided delivery uses the existing Workflow lease, immutable context and Outbox."""

from collections import Counter
from uuid import UUID

from fastapi import HTTPException
from sqlmodel import Session, col, select

from app.analysis_models import AnalysisClaim, ClaimVerification, submitted
from app.core.config import settings
from app.models import User
from app.schemas.analysis_workflow import AnalysisRequest
from app.schemas.report_workflow import ReportCreate
from app.services.cleaning_storage import digest
from app.services.document_evidence import EvidenceError
from app.services.report_content import ReportFailure
from app.services.workflow_context import advance_revision, read_revision
from app.services.workflow_gateway import GatewayFailure


def decide(gateway, context, documents):
    """Explicit user choices bypass the model. Never expose paths or document text."""
    state = context["delivery"]
    requested = state["requested"]
    goal = context["goal"]
    purpose, basis, mode = requested, goal, "user"
    if requested == "auto":
        packet = {
            "stage": "intent",
            "revision": 0,
            "context": {
                "goal": goal,
                "phase": "extract",
                "sources": dict(Counter(doc.document_type for _, doc in documents)),
                "template_sections": state["sections"],
            },
        }
        try:
            receipt = gateway.request(
                "POST",
                "/api/dataagent/v1/p4" + gateway.thread + "/review",
                json=packet,
                max_bytes=32000,
                read_timeout=22,
            )
            result = receipt["result"]
            mode = receipt["mode"]
            purpose, basis = result["purpose"], result["basis"]
            if (
                receipt["fingerprint"] != digest(packet)
                or mode not in ("deepseek", "offline")
                or purpose not in ("task", "report", "clarify")
                or not isinstance(basis, str)
                or not basis.strip()
                or basis not in goal
                or set(result) != {"purpose", "basis"}
            ):
                raise ValueError
        except (GatewayFailure, ValueError, TypeError, KeyError):
            return state | {
                "purpose": "clarify",
                "mode": "unavailable",
                "stop": "intent_unavailable",
            }
    stop = (
        "clarify"
        if purpose == "clarify"
        else (
            "template_required"
            if purpose == "report" and not state.get("template")
            else None
        )
    )
    return state | {"purpose": purpose, "mode": mode, "basis": basis, "stop": stop}


def import_schema(documents):
    """Infer only exact physical types for one rectangular CSV. No inferred units."""
    import re
    from datetime import date

    from app.schemas.workflow_documents import ExtractionSchema

    if (
        len(documents) != 1
        or documents[0].document_type != "csv"
        or documents[0].parse_status != "ok"
        or len(documents[0].tables) != 1
    ):
        return None
    table = documents[0].tables[0]
    if not table.header or len(table.rows) < 2:
        return None
    headers = table.rows[0].cells
    if not 1 <= len(headers) <= 100 or any(
        len(row.cells) != len(headers) for row in table.rows
    ):
        return None
    fields = []
    for i, head in enumerate(headers):
        if not isinstance(head.value, str) or not head.value.strip():
            return None
        name = head.value.strip()
        column = [row.cells[i] for row in table.rows[1:]]
        if any(
            c.location.column != head.location.column or c.data_type == "formula"
            for c in column
        ):
            return None
        values = [str(c.value) for c in column if c.value is not None and c.value != ""]
        kind = "text"
        if values and all(
            re.fullmatch(r"-?(?:0|[1-9][0-9]{0,29})(?:\.[0-9]{1,24})?", v)
            for v in values
        ):
            kind = "decimal" if any("." in v for v in values) else "integer"
        elif values and all(re.fullmatch(r"\d{4}-\d\d-\d\d", v) for v in values):
            try:
                for v in values:
                    date.fromisoformat(v)
                kind = "date"
            except ValueError:
                return None
        fields.append(
            {
                "field_id": f"col_{i + 1}",
                "display_name": name,
                "description": name,
                "semantic_definition": name,
                "data_type": kind,
                "required": False,
            }
        )
    try:
        return ExtractionSchema.model_validate({"fields": fields})
    except ValueError:
        return None


def exact_table(documents, output, records):
    # Only an unchanged one-to-one import can inherit the user's quick import
    # consent. Never silently select records or approve mappings/conflicts.
    if (
        len(documents) != 1
        or output.candidates
        or len(output.table_mappings) != 1
        or not records
        or any(r.review_status != "proposed" or r.conflict_group_id for r in records)
    ):
        return False
    doc = documents[0]
    if doc.document_type != "csv" or doc.parse_status != "ok" or len(doc.tables) != 1:
        return False
    from app.services.workflow_extraction import direct_csv_mapping

    try:
        direct = direct_csv_mapping(documents, output.extraction_schema)
    except EvidenceError:
        return False
    table = doc.tables[0]
    return (
        direct.table_mappings == output.table_mappings
        and len(records) == (len(table.rows) - 1) * len(table.rows[0].cells)
        and all(len(row.cells) == len(table.rows[0].cells) for row in table.rows)
    )


def handoff(session: Session, workflow, job):
    """Replace a completed job with at most one successor in the same commit.

    No extra admission or gate lock: this only transfers the already accepted
    workflow's place. The claim transaction still enforces both execution caps.
    """
    rev = read_revision(session, job.user_id, workflow.id, workflow.context_revision)
    if not rev:
        return
    ctx = rev.context_json
    delivery = ctx.get("delivery")
    if not delivery or delivery.get("stop") or job.remote_capacity_held:
        return
    if job.phase == "publish":
        if (
            delivery["version"] != ctx["extraction_version_id"]
            or delivery.get("next") != "analysis"
        ):
            return
    elif job.phase == "analysis":
        if (
            delivery.get("next") != "report"
            or delivery.get("analysis_key") != ctx.get("analysis_request_key")
            or delivery["purpose"] != "report"
            or ctx.get("last_committed_effect_id") != str(job.id)
        ):
            return
    else:
        return
    user = session.get(User, job.user_id)
    key = f"delivery-{job.id}"
    try:
        with session.begin_nested():
            if not user or not user.is_active:
                raise ValueError
            if job.phase == "publish":
                from app.services.analysis_admission import admit_analysis

                request = AnalysisRequest(
                    kind="analysis",
                    workflow_id=workflow.id,
                    source_data_version_id=UUID(ctx["data_version_id"]),
                    analysis_goal=ctx["goal"],
                    analysis_purpose=delivery["purpose"],
                )
                admit_analysis(request, session, user, key, continuation=delivery)
            else:
                from app.api.routes.reports import queue_report

                if (
                    not settings.REPORT_WORKFLOWS_ENABLED
                    or (ctx.get("plan_review") or {}).get("decision") != "pass"
                ):
                    raise ValueError
                active = UUID(ctx["active_plan_version"])
                records = session.exec(
                    select(AnalysisClaim, ClaimVerification)
                    .join(ClaimVerification, col(ClaimVerification.id) == col(AnalysisClaim.latest_verification_id))
                    .where(
                        col(AnalysisClaim.user_id) == job.user_id,
                        col(AnalysisClaim.workflow_id) == workflow.id,
                        col(AnalysisClaim.plan_version_id) == active,
                        col(ClaimVerification.user_id) == job.user_id,
                        col(ClaimVerification.claim_id) == col(AnalysisClaim.id),
                    )
                ).all()
                eligible = {
                    c.id for c, r in records
                    if c.verification_status == r.status and not r.result.get("superseded")
                    and (submitted(r) or r.status == "passed")
                }
                coverage = ctx.get("analysis_coverage") or {}
                if coverage.get("basis") == "plan_only":
                    if not coverage.get("complete") or coverage.get("plan_id") != str(active):
                        raise ValueError
                    # A corrected batch can supersede previously passing siblings.
                    # Keep the history, but carry only current proof IDs into P4.
                    eligible &= {
                        UUID(e["claim_id"]) for item in coverage["items"]
                        for e in item["evidence"]
                    }
                claims = [UUID(i) for i in ctx["claim_refs"] if UUID(i) in eligible]
                request_report = ReportCreate(
                    workflow_id=workflow.id,
                    data_version_id=UUID(ctx["source_data_version_id"]),
                    analysis_plan_version_id=active,
                    template_version_id=UUID(delivery["template"]),
                    claim_ids=claims,
                    report_goal=ctx["goal"],
                )
                queue_report(request_report, session, user, key, continuation=delivery)
    except (HTTPException, ValueError, ReportFailure, EvidenceError) as exc:
        # Preserve the valid completed stage and never resubmit a blocked transition.
        workflow.status = "needs_review"
        advance_revision(
            session,
            workflow,
            workflow.phase,
            {
                "delivery": delivery
                | {
                    "stop": "analysis_blocked"
                    if job.phase == "publish"
                    else "report_blocked",
                    "next": None,
                    "check": f"http_{exc.status_code}"
                    if isinstance(exc, HTTPException)
                    else "invalid_scope",
                }
            },
            expected_revision=rev.revision,
        )
