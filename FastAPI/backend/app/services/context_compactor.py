"""Compact explicitly expired working context into a recoverable revision."""

from typing import Literal, TypedDict

from sqlmodel import Session

from app.services.workflow_context import advance_revision, read_revision
from app.workflow_models import WorkflowContextRevision, WorkflowRun

_EXPIRED_FIELDS = ("expired_transcript", "expired_tool_outputs")
_RETAINED_SECTIONS = (
    "plan_ref",
    "plan_refs",
    "rule_refs",
    "evidence_refs",
    "decision_summary_refs",
    "unresolved_items",
    "disagreements",
    "failed_checks",
    "active_analysis_plan",
    "active_plan_version",
    "execution_attempt_ref",
    "code_ref",
    "claim_refs",
    "verification_refs",
    "delivery",
    "report_binding",
    "analysis_coverage",
    "analysis_pending",
    "plan_review",
    "analysis_purpose",
    "report_template_version",
    "report_claim_refs",
    "report_verification_refs",
    "report_evidence_sha256",
    "report_unresolved_rules",
    "report_failed_check",
    "report_review",
    "report_adoption",
    "review_recalculation",
    "remaining_budget",
    "last_committed_effect_id",
)


class ContextCompactionSummary(TypedDict):
    strategy_version: Literal[1]
    archived_context_revision: int
    archived_fields: list[str]
    retained_sections: list[str]


def compact_workflow_context(
    session: Session, workflow: WorkflowRun, *, expected_revision: int
) -> WorkflowContextRevision | None:
    """Append a compact revision while the caller holds the owner-scoped row lock.

    The caller must also validate its current lease if acting as a worker.
    Only the named expired fields are compacted. Structured decisions and
    evidence stay in their existing sections. The prior revision can be read
    with the same workflow and owner to recover the original payload.
    """
    if workflow.context_revision != expected_revision:
        raise ValueError("workflow_context_conflict")
    if expected_revision == 0:
        return None

    previous = read_revision(session, workflow.user_id, workflow.id, expected_revision)
    if previous is None:
        raise ValueError("workflow_context_missing")
    context = previous.context_json
    archived_fields = [field for field in _EXPIRED_FIELDS if context.get(field)]
    if not archived_fields:
        return None

    summary = ContextCompactionSummary(
        strategy_version=1,
        archived_context_revision=previous.revision,
        archived_fields=archived_fields,
        retained_sections=[key for key in _RETAINED_SECTIONS if key in context],
    )
    # Revisions merge the previous context, so explicitly clear the archived fields.
    return advance_revision(
        session,
        workflow,
        workflow.phase,
        dict.fromkeys(archived_fields) | {"context_compaction": summary},
        expected_revision=expected_revision,
    )
