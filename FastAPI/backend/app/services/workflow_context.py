"""Durable, owner-scoped task and working context revisions."""

from typing import Any
from uuid import UUID

from sqlmodel import Session, col, select

from app.workflow_models import WorkflowContextRevision, WorkflowRun


def read_revision(
    session: Session, user_id: UUID, workflow_id: UUID, revision: int
) -> WorkflowContextRevision | None:
    return session.exec(
        select(WorkflowContextRevision).where(
            col(WorkflowContextRevision.user_id) == user_id,
            col(WorkflowContextRevision.workflow_id) == workflow_id,
            col(WorkflowContextRevision.revision) == revision,
        )
    ).one_or_none()


def advance_revision(
    session: Session,
    workflow: WorkflowRun,
    phase: str,
    changes: dict[str, Any],
    *,
    expected_revision: int,
) -> WorkflowContextRevision:
    """Caller either created the Workflow or holds its row lock and current lease."""
    if workflow.context_revision != expected_revision:
        raise ValueError("workflow_context_conflict")
    previous = (
        read_revision(session, workflow.user_id, workflow.id, expected_revision)
        if expected_revision
        else None
    )
    if expected_revision and previous is None:
        raise ValueError("workflow_context_missing")
    context = previous.context_json if previous else {}
    revision = WorkflowContextRevision(
        user_id=workflow.user_id,
        workflow_id=workflow.id,
        revision=expected_revision + 1,
        phase=phase,
        context_json=context | changes,
    )
    workflow.phase = phase
    workflow.context_revision = revision.revision
    session.add(workflow)
    session.add(revision)
    session.flush()
    return revision


def role_step(role, version, status, summary="", parent=""):
    """Small projection of persisted receipts. Does not grant access or complete a job."""
    return {
        "role": role,
        "id": f"{role}-{version:02d}",
        "status": status,
        "parent": parent,
        "summary": " ".join(str(summary).split()),
    }


def input_steps(context):
    """Only use the owner-bound context already loaded for this job."""
    delivery = context.get("delivery") or {}
    binding = context.get("report_binding") or {}
    result = []
    if delivery.get("template") or binding.get("requirements"):
        result.append(
            role_step(
                "TEMPLATE",
                1,
                "已选用",
                f"模板要求 {len(binding.get('requirements', []))} 项",
            )
        )
    purpose = context.get("analysis_purpose") or delivery.get("purpose")
    if purpose:
        result.append(role_step("INTENT", 1, "用途已确定", purpose))
    if context.get("extraction_version_id"):
        result.append(
            role_step(
                "EXTRACT",
                1,
                "已保存",
                f"提取记录 {context.get('record_count', '未计数')}",
            )
        )
    if context.get("source_data_version_id"):
        result.append(role_step("DATA", 1, "已绑定", "当前分析使用已发布数据版本"))
    return result


def analysis_steps(packet, bundle, complete):
    """Carry only version edges and submission counts, never author/critic private state."""
    result = list(packet.get("review_context", {}).get("workflow_steps", []))
    if not complete:
        return result
    plans = bundle["plans"]
    definition = plans[-1]["definition"]
    n = definition.get("markdown_revision", len(plans))
    if n > packet["budget"]["model_calls"]:
        return result
    if "markdown_revision" in definition:
        for i in range(1, n):
            result.append(
                role_step(
                    "PLAN", i, "历史版本", parent=f"REVIEW-{i - 1:02d}" if i > 1 else ""
                )
            )
            result.append(
                role_step("REVIEW", i, "已有后续修订", parent=f"PLAN-{i:02d}")
            )
    result.append(
        role_step(
            "PLAN",
            n,
            "当前方案",
            "见已确认的分析说明",
            f"REVIEW-{n - 1:02d}"
            if n > 1 and "markdown_revision" in definition
            else "",
        )
    )
    review = plans[-1].get("review") or {}
    if review.get("decision") == "pass":
        result.append(
            role_step("REVIEW", n, "通过", review.get("notes", ""), f"PLAN-{n:02d}")
        )
    if tables := definition.get("result_tables"):
        result.append(
            role_step("LAYOUT", n, "已绑定", f"{len(tables)} 张表", f"REVIEW-{n:02d}")
        )
    for i, a in enumerate(bundle["attempts"], 1):
        if a["plan_version_id"] != plans[-1]["plan_version_id"]:
            continue
        result.append(
            role_step(
                "EXEC",
                i,
                a["status"],
                f"批次 {a.get('batch_index', 0)}",
                f"PLAN-{n:02d}",
            )
        )
        count = sum(
            c["receipt"]["status"] == "submitted"
            for c in bundle["claims"]
            if c.get("attempt_id") == a["attempt_id"]
        )
        if count:
            result.append(role_step("SUBMIT", i, "已提交", f"分析成果 {count} 项", f"EXEC-{i:02d}"))
    return result
