"""Owner-scoped download of a chart created by the trusted verifier."""

from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from app.analysis_models import (
    submitted,
    AnalysisClaim,
    AnalysisPlan,
    AnalysisPlanVersion,
    ClaimVerification,
)
from app.api.deps import CurrentUser, SessionDep
from app.services.analysis_runner import LIMIT
from app.services.dataset_storage import owned_file
from app.services.workflow_storage import checked_bytes, storage_root
from app.workflow_models import WorkflowArtifact

router = APIRouter(tags=["analysis"])


@router.get("/workflows/{workflow_id}/claims/{claim_id}/chart")
def verified_chart(
    workflow_id: UUID, claim_id: UUID, session: SessionDep, user: CurrentUser
) -> Response:
    claim = session.get(AnalysisClaim, claim_id)
    unavailable = HTTPException(404, "Chart unavailable")
    if (
        claim is None
        or claim.user_id != user.id
        or claim.workflow_id != workflow_id
        or claim.latest_verification_id is None
    ):
        raise unavailable
    current = session.get(ClaimVerification, claim.latest_verification_id)
    if (
        current is None
        or current.user_id != user.id
        or current.claim_id != claim.id
        or current.status != claim.verification_status
        or current.result.get("superseded")
        or (current.status != "passed" and not submitted(current))
    ):
        raise unavailable
    version = session.get(AnalysisPlanVersion, claim.plan_version_id)
    plan = session.get(AnalysisPlan, version.plan_id) if version else None
    if plan is None or plan.user_id != user.id or plan.workflow_id != workflow_id:
        raise unavailable
    try:
        key = UUID(current.result["chart_artifact_id"])
    except KeyError, ValueError, TypeError:
        raise unavailable from None
    record = session.get(WorkflowArtifact, key)
    if (
        record is None
        or record.user_id != user.id
        or record.job_id != plan.workflow_job_id
        or record.kind != "analysis_chart"
        or record.media_type != "image/png"
    ):
        raise unavailable
    image = owned_file(storage_root("artifacts"), user.id, record.id, ".png")
    if image.key != record.storage_key:
        raise unavailable
    try:
        raw = checked_bytes(image, record.sha256, LIMIT)
    except ValueError, OSError:
        raise unavailable from None
    return Response(
        raw,
        media_type="image/png",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'attachment; filename="analysis-chart.png"',
        },
    )
