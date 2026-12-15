"""Lightweight probes for MySQL and local storage roots."""

import logging
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.observability import exception_event

logger = logging.getLogger(__name__)
CheckStatus = Literal["ok", "unavailable"]
probe_engine = create_engine(
    str(settings.DATABASE_URL),
    poolclass=NullPool,
    hide_parameters=True,
    connect_args={"connect_timeout": 2, "read_timeout": 2, "write_timeout": 2},
)


class ReadinessChecks(BaseModel):
    database: CheckStatus
    datasets: CheckStatus
    reports: CheckStatus


class Readiness(BaseModel):
    status: Literal["ready", "unavailable"]
    checks: ReadinessChecks


def _check_database() -> CheckStatus:
    try:
        with probe_engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as error:
        exception_event(logger, "readiness_database_unavailable", error)
        return "unavailable"
    return "ok"


def _check_storage(path: Path) -> CheckStatus:
    if path.is_dir() and os.access(path, os.R_OK | os.W_OK | os.X_OK):
        return "ok"
    return "unavailable"


def prepare_storage_roots() -> None:
    for component, path in (
        ("datasets", settings.DATASET_STORAGE_ROOT),
        ("reports", settings.REPORT_STORAGE_ROOT),
    ):
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            exception_event(
                logger, "storage_initialization_failed", error, component=component
            )


def check_readiness() -> Readiness:
    checks = ReadinessChecks(
        database=_check_database(),
        datasets=_check_storage(settings.DATASET_STORAGE_ROOT),
        reports=_check_storage(settings.REPORT_STORAGE_ROOT),
    )
    return Readiness(
        status="ready"
        if all(value == "ok" for value in checks.model_dump().values())
        else "unavailable",
        checks=checks,
    )
