"""Redacted metadata for one metered completion, including a possible pre-send reconnect."""

from dataclasses import dataclass, field
import ssl
from time import monotonic

import httpx


def _causes(exc):
    seen = set()
    while exc is not None and id(exc) not in seen and len(seen) < 12:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)


def failure_code(exc):
    """Only propagate our own finite error vocabulary through SDK wrappers."""
    for error in _causes(exc):
        code = getattr(error, "dataagent_failure", None)
        if isinstance(error, httpx.HTTPError) and code in (
            "model_connect_failed", "model_delivery_uncertain", "model_response_interrupted"
        ):
            return code
        if getattr(error, "status_code", None) in (401, 402, 403, 429, 500, 502, 503, 504):
            return "model_http_" + str(error.status_code)
    return None


def _classify(exc):
    if any(isinstance(e, ssl.SSLCertVerificationError) for e in _causes(exc)):
        return "connect", "tls_certificate"
    for kind, stage, reason in (
        (httpx.ConnectTimeout, "connect", "connect_timeout"),
        (httpx.ConnectError, "connect", "connect_error"),
        (httpx.PoolTimeout, "pool", "pool_timeout"),
        (httpx.WriteTimeout, "write", "write_timeout"),
        (httpx.WriteError, "write", "write_error"),
        (httpx.ReadTimeout, "headers", "read_timeout"),
        (httpx.ReadError, "headers", "read_error"),
        (httpx.RemoteProtocolError, "headers", "remote_protocol"),
    ):
        if isinstance(exc, kind):
            return stage, reason
    return "transport", "http_error"


@dataclass
class Exchange:
    started: float = field(default_factory=monotonic)
    reconnect_reason: str | None = None
    status: int | None = None
    kind: str | None = None
    received: int = 0

    def diagnostic(self, phase, reason):
        return (phase, reason, self.status, self.kind, self.received,
                int(1000 * (monotonic() - self.started)), self.reconnect_reason)

    def failed(self, ledger, attempt, exc, *, live):
        phase, reason = _classify(exc)
        unsent = phase in ("pool", "connect")
        if live and unsent and not self.reconnect_reason and reason != "tls_certificate":
            # No HTTP request bytes left this transport. Keep the same reservation.
            self.reconnect_reason = reason
            return
        timeout = isinstance(exc, httpx.TimeoutException)
        status = "timeout" if timeout else "transport_error"
        ledger.finish(attempt, "not_sent" if live and unsent else status,
                      (0, 0, 0) if live and unsent else None,
                      diagnostic=self.diagnostic(phase, reason))
        error = (httpx.ReadTimeout("DeepSeek request timed out.") if timeout
                 else httpx.ConnectError("DeepSeek request failed."))
        error.dataagent_failure = "model_connect_failed" if unsent else "model_delivery_uncertain"
        raise error from None

    def rejected(self, ledger, attempt, status):
        self.status = status
        ledger.finish(attempt, f"http_{status}", diagnostic=self.diagnostic("http", "provider_status"))

    @staticmethod
    def body_error(exc):
        return _classify(exc)[1] if exc else "incomplete_stream"

    @staticmethod
    def interrupted():
        error = httpx.ReadError("DeepSeek response interrupted.")
        error.dataagent_failure = "model_response_interrupted"
        return error
