"""Private, budgeted P1 calls through the existing Gateway identity."""

import json
from collections.abc import Callable
from time import monotonic, sleep
from typing import Any
from uuid import UUID

import httpx

from app.agents.deerflow import DeerFlowAnalysisAgent
from app.core.config import settings
from app.schemas.workflow_documents import DocumentParseResult
from app.services.workflow_storage import ARTIFACT_LIMIT
from app.workflow_models import SourceDocument

PREFIX = "/api/dataagent/v1/p1"
ASSISTANT = "dataagent-p1"


class GatewayFailure(ValueError):
    """A remote operation failed with a stable public category."""


class P1Gateway:
    def __init__(self, user_id: UUID, thread_id: UUID) -> None:
        credential = settings.DEERFLOW_INTERNAL_TOKEN
        if credential is None:
            raise GatewayFailure("gateway_unavailable")
        adapter = DeerFlowAnalysisAgent(
            settings.DEERFLOW_ENDPOINT,
            credential.get_secret_value(),
            settings.DEERFLOW_DEADLINE_SECONDS,
            lambda *_: None,
        )
        self.headers = adapter.headers(user_id)
        self.client = adapter.client()
        self.thread = f"/threads/{thread_id}"
        self.thread_id = thread_id
        self.deadline = monotonic() + settings.DEERFLOW_DEADLINE_SECONDS

    def enable_batch_parse(self) -> None:
        # Whole extraction job, including parsing. Must stay inside the Celery soft timeout.
        self.deadline += max(0,settings.P3_DEADLINE_SECONDS-settings.DEERFLOW_DEADLINE_SECONDS)

    def request(
        self,
        method: str,
        path: str,
        *,
        max_bytes: int = ARTIFACT_LIMIT,
        extra_headers: dict[str, str] | None = None,
        read_timeout: float = 8,
        **kwargs: Any,
    ) -> Any:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise GatewayFailure("gateway_deadline")
        try:
            timeout = httpx.Timeout(
                min(remaining, read_timeout), connect=min(remaining, 5)
            )
            with self.client.stream(
                method,
                path,
                headers=self.headers | (extra_headers or {}),
                timeout=timeout,
                **kwargs,
            ) as response:
                if not response.is_success:
                    raise GatewayFailure(f"gateway_http_{response.status_code}")
                data = bytearray()
                for chunk in response.iter_bytes():
                    if monotonic() > self.deadline:
                        raise GatewayFailure("gateway_deadline")
                    if len(data) + len(chunk) > max_bytes:
                        raise GatewayFailure("gateway_payload_limit")
                    data.extend(chunk)
                return json.loads(data) if data else None
        except httpx.TimeoutException, TimeoutError:
            raise GatewayFailure("gateway_deadline") from None
        except httpx.TransportError, json.JSONDecodeError:
            raise GatewayFailure("gateway_unavailable") from None

    def ensure_thread(self) -> None:
        try:
            result = self.request("GET", "/api" + self.thread, max_bytes=64_000)
        except GatewayFailure as error:
            if str(error) != "gateway_http_404":
                raise
            result = self.request(
                "POST",
                "/api/threads",
                max_bytes=64_000,
                json={"thread_id": str(self.thread_id), "assistant_id": ASSISTANT},
            )
        if not isinstance(result, dict) or result.get("thread_id") != str(
            self.thread_id
        ):
            raise GatewayFailure("gateway_thread_mismatch")

    def parse(self, document: SourceDocument, raw: bytes) -> DocumentParseResult:
        result = DocumentParseResult.model_validate(
            self.request(
                "POST",
                PREFIX + self.thread + f"/documents/{document.id}/parse",
                content=raw,
                extra_headers={"Content-Type": "application/octet-stream"},
                read_timeout=38,
                params={
                    "document_type": document.document_type,
                    "sha256": document.sha256,
                },
            )
        )
        if (
            result.document_id != document.id
            or result.document_type != document.document_type
        ):
            raise GatewayFailure("gateway_source_mismatch")
        return result

    def parse_batch(
        self, inputs: Any, *, blocks: bool = True
    ) -> list[DocumentParseResult]:
        manifest = []
        for doc, raw in inputs:
            item = self.request(
                "POST",
                PREFIX + self.thread + f"/documents/{doc.id}/stage",
                content=raw,
                extra_headers={"Content-Type": "application/octet-stream"},
                params={"document_type": doc.document_type, "sha256": doc.sha256},
            )
            if item != {"document_id": str(doc.id)}:
                raise GatewayFailure("gateway_source_mismatch")
            manifest.append(
                {
                    "document_id": str(doc.id),
                    "document_type": doc.document_type,
                    "digest": doc.sha256,
                }
            )
        response = self.request(
            "POST",
            PREFIX + self.thread + "/parse-batch",
            json={"sources": manifest, **({} if blocks else {"output": "documents"})},
            read_timeout=68,
        )
        results = [DocumentParseResult.model_validate(x) for x in response]
        for row, m in zip(results, manifest, strict=True):
            if (
                str(row.document_id) != m["document_id"]
                or row.document_type != m["document_type"]
                or row.document_metadata.get("sha256") != m["digest"]
            ):
                raise GatewayFailure("gateway_source_mismatch")
        return results

    def retire_parser(self) -> bool:
        receipt = self.request(
            "POST",
            PREFIX + self.thread + "/retire-parser",
            read_timeout=6,
            max_bytes=512,
        )
        return (
            isinstance(receipt, dict)
            and receipt.get("thread_id") == str(self.thread_id)
            and receipt.get("released") is True
        )

    def extract(
        self,
        preparation: dict[str, Any],
        run_id: UUID | None,
        submit_started: bool,
        before_submit: Callable[[], None],
        record_run: Callable[[UUID], None],
        on_terminal: Callable[[], None],
    ) -> dict[str, Any]:
        path = "/api" + self.thread + "/runs"
        if run_id is None and submit_started:
            listed = self.request("GET", path, max_bytes=192_000)
            if not isinstance(listed, list) or len(listed) != 1:
                raise GatewayFailure("gateway_submit_unconfirmed")
            run_id = self.run_identity(listed[0])
            record_run(run_id)
        if run_id is None:
            self.request(
                "POST",
                PREFIX + self.thread + "/extraction/preparation",
                json=preparation,
                max_bytes=16_000,
            )
            before_submit()
            accepted = self.request(
                "POST",
                path,
                max_bytes=64_000,
                extra_headers={"Idempotency-Key": f"p1-extract-{self.thread_id.hex}"},
                json={
                    "assistant_id": ASSISTANT,
                    "input": {
                        "messages": [
                            {
                                "role": "user",
                                "content": "Extract candidate fields for the staged P1 context.",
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
            run_id = self.run_identity(accepted)
            record_run(run_id)
        while True:
            result = self.request("GET", path + f"/{run_id}", max_bytes=96_000)
            terminal = self.confirm_terminal_release(result, run_id)
            status = result.get("status")
            if terminal:
                if preparation.get("discovery") and not self.retire_parser():
                    raise GatewayFailure("gateway_cleanup_unconfirmed")
                on_terminal()
            if status == "success":
                outcome = self.request(
                    "GET",
                    PREFIX + self.thread + f"/runs/{run_id}/extraction/outcome",
                    max_bytes=256_000,
                )
                if not isinstance(outcome, dict):
                    raise GatewayFailure("gateway_invalid_outcome")
                return outcome
            if status not in {"pending", "running"}:
                raise GatewayFailure("gateway_extraction_failed")
            sleep(0.4)

    def confirm_terminal_release(self, result: Any, run_id: UUID) -> bool:
        if self.run_identity(result) != run_id:
            raise GatewayFailure("gateway_run_mismatch")
        if result.get("status") not in {"success", "error", "interrupted", "timeout"}:
            return False
        self.confirm_release(run_id)
        return True

    def confirm_release(self, run_id: UUID) -> None:
        path = f"/api/dataagent/v1{self.thread}/runs/{run_id}/progress"
        for _ in range(8):
            progress = self.request("GET", path, max_bytes=192_000)
            receipts = progress.get("metrics", {}).get("sandbox", {})
            acquired, released = (
                receipts.get("acquired", 0),
                receipts.get("released", 0),
            )
            if acquired > 0 and released >= acquired:
                return
            sleep(0.25)
        raise GatewayFailure("gateway_cleanup_unconfirmed")

    def run_identity(self, result: Any) -> UUID:
        if not isinstance(result, dict) or result.get("thread_id") != str(
            self.thread_id
        ):
            raise GatewayFailure("gateway_run_mismatch")
        try:
            return UUID(str(result["run_id"]))
        except KeyError, ValueError:
            raise GatewayFailure("gateway_run_mismatch") from None
