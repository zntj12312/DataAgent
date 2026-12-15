"""Fixed internal P4 Gateway operations with native Run reconciliation."""

from base64 import b64decode, b64encode
from collections.abc import Callable
from hashlib import sha256
from time import monotonic, sleep
from uuid import UUID

from app.services.analysis_gateway import TERMINAL, AnalysisGateway
from app.services.report_content import REPORT_MODEL_WINDOW, ReportFailure
from app.services.workflow_gateway import GatewayFailure

WIRE_LIMIT = 6 * 1024 * 1024
ASSISTANT = "dataagent-p4"


class ReportGateway(AnalysisGateway):
    def __init__(self, user_id: UUID, job_id: UUID, *, seconds: int = 90) -> None:
        super().__init__(user_id, job_id)
        self.private = "/api/dataagent/v1/p4" + self.thread
        self.deadline = monotonic() + seconds

    def begin_thread(self) -> None:
        try:
            reply = self.request("GET", "/api" + self.thread, max_bytes=64_000)
        except GatewayFailure as error:
            if str(error) != "gateway_http_404":
                raise
            reply = self.request(
                "POST",
                "/api/threads",
                max_bytes=64_000,
                json={"thread_id": str(self.thread_id), "assistant_id": ASSISTANT},
            )
        if not isinstance(reply, dict) or reply.get("thread_id") != str(self.thread_id):
            raise ReportFailure("report_thread_mismatch")

    def office(self, operation: str, fmt: str, **packet) -> dict:
        template = packet.pop("template", None)
        if template is not None:
            packet["template_b64"] = b64encode(template).decode("ascii")
        raw = packet.pop("raw", None)
        if raw is not None:
            packet["content_b64"] = b64encode(raw).decode("ascii")
        if "charts" in packet:
            packet["charts"] = {
                ref: b64encode(data).decode("ascii")
                for ref, data in packet["charts"].items()
            }
        try:
            result = self.request(
                "POST",
                self.private + "/office",
                max_bytes=WIRE_LIMIT,
                read_timeout=(200 if packet.get("report", {}).get("protocol") == "model-cli.v2" else 48)
                if operation == "render" else 28,
                json=packet | {"operation": operation, "format": fmt},
            )
        except GatewayFailure as exc:
            if (
                operation == "render"
                and template is not None
                and str(exc) == "gateway_http_422"
            ):
                raise ReportFailure("report_template_render_rejected") from None
            raise
        if not isinstance(result, dict):
            raise ReportFailure("report_gateway_receipt")
        return result

    def review_mode(self):
        result = self.request("GET", self.private + "/review-mode", max_bytes=1024)
        if not isinstance(result, dict) or result.get("mode") not in {
            "offline",
            "deepseek",
        }:
            raise ReportFailure("report_review_unavailable")
        return result["mode"]

    def review(self, stage: str, context: dict, revision: int = 0) -> dict:
        from app.services.cleaning_storage import digest

        packet = {"stage": stage, "revision": revision, "context": context}
        result = self.request(
            "POST",
            self.private + "/review",
            max_bytes=128_000,
            read_timeout=170 if context.get("protocol") == "model-cli.v2" else 48,
            json=packet,
        )
        if (
            not isinstance(result, dict)
            or result.get("fingerprint") != digest(packet)
            or result.get("mode") not in ("offline", "deepseek")
        ):
            raise ReportFailure("report_review_unavailable")
        return result

    def recognize(
        self,
        operation: str,
        packet: dict,
        run: UUID | None,
        started: bool,
        before_submit: Callable[[], None],
        accepted: Callable[[UUID], None],
    ) -> tuple[dict, dict]:
        if run is None and started:
            run = self.resolve_run()
            accepted(run)
        if run is None:
            self.request(
                "POST",
                self.private + "/preparation",
                max_bytes=8_000,
                json={"operation": operation, "payload": packet},
            )
            before_submit()
            reply = self.request(
                "POST",
                "/api" + self.thread + "/runs",
                max_bytes=64_000,
                extra_headers={"Idempotency-Key": "p4-report-" + self.thread_id.hex},
                json={
                    "assistant_id": ASSISTANT,
                    "input": {
                        "messages": [
                            {
                                "role": "user",
                                "content": "Prepare structured report context.",
                            }
                        ]
                    },
                    "context": {
                        "interaction_mode": "autonomous",
                        "subagent_enabled": False,
                        "thinking_enabled": False,
                    },
                },
            )
            run = self.run_identity(reply)
            accepted(run)
        while True:
            status = self.get_status(run)
            if status in TERMINAL:
                if status != "success":
                    raise ReportFailure("report_model_failed")
                break
            if status not in {"pending", "running"}:
                raise ReportFailure("report_gateway_receipt")
            sleep(0.25)
        outcome = self.request(
            "GET", self.private + f"/runs/{run}/outcome", max_bytes=128_000
        )
        if not isinstance(outcome, dict) or not isinstance(outcome.get("result"), dict):
            raise ReportFailure("report_gateway_receipt")
        usage = {
            key: outcome[key]
            for key in ("model_calls", "tokens", "wall_ms")
            if type(outcome.get(key)) is int and 0 <= outcome[key]
        }
        if (
            set(usage) != {"model_calls", "tokens", "wall_ms"}
            or not 1 <= usage["model_calls"] <= 4
            or usage["tokens"] > REPORT_MODEL_WINDOW
            or usage["wall_ms"] > 1_000_000
        ):
            raise ReportFailure("report_model_budget")
        return outcome["result"], usage

    def retire(self) -> bool:
        reply = self.request("POST", self.private + "/retire", max_bytes=8_000, json={})
        return isinstance(reply, dict) and reply.get("released") is True


def candidate_bytes(packet: dict, size_limit: int) -> bytes:
    content = packet.get("content_b64")
    if not isinstance(content, str) or len(content) > 4 * ((size_limit + 2) // 3):
        raise ReportFailure("report_candidate_invalid")
    try:
        raw = b64decode(content, validate=True)
    except ValueError:
        raise ReportFailure("report_candidate_invalid") from None
    if (
        len(raw) > size_limit
        or not raw.startswith(b"PK\x03\x04")
        or sha256(raw).hexdigest() != packet.get("sha256")
    ):
        raise ReportFailure("report_candidate_invalid")
    return raw
