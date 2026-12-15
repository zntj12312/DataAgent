"""Fixed P3 private Gateway protocol and no-blind-replay run tracking."""

from collections.abc import Callable
from time import monotonic, sleep
from typing import Any
from uuid import UUID

from app.core.config import settings
from app.services.workflow_gateway import GatewayFailure, P1Gateway

ASSISTANT = "dataagent-p3"
RUN_INSTRUCTION = "Analyze the staged P3 data scope."
WIRE_LIMIT = 4 * 1024 * 1024
TERMINAL = {"success", "error", "interrupted", "timeout"}


class AnalysisGateway(P1Gateway):
    def __init__(self, user_id: UUID, thread_id: UUID) -> None:
        super().__init__(user_id, thread_id)
        self.deadline = monotonic() + settings.P3_DEADLINE_SECONDS
        self.private = "/api/dataagent/v1/p3" + self.thread

    def ensure_thread(self) -> None:
        try:
            thread = self.request("GET", "/api" + self.thread, max_bytes=64_000)
        except GatewayFailure as error:
            if str(error) != "gateway_http_404":
                raise
            thread = self.request(
                "POST",
                "/api/threads",
                max_bytes=64_000,
                json={"thread_id": str(self.thread_id), "assistant_id": ASSISTANT},
            )
        if not isinstance(thread, dict) or thread.get("thread_id") != str(
            self.thread_id
        ):
            raise GatewayFailure("analysis_thread_mismatch")

    def resolve_run(self) -> UUID:
        opened = self.request("GET", "/api" + self.thread + "/runs", max_bytes=96_000)
        if not isinstance(opened, list) or len(opened) != 1:
            raise GatewayFailure("analysis_submission_uncertain")
        return self.run_identity(opened[0])

    def released(self, run_id: UUID) -> bool:
        result = self.request(
            "POST",
            self.private + "/retire",
            max_bytes=4096,
            json={"run_id": str(run_id)},
        )
        if not isinstance(result, dict) or result.get("released") is not True:
            return False
        progress = self.request(
            "GET",
            f"/api/dataagent/v1{self.thread}/runs/{run_id}/progress",
            max_bytes=192_000,
        )
        receipts = (
            progress.get("metrics", {}).get("sandbox", {})
            if isinstance(progress, dict)
            else {}
        )
        return receipts.get("released", 0) >= receipts.get("acquired", 0)

    def get_status(self, run_id: UUID) -> str:
        reply = self.request(
            "GET", "/api" + self.thread + f"/runs/{run_id}", max_bytes=96_000
        )
        if self.run_identity(reply) != run_id:
            raise GatewayFailure("analysis_run_mismatch")
        state = reply.get("status")
        if not isinstance(state, str):
            raise GatewayFailure("analysis_run_mismatch")
        return state

    def analyze(
        self,
        preparation: dict[str, Any],
        run_id: UUID | None,
        started: bool,
        before_submit: Callable[[], None],
        record_run: Callable[[UUID], None],
        on_released: Callable[[], None],
    ) -> dict:
        if run_id is None and started:
            run_id = self.resolve_run()
            record_run(run_id)
        if run_id is None:
            self.request(
                "POST",
                self.private + "/preparation",
                max_bytes=32_000,
                json=preparation,
            )
            before_submit()
            accepted = self.request(
                "POST",
                "/api" + self.thread + "/runs",
                max_bytes=64_000,
                extra_headers={"Idempotency-Key": "p3-analysis-" + self.thread_id.hex},
                json={
                    "assistant_id": ASSISTANT,
                    # LangGraph counts middleware super-steps, not just model turns.
                    "config": {"recursion_limit": 10_000},
                    "input": {
                        "messages": [{"role": "user", "content": RUN_INSTRUCTION}]
                    },
                    "context": {
                        "interaction_mode": "autonomous",
                        "subagent_enabled": False,
                        "thinking_enabled": False,
                    },
                },
            )
            run_id = self.run_identity(accepted)
            record_run(run_id)
        while True:
            state = self.get_status(run_id)
            if state in TERMINAL:
                break
            if state not in ("running", "pending"):
                raise GatewayFailure("analysis_run_mismatch")
            sleep(0.35)
        for _ in range(5):
            try:
                released = self.released(run_id)
            except GatewayFailure as error:
                if str(error) not in {
                    "gateway_http_502",
                    "gateway_http_503",
                    "gateway_http_504",
                }:
                    raise
                released = False
            if released:
                on_released()
                break
            sleep(0.35)
        else:
            raise GatewayFailure("analysis_cleanup_unconfirmed")
        bundle = self.request(
            "GET",
            self.private + f"/runs/{run_id}/outcome",
            max_bytes=WIRE_LIMIT,
            read_timeout=10,
        )
        if not isinstance(bundle, dict) or bundle.get("run_id") != str(run_id):
            raise GatewayFailure("analysis_receipt_invalid")
        return bundle
