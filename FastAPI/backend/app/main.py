import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from threading import BoundedSemaphore

import sentry_sdk
from anyio import create_task_group, sleep
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sentry_sdk.integrations.logging import LoggingIntegration
from starlette.concurrency import run_in_threadpool
from starlette.middleware.cors import CORSMiddleware

from app.agents.deerflow import DeerFlowAnalysisAgent
from app.api.main import api_router
from app.core.config import settings
from app.core.health import prepare_storage_roots
from app.core.observability import (
    RequestTraceMiddleware,
    SafeErrorMiddleware,
    configure_logging,
    event,
    exception_event,
    filter_sentry_event,
)
from app.core.redis import progress_read_pool, redis_lifespan
from app.services.analysis_agent import make_agent
from app.services.progress_sse import ProgressStateReader
from app.services.task_runner import (
    TaskRunner,
    persist_remote,
    reconcile_failed_remotes,
    recover_running_tasks,
)

logger = logging.getLogger(__name__)
FRONTEND_DIR = Path(__file__).parent / "frontend"


def custom_generate_unique_id(route: APIRoute) -> str:
    return f"{route.tags[0]}-{route.name}"


if settings.SENTRY_DSN and settings.FASTAPI_ENV != "development":
    sentry_sdk.init(
        dsn=str(settings.SENTRY_DSN),
        default_integrations=False,
        auto_enabling_integrations=False,
        integrations=[LoggingIntegration(level=None, event_level=logging.ERROR)],
        before_send=filter_sentry_event,
    )


async def retry_task_failures(runner: TaskRunner) -> None:
    while True:
        await sleep(1)
        if runner.has_unsettled_failure():
            await run_in_threadpool(runner.retry_failure)


async def reconcile_remote_runs(agent: DeerFlowAnalysisAgent) -> None:
    while True:
        await sleep(15)
        try:
            await run_in_threadpool(reconcile_failed_remotes, agent)
        except Exception as error:
            exception_event(logger, "remote_reconciliation_unavailable", error)


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    agent = make_agent(persist_remote)
    try:
        await run_in_threadpool(prepare_storage_roots)
        if settings.ANALYSIS_EXECUTION == "local":
            await run_in_threadpool(recover_running_tasks, agent)
    except Exception as error:
        exception_event(logger, "startup_failed", error)
        raise RuntimeError("Application startup failed") from None
    runner = TaskRunner(agent, settings.ANALYSIS_MAX_CONCURRENT)
    application.state.task_runner = runner
    application.state.dataset_upload_slots = BoundedSemaphore(
        settings.DATASET_MAX_CONCURRENT_UPLOADS
    )
    event(
        logger,
        "application_started",
        analysis_capacity=settings.ANALYSIS_MAX_CONCURRENT,
        upload_capacity=settings.DATASET_MAX_CONCURRENT_UPLOADS,
    )
    async with AsyncExitStack() as resources:
        redis = await resources.enter_async_context(redis_lifespan(settings))
        application.state.redis = redis
        application.state.progress_redis = None
        if settings.PROGRESS_STREAM_ENABLED and settings.ANALYSIS_EXECUTION == "celery":
            application.state.progress_redis = await resources.enter_async_context(
                progress_read_pool(settings)
            )
            application.state.progress_reader = ProgressStateReader()
        try:
            async with create_task_group() as group:
                if settings.ANALYSIS_EXECUTION == "local":
                    group.start_soon(retry_task_failures, runner)
                if isinstance(agent, DeerFlowAnalysisAgent):
                    group.start_soon(reconcile_remote_runs, agent)
                try:
                    yield
                finally:
                    group.cancel_scope.cancel()
                    event(logger, "application_stopped")
        finally:
            application.state.redis = None
            application.state.progress_redis = None


app = FastAPI(
    lifespan=lifespan,
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    generate_unique_id_function=custom_generate_unique_id,
)

app.add_middleware(SafeErrorMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.FRONTEND_HOST],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID", "Retry-After", "X-RateLimit-Scope", "ETag"],
)
app.add_middleware(RequestTraceMiddleware)


@app.exception_handler(RequestValidationError)
async def validation_error_response(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    # Validation inputs can contain credentials, even when the error is on another field.
    detail = [
        {field: error[field] for field in ("type", "loc", "msg")}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


app.include_router(api_router, prefix=settings.API_V1_STR)
frontend_index = FRONTEND_DIR / "index.html"
if (
    frontend_index.is_file()
    and 'name="dataagent-ui" content="native-v1.2"'
    in frontend_index.read_text(encoding="utf-8")
):
    app.frontend("/", directory=FRONTEND_DIR)
