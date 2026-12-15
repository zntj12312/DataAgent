"""Owner-scoped reads for versioned analysis plans and submitted results."""

import json
from datetime import datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import and_, or_
from sqlmodel import Session, col, select

from app.analysis_models import (
    submitted,
    AnalysisClaim,
    AnalysisPlan,
    AnalysisPlanVersion,
    ClaimVerification,
)
from app.api.deps import CurrentUser, SessionDep
from app.api.routes.workflows import PAGE_BYTES, missing
from app.workflow_models import WorkflowRun

router = APIRouter(tags=["analysis-workflows"])
PageLimit = Annotated[int, Query(ge=1, le=100)]
METRIC_FIELDS = ("id", "method", "field", "other_field", "unit", "null_policy")
TIME_FIELDS = ("field", "start", "end", "grain")
STAT_FIELDS = (
    "n",
    "n_other",
    "statistic",
    "pvalue",
    "mean",
    "lower",
    "upper",
    "confidence_level",
    "slope",
    "intercept",
    "rvalue",
    "stderr",
    "intercept_stderr",
)
BUDGET_FIELDS = (
    "attempts",
    "executions",
    "submissions",
    "model_calls",
    "seconds",
    "tokens",
)


def pick(content: Any, *fields: str) -> dict[str, Any]:
    return {
        key: content[key]
        for key in fields
        if isinstance(content, dict) and key in content
    }


def metric_view(metric: Any) -> dict[str, Any] | None:
    if not isinstance(metric, dict):
        return None
    return pick(metric, *METRIC_FIELDS) | {
        "parameters": pick(
            metric.get("parameters"),
            "multiplier",
            "min_samples",
            "alternative",
            "confidence_level",
        )
    }


def filters_view(filters: Any) -> list[dict[str, Any]]:
    if not isinstance(filters, list):
        return []
    return [pick(item, "field", "op", "value") for item in filters]


def budget_view(value: Any, key: str) -> dict[str, Any]:
    if type(value) is int and value >= 0:
        return {key: value}
    return pick(value, *BUDGET_FIELDS)


def definition_view(definition: dict[str, Any]) -> dict[str, Any]:
    return pick(
        definition,
        "analysis_goal",
        "dimensions",
        "assumptions",
        "expected_outputs",
        "aggregation_methods",
        "statistical_methods",
        "fact_refs",
    ) | {
        "metric_definitions": [
            metric_view(value) for value in definition.get("metric_definitions", [])
        ],
        "filters": filters_view(definition.get("filters")),
        "time_range": pick(definition.get("time_range"), *TIME_FIELDS) or None,
        "metric_scopes": {
            metric: {
                "dimensions": scope.get("dimensions", []),
                "time_range": pick(scope.get("time_range"), *TIME_FIELDS) or None,
            }
            for metric, scope in definition.get("metric_scopes", {}).items()
        },
        "execution_budget": budget_view(
            definition.get("execution_budget"), "executions"
        ),
    }


def scalar_view(value: Any) -> str | int | float | None:
    if isinstance(value, (str, int, float)):
        return value
    return None


def stat_view(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: scalar_view(item) for key, item in pick(value, *STAT_FIELDS).items()
        }
    return scalar_view(value)


def value_view(value: Any) -> Any:
    if not isinstance(value, list):
        return stat_view(value)
    return [
        {
            "groups": {key: scalar_view(group) for key, group in groups.items()}
            if isinstance(groups := item.get("groups"), dict)
            else {},
            "period": scalar_view(item.get("period")),
            "value": stat_view(item.get("value")),
        }
        for item in value
        if isinstance(item, dict)
    ]


