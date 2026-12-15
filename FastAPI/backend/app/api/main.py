from fastapi import APIRouter

from app.api.routes import auth, datasets, items, login, private, tasks, users, utils
from app.core.config import settings

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(datasets.router)
api_router.include_router(tasks.router)
api_router.include_router(login.router)
api_router.include_router(users.router)
api_router.include_router(utils.router)
api_router.include_router(items.router)


if settings.WORKFLOWS_ENABLED:
    from app.api.routes import workflow_cancel, workflows

    api_router.include_router(workflows.router)
    api_router.include_router(workflow_cancel.router)

if settings.CLEANING_ENABLED:
    from app.api.routes import cleaning

    api_router.include_router(cleaning.router)

if settings.ANALYSIS_WORKFLOWS_ENABLED:
    from app.api.routes import analysis_chart, analysis_workflow_reads

    api_router.include_router(analysis_workflow_reads.router)
    api_router.include_router(analysis_chart.router)

if settings.REPORT_WORKFLOWS_ENABLED:
    from app.api.routes import reports

    api_router.include_router(reports.router)

if settings.FASTAPI_ENV == "development":
    api_router.include_router(private.router)
