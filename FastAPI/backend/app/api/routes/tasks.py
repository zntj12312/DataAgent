import logging
from collections.abc import Callable, Coroutine
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, func, select

from app.agents.contracts import ArtifactReceipt
from app.api.deps import CurrentUser, SessionDep, credentials_error, reusable_oauth2
from app.api.ownership import owned_results, owned_tasks
from app.core.config import settings
from app.core.observability import exception_event
from app.models import AnalysisResult, AnalysisTask, User
from app.schemas.tasks import ResultPublic, TaskPage, TaskPublic
from app.services import progress_sse, task_progress, tasks
from app.services.report_storage import ARTIFACT_MEDIA, read_artifact, read_report
from app.services.task_runner import TaskRunner

logger = logging.getLogger(__name__)


class TaskRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            if not await reusable_oauth2(request):
                raise credentials_error()
            try:
                return await handler(request)
            except SQLAlchemyError as error:
                exception_event(logger, "task_database_error", error, route=self.path)
                raise tasks.unavailable() from None

        return handle


router = APIRouter(prefix="/tasks", tags=["tasks"], route_class=TaskRoute)
PageLimit = Annotated[int, Query(ge=1, le=100)]


class MarkdownResponse(Response):
    media_type = "text/markdown"


def get_runner(request: Request) -> TaskRunner:
    return cast(TaskRunner, request.app.state.task_runner)


RunnerDep = Annotated[TaskRunner, Depends(get_runner)]


def find_task(
    session: Session,
    user: User,
    task_id: UUID,
    *,
    lock: Literal["read", "write"] | None = None,
) -> AnalysisTask | None:
    query = owned_tasks(user).where(AnalysisTask.id == task_id)
    if lock is not None:
        query = query.with_for_update(read=lock == "read")
    return session.exec(query).first()


def require_task(task: AnalysisTask | None) -> AnalysisTask:
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


def successful_result(session: Session, user: User, task_id: UUID) -> AnalysisResult:
    task = require_task(find_task(session, user, task_id, lock="read"))
    if task.status != "succeeded":
        raise HTTPException(
            status_code=409, detail="A successful analysis result is not available"
        )
    result = session.exec(
        owned_results(user).where(AnalysisResult.task_id == task.id)
    ).first()
    if result is None:
        raise tasks.unavailable()
    return result


@router.post("", status_code=410, deprecated=True)
def create_task(_current_user: CurrentUser) -> None:
    raise tasks.retired()


@router.get("")
def list_tasks(
    session: SessionDep,
    current_user: CurrentUser,
    offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    limit: PageLimit = 20,
    status: Literal["pending", "running", "succeeded", "failed"] | None = None,
    dataset_id: UUID | None = None,
) -> TaskPage:
    query = owned_tasks(current_user)
    if status is not None:
        query = query.where(AnalysisTask.status == status)
    if dataset_id is not None:
        query = query.where(AnalysisTask.dataset_id == dataset_id)
    total = session.exec(select(func.count()).select_from(query.subquery())).one()
    rows = session.exec(
        query.order_by(col(AnalysisTask.created_at).desc(), col(AnalysisTask.id).desc())
        .offset(offset)
        .limit(limit)
    )
    return TaskPage(
        data=[TaskPublic.model_validate(row) for row in rows],
        total=total,
        offset=offset,
        limit=limit,
    )


@router.get("/{task_id}")
def read_task(
    task_id: UUID, session: SessionDep, current_user: CurrentUser
) -> TaskPublic:
    return TaskPublic.model_validate(
        require_task(find_task(session, current_user, task_id))
    )