def verification_view(verification: ClaimVerification) -> dict[str, Any]:
    result = verification.result
    public = {
        "verification_id": verification.id,
        "ordinal": verification.ordinal,
        "status": verification.status,
        "method": verification.method,
        "code": scalar_view(result.get("code")),
        "evidence_sha256": verification.evidence_sha256,
        "created_at": verification.created_at,
    } | {
        key: value_view(result.get(key))
        for key in ("proposed", "recomputed", "difference", "tolerance")
    }
    locations = result.get("evidence_locations")
    if isinstance(locations, list):
        public["evidence_locations"] = [
            pick(item, "ref", "document_id", "source_sha256")
            | {
                "location": pick(
                    item.get("location"),
                    "kind",
                    "page",
                    "sheet",
                    "row",
                    "column",
                    "table",
                    "paragraph",
                    "bbox",
                ),
            }
            for item in locations
            if isinstance(item, dict)
        ]
    chart_id = result.get("chart_artifact_id")
    if (submitted(verification) or verification.status == "passed") and isinstance(chart_id, str):
        try:
            public["chart_artifact_id"] = UUID(chart_id)
        except ValueError:
            pass
    return public


def claim_view(
    claim: AnalysisClaim, verification: ClaimVerification | None
) -> dict[str, Any]:
    payload = claim.claim
    formula = metric_view(payload.get("formula"))
    return {
        "claim_id": claim.id,
        "workflow_id": claim.workflow_id,
        "analysis_plan_version_id": claim.plan_version_id,
        "execution_attempt_id": claim.execution_attempt_id,
        "claim_type": claim.claim_type,
        "source_dataset_version": claim.source_data_version_id,
        "created_at": claim.created_at,
        "available": bool(
            verification and verification.claim_id == claim.id and verification.user_id == claim.user_id
            and verification.id == claim.latest_verification_id
            and claim.verification_status == verification.status
            and not verification.result.get("superseded")
            and (submitted(verification) or verification.status == "passed")
        ),
        "verification_status": claim.verification_status,
        "latest_verification_id": claim.latest_verification_id,
        "latest_verification": verification_view(verification)
        if verification
        else None,
        "verification_method": verification.method
        if verification
        else (formula or {}).get("method"),
        "formula": formula,
        "value": value_view(payload.get("value")),
        "filters": filters_view(payload.get("filters")),
        "time_period": pick(payload.get("time_period"), *TIME_FIELDS) or None,
    } | pick(payload, "claim_text", "metric_id", "unit", "group_by", "evidence_refs")


def require_workflow(session: Session, workflow_id: UUID, user_id: UUID) -> None:
    workflow = session.get(WorkflowRun, workflow_id)
    if workflow is None or workflow.user_id != user_id:
        raise missing()


