"""Request correlation and safe, structured application events."""

import logging
from contextvars import ContextVar
from time import perf_counter
from traceback import extract_tb
from typing import cast
from uuid import UUID, uuid4

from sentry_sdk.types import Event, Hint
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings

_EVENT_FORMAT = "event=%s request_id=%s %s"
_REQUEST_ID = ContextVar("request_id", default="-")
_METHODS = frozenset(("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"))


def current_request_id() -> UUID | None:
    value = _REQUEST_ID.get()
    return UUID(value) if value != "-" else None


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.WARNING, format="%(levelname)s %(name)s %(message)s"
    )
    logging.getLogger("app").setLevel(settings.LOG_LEVEL)
    # The framework access log includes the raw URL and its query string.
    logging.getLogger("uvicorn.access").disabled = True


def event(
    logger: logging.Logger,
    name: str,
    *,
    level: int = logging.INFO,
    **fields: object,
) -> None:
    if logger.isEnabledFor(level):
        attributes = " ".join(f"{key}={value}" for key, value in fields.items())
        logger.log(level, _EVENT_FORMAT, name, _REQUEST_ID.get(), attributes)


def filter_sentry_event(data: Event, hint: Hint) -> Event | None:
    record = hint.get("log_record")
    if not isinstance(record, logging.LogRecord) or (
        not record.name.startswith("app.") or record.msg != _EVENT_FORMAT
    ):
        return None
    # Keep the app's safe event message and drop SDK-enriched request/user context.
    fields = (
        "event_id",
        "timestamp",
        "platform",
        "level",
        "logger",
        "logentry",
        "release",
        "environment",
    )
    return cast(Event, {key: value for key, value in data.items() if key in fields})


def exception_event(
    logger: logging.Logger,
    name: str,
    error: Exception,
    **fields: object,
) -> None:
    # Exception text, SQL, filenames, and locals can contain application data.
    frames = extract_tb(error.__traceback__, limit=-3)
    origin = "/".join(f"{frame.name}:{frame.lineno}" for frame in frames) or "-"
    event(
        logger,
        name,
        level=logging.ERROR,
        error_type=type(error).__name__,
        origin=origin,
        **fields,
    )


def _request_id(scope: Scope) -> str:
    candidate = Headers(scope=scope).get("X-Request-ID", "")
    if len(candidate) == 36:
        try:
            canonical = str(UUID(candidate))
        except ValueError:
            pass
        else:
            if candidate.lower() == canonical:
                return canonical
    return str(uuid4())


def _route(scope: Scope) -> str:
    # FastAPI stores the matched route, including templates for path parameters.
    path = getattr(scope.get("route"), "path", None)
    if not isinstance(path, str):
        return "<unmatched>"
    prefix = settings.API_V1_STR
    # Nested FastAPI routers may expose the leaf template without the API prefix.
    if scope["path"].startswith(f"{prefix}/") and not path.startswith(f"{prefix}/"):
        return prefix + path
    return path


logger = logging.getLogger(__name__)


class RequestTraceMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _request_id(scope)
        token = _REQUEST_ID.set(request_id)
        start = perf_counter()
        method = scope["method"] if scope["method"] in _METHODS else "OTHER"

        async def traced_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
                event(
                    logger,
                    "http_request",
                    method=method,
                    route=_route(scope),
                    status=message["status"],
                    elapsed_ms=f"{(perf_counter() - start) * 1000:.2f}",
                )
            await send(message)

        try:
            await self.app(scope, receive, traced_send)
        finally:
            _REQUEST_ID.reset(token)


class SafeErrorMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        response_started = False

        async def track_start(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, track_start)
        except Exception as error:
            exception_event(logger, "http_error", error, route=_route(scope))
            if response_started:
                # An in-flight response cannot safely be replaced.
                raise RuntimeError("HTTP response interrupted") from None
            unavailable = isinstance(error, (OperationalError, DatabaseTimeout)) or (
                isinstance(error, DBAPIError) and error.connection_invalidated
            )
            response = JSONResponse(
                {
                    "detail": "Service is unavailable"
                    if unavailable
                    else "Internal server error"
                },
                status_code=503 if unavailable else 500,
            )
            await response(scope, receive, send)