@router.get("/{task_id}/events", response_class=StreamingResponse)
def read_task_events(
    task_id: UUID,
    request: Request,
    session: SessionDep,
    current_user: CurrentUser,
    runner: RunnerDep,
    last_event_id: Annotated[str | None, Header()] = None,
) -> StreamingResponse:
    row = require_task(find_task(session, current_user, task_id))
    task, owner = task_progress.task_progress(row), current_user.id
    # The generator opens short individual sessions and never owns this request's connection.
    session.close()
    redis = getattr(request.app.state, "progress_redis", None)
    frames = (
        progress_sse.stream(
            redis,
            request.app.state.progress_reader,
            settings,
            task,
            owner,
            last_event_id,
        )
        if redis is not None and (task.queue_generation > 0 or task.status == "pending")
        else task_progress.stream(runner.agent, task, owner, last_event_id)
    )
    return StreamingResponse(
        frames,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/{task_id}/diagnostics")
def read_task_diagnostics(
    task_id: UUID,
    session: SessionDep,
    current_user: CurrentUser,
    runner: RunnerDep,
) -> dict[str, object]:
    row = require_task(find_task(session, current_user, task_id))
    task, owner = task_progress.task_progress(row), current_user.id
    session.close()
    return task_progress.diagnostics(runner.agent, task, owner)


@router.patch("/{task_id}", status_code=410, deprecated=True)
def update_task(task_id: UUID, session: SessionDep, current_user: CurrentUser) -> None:
    require_task(find_task(session, current_user, task_id))
    raise tasks.retired()


@router.delete("/{task_id}", status_code=204, response_class=Response)
def delete_task(task_id: UUID, session: SessionDep, current_user: CurrentUser) -> None:
    row = find_task(session, current_user, task_id, lock="write")
    if row is None:
        tasks.retry_report_cleanup(current_user.id, task_id)
    tasks.delete_task(session, require_task(row))


@router.post("/{task_id}/run", status_code=410, deprecated=True)
def run_task(task_id: UUID, session: SessionDep, current_user: CurrentUser) -> None:
    require_task(find_task(session, current_user, task_id))
    raise tasks.retired()


@router.get(
    "/{task_id}/result",
    responses={409: {"description": "No successful result"}},
    response_model_exclude_unset=True,
)
def read_result(
    task_id: UUID, session: SessionDep, current_user: CurrentUser
) -> ResultPublic:
    try:
        return ResultPublic.model_validate(
            successful_result(session, current_user, task_id)
        )
    except ValidationError as error:
        exception_event(logger, "task_result_invalid", error, task_id=task_id)
        raise tasks.unavailable() from None


@router.get(
    "/{task_id}/report",
    response_class=MarkdownResponse,
    responses={409: {"description": "No successful report"}},
)
def download_report(
    task_id: UUID, session: SessionDep, current_user: CurrentUser
) -> MarkdownResponse:
    result = successful_result(session, current_user, task_id)
    try:
        receipt = next(
            (entry for entry in artifact_manifest(result) if entry.name == "report.md"),
            None,
        )
        content = (
            read_artifact(current_user.id, task_id, receipt)
            if receipt
            else read_report(current_user.id, task_id)
        )
        return MarkdownResponse(
            content,
            headers=artifact_headers("report.md"),
        )
    except (OSError, UnicodeError, ValidationError) as error:
        exception_event(logger, "report_read_failed", error, task_id=task_id)
        raise tasks.unavailable() from None


def artifact_manifest(result: AnalysisResult) -> list[ArtifactReceipt]:
    return [
        ArtifactReceipt.model_validate(entry)
        for entry in result.result_data.get("artifacts") or []
    ]


def artifact_headers(name: str) -> dict[str, str]:
    return {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "Content-Disposition": f'attachment; filename="{name}"',
    }


@router.get("/{task_id}/artifacts/{name}", response_class=Response)
def download_artifact(
    task_id: UUID, name: str, session: SessionDep, current_user: CurrentUser
) -> Response:
    result = successful_result(session, current_user, task_id)
    try:
        receipt = next(
            (entry for entry in artifact_manifest(result) if entry.name == name), None
        )
        if receipt is None or name not in ARTIFACT_MEDIA:
            raise HTTPException(404, detail="Artifact not found")
        return Response(
            read_artifact(current_user.id, task_id, receipt),
            media_type=ARTIFACT_MEDIA[name],
            headers=artifact_headers(name),
        )
    except (OSError, ValidationError) as error:
        exception_event(logger, "artifact_read_failed", error, task_id=task_id)
        raise tasks.unavailable() from None