def bounded_page(items: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    page: list[dict[str, Any]] = []
    used_bytes = 0
    for item in items[:limit]:
        used_bytes += (
            len(json.dumps(item, ensure_ascii=False, default=str).encode()) + 1
        )
        if used_bytes > PAGE_BYTES:
            if not page:
                raise HTTPException(422, "Analysis record exceeds preview limit")
            break
        page.append(item)
    return page


def claim_cursor(
    cursor: str,
    workflow_id: UUID,
    explicit_version: UUID | None,
) -> tuple[UUID | None, datetime, UUID]:
    try:
        raw_workflow, raw_version, raw_time, raw_id = cursor.split("|")
        version_id = None if raw_version == "-" else UUID(raw_version)
        created_at = datetime.fromisoformat(raw_time)
        if UUID(raw_workflow) != workflow_id or created_at.utcoffset() != timedelta(0):
            raise ValueError
        claim_id = UUID(raw_id)
    except ValueError:
        raise HTTPException(400, "Invalid claim cursor") from None
    if explicit_version is not None and explicit_version != version_id:
        raise HTTPException(400, "Claim cursor version mismatch")
    return version_id, created_at, claim_id


@router.get("/workflows/{workflow_id}/analysis-plans/{plan_id}")
def read_analysis_plan(
    workflow_id: UUID,
    plan_id: UUID,
    session: SessionDep,
    user: CurrentUser,
    version_id: UUID | None = None,
) -> dict[str, Any]:
    plan = session.get(AnalysisPlan, plan_id)
    if plan is None or plan.user_id != user.id or plan.workflow_id != workflow_id:
        raise missing()
    query = select(AnalysisPlanVersion).where(
        col(AnalysisPlanVersion.user_id) == user.id,
        col(AnalysisPlanVersion.workflow_id) == workflow_id,
        col(AnalysisPlanVersion.plan_id) == plan.id,
        col(AnalysisPlanVersion.source_data_version_id) == plan.source_data_version_id,
    )
    query = query.where(
        col(AnalysisPlanVersion.id) == version_id
        if version_id is not None
        else col(AnalysisPlanVersion.number) == plan.active_number
    )
    version = session.exec(query).one_or_none()
    if version is None:
        raise missing()
    return {
        "plan_id": plan.id,
        "workflow_id": plan.workflow_id,
        "workflow_job_id": plan.workflow_job_id,
        "source_data_version_id": plan.source_data_version_id,
        "input_fingerprint": plan.input_fingerprint,
        "active_number": plan.active_number,
        "version": {
            "plan_version_id": version.id,
            "number": version.number,
            "created_at": version.created_at,
            "plan_sha256": version.plan_sha256,
            "definition": definition_view(version.definition),
        },
    }


@router.get("/workflows/{workflow_id}/claims")
def read_claims(
    workflow_id: UUID,
    session: SessionDep,
    user: CurrentUser,
    plan_version_id: UUID | None = None,
    limit: PageLimit = 25,
    cursor: Annotated[str | None, Query(max_length=160)] = None,
) -> dict[str, Any]:
    require_workflow(session, workflow_id, user.id)
    position = claim_cursor(cursor, workflow_id, plan_version_id) if cursor else None
    if position:
        plan_version_id, _, _ = position
    query = (
        select(AnalysisClaim, ClaimVerification)
        .outerjoin(
            ClaimVerification,
            and_(
                col(ClaimVerification.user_id) == col(AnalysisClaim.user_id),
                col(ClaimVerification.claim_id) == col(AnalysisClaim.id),
                col(ClaimVerification.id) == col(AnalysisClaim.latest_verification_id),
            ),
        )
        .where(
            col(AnalysisClaim.user_id) == user.id,
            col(AnalysisClaim.workflow_id) == workflow_id,
        )
    )
    if plan_version_id is not None:
        version = session.get(AnalysisPlanVersion, plan_version_id)
        if (
            version is None
            or version.user_id != user.id
            or version.workflow_id != workflow_id
        ):
            raise missing()
        query = query.where(col(AnalysisClaim.plan_version_id) == plan_version_id)
    if position is not None:
        _, created_at, after_id = position
        query = query.where(
            or_(
                col(AnalysisClaim.created_at) > created_at,
                and_(
                    col(AnalysisClaim.created_at) == created_at,
                    col(AnalysisClaim.id) > after_id,
                ),
            )
        )
    rows = session.exec(
        query.order_by(col(AnalysisClaim.created_at), col(AnalysisClaim.id)).limit(
            limit + 1
        )
    ).all()
    claims = bounded_page(
        [claim_view(claim, verification) for claim, verification in rows], limit
    )
    next_cursor = None
    if len(claims) < len(rows):
        last = rows[len(claims) - 1][0]
        bound_version = plan_version_id.hex if plan_version_id else "-"
        next_cursor = f"{workflow_id.hex}|{bound_version}|{last.created_at.isoformat()}|{last.id.hex}"
    return {
        "plan_version_id": plan_version_id,
        "claims": claims,
        "next_cursor": next_cursor,
    }


@router.get("/workflows/{workflow_id}/claims/{claim_id}/verifications")
def read_claim_verifications(
    workflow_id: UUID,
    claim_id: UUID,
    session: SessionDep,
    user: CurrentUser,
    limit: PageLimit = 25,
    after: Annotated[int, Query(ge=0, lt=2**31)] = 0,
) -> dict[str, Any]:
    claim = session.get(AnalysisClaim, claim_id)
    if claim is None or claim.user_id != user.id or claim.workflow_id != workflow_id:
        raise missing()
    rows = session.exec(
        select(ClaimVerification)
        .where(
            col(ClaimVerification.user_id) == user.id,
            col(ClaimVerification.claim_id) == claim.id,
            col(ClaimVerification.ordinal) > after,
        )
        .order_by(col(ClaimVerification.ordinal))
        .limit(limit + 1)
    ).all()
    history = bounded_page([verification_view(row) for row in rows], limit)
    next_after = rows[len(history) - 1].ordinal if len(history) < len(rows) else None
    return {"claim_id": claim.id, "verifications": history, "next_after": next_after}
