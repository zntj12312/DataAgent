"""Sync HTTP adapter. Evidence and PNG validation stay in the 3.12 Gateway."""

import base64
import binascii
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from hashlib import sha256
from secrets import token_hex
from time import monotonic, sleep
from typing import Any, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agents.contracts import (
    AnalysisData,
    AnalysisError,
    AnalysisInput,
    AnalysisOutput,
    AnalysisType,
    ArtifactName,
    ArtifactReceipt,
)
from app.agents.scope import EvidenceScope, ScopeError, build_scope, numeric_dtype
from app.services.dataset_storage import UploadTooLarge, read_bounded

MAX_UPLOAD = 2 * 1024 * 1024
MAX_ENVELOPE = 1_500_000
BOUNDARY = "\n<A4_STRUCTURED_REQUEST>\n"
UPLOAD_PATH = "/mnt/user-data/uploads/dataset.csv"
ACTIVE = {"pending", "running"}
RUN_STATES = {*ACTIVE, "success", "error", "timeout", "interrupted"}
PUBLIC_ERROR = {
    "remote_submit_unconfirmed": "The remote analysis submission could not be confirmed",
    "gateway_unavailable": "The analysis service is unavailable",
    "deadline_exceeded": "The remote analysis timed out",
    "gateway_run_failed": "The remote analysis failed",
    "gateway_usage_exceeded": "The remote analysis budget was exhausted",
    "missing_columns": "The selected columns are not available in the dataset",
    "unknown_column": "The selected columns are not available in the dataset",
    "unsupported_analysis": "The requested analysis is not supported",
    "empty_result": "The requested analysis has no matching data",
    "no_eligible_numeric_values": "The selected columns have no eligible numeric values",
    "parameter_mismatch": "The analysis did not satisfy the selected columns or parameters",
    "missing_required_analysis": "The analysis did not complete every selected operation",
    "wrong_type": "A required analysis column has an incompatible data type",
    "invalid_arguments": "A required tool rejected its analysis parameters",
    "tool_failed": "The remote analysis could not execute a required tool",
    "invalid_scope": "The selected analysis options do not match the dataset",
    "artifact_mismatch": "The analysis output could not be verified",
    "unsupported_size": "The dataset exceeds the analysis service size limit",
    "unapproved_input": "This model profile accepts only approved synthetic datasets",
}


class RemoteAnalysisError(AnalysisError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(PUBLIC_ERROR.get(code, PUBLIC_ERROR["artifact_mismatch"]))


class RemoteRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thread_id: UUID
    run_id: UUID | None = None
    idempotency_key: str
    status: str
    failure_code: str | None = None
    phase: str | None = None
    validated_at: datetime | None = None


class VerifiedFile(ArtifactReceipt):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=4, max_length=350_000)


class VerifiedBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    thread_id: UUID
    run_id: UUID
    files: list[VerifiedFile] = Field(min_length=2, max_length=4)


def unpack_bundle(
    data: object,
    thread_id: UUID,
    run_id: UUID | None,
    digest: str,
    analysis_type: AnalysisType,
) -> AnalysisOutput:
    """Check HTTP framing and map the already-validated business schema."""
    try:
        bundle = VerifiedBundle.model_validate(data)
        if (bundle.thread_id, bundle.run_id) != (thread_id, run_id):
            raise ValueError
        files: dict[ArtifactName, bytes] = {}
        receipts = []
        for entry in bundle.files:
            raw = base64.b64decode(entry.content, validate=True)
            if (
                entry.name in files
                or len(raw) != entry.size
                or sha256(raw).hexdigest() != entry.sha256
            ):
                raise ValueError
            files[entry.name] = raw
            receipts.append(
                ArtifactReceipt(name=entry.name, size=entry.size, sha256=entry.sha256)
            )
        result = json.loads(files["result.json"])
        if result["schema_version"] != "1.0" or result["input_sha256"] != digest:
            raise ValueError
        if {entry["name"] for entry in result["artifacts"]} != files.keys():
            raise ValueError
        rows, width = result["scope"]["row_count"], result["scope"]["column_count"]
        evidence = {entry["operation"]: entry for entry in result["evidence"]}
        columns = {
            entry["name"]: entry | {"statistics": None, "anomalies": None}
            for entry in evidence["schema"]["data"]["columns"]
        }
        for operation in ("describe", "iqr"):
            if operation in evidence:
                for entry in evidence[operation]["data"]["columns"]:
                    columns[entry["name"]].update(entry)
        iqr = evidence.get("iqr", {}).get("data", {})
        data = AnalysisData.model_validate(
            {
                "analysis_type": analysis_type,
                "row_count": rows,
                "column_count": width,
                "numeric_column_count": sum(
                    numeric_dtype(column["dtype"]) for column in columns.values()
                ),
                "columns": list(columns.values()),
                "anomaly_count": iqr.get("anomaly_count"),
                "anomaly_details_truncated": iqr.get(
                    "anomaly_details_truncated", False
                ),
                "warnings": [],
                "limitations": result["limitations"],
                "schema_version": result["schema_version"],
                "input_sha256": digest,
                "operations": result["scope"]["operations"],
                "evidence_refs": [
                    {"ref": entry["ref"], "operation": entry["operation"]}
                    for entry in result["evidence"]
                ],
                "artifacts": receipts,
            }
        )
        text = files.pop("report.md").decode("utf-8")
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        UnicodeError,
        binascii.Error,
        ValidationError,
    ):
        raise RemoteAnalysisError("artifact_mismatch") from None
    return AnalysisOutput(
        summary=f"Analysis completed for {rows} rows and {width} columns.",
        result_data=data,
        report=text,
        artifacts=files,
    )


class DeerFlowAnalysisAgent:
    def __init__(
        self,
        endpoint: str,
        token: str,
        deadline: float,
        persist: Callable[[UUID, UUID, RemoteRun], None],
        *,
        transport: httpx.BaseTransport | None = None,
        approved_inputs: frozenset[str] | None = None,
        durable_execution: bool = False,
    ):
        self.endpoint = endpoint
        self.token = token
        self.deadline = deadline
        self.persist = persist
        self.transport = transport
        self.approved_inputs = approved_inputs
        self.durable_execution = durable_execution

    def client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.endpoint,
            timeout=5.0,
            trust_env=False,
            transport=self.transport,
        )

    def headers(self, owner: UUID) -> dict[str, str]:
        csrf = token_hex(24)
        return {
            "X-DeerFlow-Internal-Token": self.token,
            "X-DeerFlow-Owner-User-Id": "fastapi-" + owner.hex,
            "X-CSRF-Token": csrf,
            "Cookie": f"csrf_token={csrf}",
        }

    @staticmethod
    def request(
        client: httpx.Client,
        method: str,
        path: str,
        end: float,
        *,
        headers: dict[str, str],
        limit: int = MAX_ENVELOPE,
        retry: bool = False,
        **kwargs: Any,
    ) -> Any:
        for attempt in range(2 if retry else 1):
            time_left = end - monotonic()
            if time_left <= 0:
                raise RemoteAnalysisError("deadline_exceeded")
            try:
                with client.stream(
                    method, path, headers=headers, timeout=min(5, time_left), **kwargs
                ) as response:
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        if monotonic() > end:
                            raise RemoteAnalysisError("deadline_exceeded")
                        body.extend(chunk)
                        if len(body) > limit:
                            raise RemoteAnalysisError("artifact_mismatch")
                    if response.is_success:
                        return json.loads(body) if body else None
                    if response.status_code == 422 and path.endswith("/validated"):
                        reason = json.loads(body).get("detail")
                        code = (
                            {
                                "model_budget_exceeded": "gateway_usage_exceeded",
                                "context_budget_exceeded": "gateway_usage_exceeded",
                                "tool_budget_exceeded": "gateway_usage_exceeded",
                            }.get(reason, reason)
                            if isinstance(reason, str)
                            else None
                        )
                        raise RemoteAnalysisError(
                            code if code in PUBLIC_ERROR else "artifact_mismatch"
                        )
                    raise RemoteAnalysisError("gateway_unavailable")
            except httpx.TransportError:
                if attempt == int(retry):
                    raise RemoteAnalysisError(
                        "deadline_exceeded"
                        if monotonic() >= end
                        else "gateway_unavailable"
                    ) from None
            except ValueError, AttributeError:
                raise RemoteAnalysisError("artifact_mismatch") from None

    def execute(self, payload: AnalysisInput) -> AnalysisOutput:
        return self._execute(payload, None)

    def resume(
        self, payload: AnalysisInput, progress: Mapping[str, Any]
    ) -> AnalysisOutput:
        previous = RemoteRun.model_validate(progress)
        if (
            previous.thread_id != payload.task_id
            or previous.idempotency_key != self.idempotency_key(payload)
        ):
            raise RemoteAnalysisError("remote_submit_unconfirmed")
        if (
            previous.run_id is None
            and previous.status == "submitting"
            and previous.phase in {"thread_creation", "upload"}
        ):
            return self.execute(payload)
        return self._execute(payload, previous)

    @staticmethod
    def idempotency_key(payload: AnalysisInput) -> str:
        return "dataagent-a4-" + payload.task_id.hex

    def _execute(
        self, payload: AnalysisInput, previous: RemoteRun | None
    ) -> AnalysisOutput:
        owner = payload.owner_id
        if owner is None:
            raise RemoteAnalysisError("invalid_scope")
        try:
            raw = read_bounded(payload.dataset_path, MAX_UPLOAD)
        except UploadTooLarge:
            raise RemoteAnalysisError("unsupported_size") from None
        if not raw:
            raise RemoteAnalysisError("unsupported_size")
        if (
            self.approved_inputs is not None
            and sha256(raw).hexdigest() not in self.approved_inputs
        ):
            raise RemoteAnalysisError("unapproved_input")
        try:
            scope = build_scope(
                payload.analysis_type, payload.analysis_options, payload.metadata
            )
        except ScopeError:
            raise RemoteAnalysisError("invalid_scope") from None

        tracking = previous or RemoteRun(
            thread_id=payload.task_id,
            idempotency_key=self.idempotency_key(payload),
            status="submitting",
            phase="thread_creation",
        )
        headers = self.headers(owner)
        end = monotonic() + self.deadline
        thread = f"/api/threads/{tracking.thread_id}"
        self.persist(payload.task_id, owner, tracking)
        with self.client() as client:
            try:
                if previous is not None:
                    self.find_existing_run(client, tracking, thread, headers, end)
                    return self.finish_run(
                        client,
                        payload,
                        owner,
                        tracking,
                        thread,
                        headers,
                        end,
                        raw,
                        scope,
                    )
                return self.perform(
                    client, payload, owner, tracking, thread, headers, end, raw, scope
                )
            except RemoteAnalysisError as error:
                if (
                    self.durable_execution
                    and tracking.run_id is None
                    and tracking.phase == "remote_submission"
                    and error.code in {"gateway_unavailable", "deadline_exceeded"}
                ):
                    reconciled = tracking.model_copy()
                    try:
                        self.find_existing_run(
                            client,
                            reconciled,
                            thread,
                            headers,
                            max(end, monotonic() + 2),
                        )
                        return self.finish_run(
                            client,
                            payload,
                            owner,
                            reconciled,
                            thread,
                            headers,
                            end,
                            raw,
                            scope,
                        )
                    except RemoteAnalysisError as failure:
                        if reconciled.run_id and reconciled.status in ACTIVE:
                            self.cancel_owned(
                                client, payload, owner, reconciled, headers
                            )
                        elif failure.code == "remote_submit_unconfirmed":
                            reconciled.status = "reconcile_unconfirmed"
                        reconciled.failure_code = failure.code
                        self.persist(payload.task_id, owner, reconciled)
                        raise
                if (
                    not self.durable_execution
                    and tracking.run_id is None
                    and error.code
                    in {
                        "gateway_unavailable",
                        "deadline_exceeded",
                    }
                ):
                    tracking = self.reconcile(
                        owner, tracking.model_dump(mode="json"), monotonic() + 2
                    )
                elif tracking.run_id and tracking.status in ACTIVE:
                    self.cancel_owned(client, payload, owner, tracking, headers)
                elif error.code == "remote_submit_unconfirmed":
                    tracking.status = "reconcile_unconfirmed"
                tracking.failure_code = error.code
                self.persist(payload.task_id, owner, tracking)
                raise
            except KeyError, TypeError, ValueError, ValidationError:
                if tracking.run_id and tracking.status in ACTIVE:
                    self.cancel_owned(client, payload, owner, tracking, headers)
                tracking.failure_code = "artifact_mismatch"
                self.persist(payload.task_id, owner, tracking)
                raise RemoteAnalysisError("artifact_mismatch") from None
            except Exception:
                if tracking.run_id and tracking.status in ACTIVE:
                    self.cancel_owned(client, payload, owner, tracking, headers)
                raise

    def perform(
        self,
        client: httpx.Client,
        payload: AnalysisInput,
        owner: UUID,
        tracking: RemoteRun,
        thread: str,
        headers: dict[str, str],
        end: float,
        raw: bytes,
        scope: EvidenceScope,
    ) -> AnalysisOutput:
        data = self.request(
            client,
            "POST",
            "/api/threads",
            end,
            headers=headers,
            retry=True,
            json={"thread_id": str(tracking.thread_id), "assistant_id": "dataagent"},
        )
        if data["thread_id"] != str(tracking.thread_id):
            raise RemoteAnalysisError("artifact_mismatch")
        tracking.phase = "upload"
        uploads = self.request(
            client, "GET", thread + "/uploads/list", end, headers=headers
        )["files"]
        if not uploads:
            try:
                uploaded = self.request(
                    client,
                    "POST",
                    thread + "/uploads",
                    end,
                    headers=headers,
                    files={"files": ("dataset.csv", raw, "text/csv")},
                )
                uploads = uploaded["files"]
            except RemoteAnalysisError as error:
                if error.code != "gateway_unavailable":
                    raise
                uploads = self.request(
                    client, "GET", thread + "/uploads/list", end, headers=headers
                )["files"]
                if not uploads:
                    raise error
        if [entry.get("virtual_path") for entry in uploads] != [UPLOAD_PATH]:
            raise RemoteAnalysisError("artifact_mismatch")
        instruction = (
            payload.instruction
            + BOUNDARY
            + json.dumps(scope, ensure_ascii=False, allow_nan=False)
            + "\n</A4_STRUCTURED_REQUEST>"
        )
        tracking.phase = "remote_submission"
        if self.durable_execution:
            self.persist(payload.task_id, owner, tracking)
        record = self.request(
            client,
            "POST",
            thread + "/runs",
            end,
            retry=not self.durable_execution,
            headers=headers | {"Idempotency-Key": tracking.idempotency_key},
            json={
                "assistant_id": "dataagent",
                "input": {"messages": [{"role": "user", "content": instruction}]},
                "context": {
                    "interaction_mode": "autonomous",
                    "subagent_enabled": False,
                    "thinking_enabled": False,
                },
            },
        )
        self.update(tracking, record)
        return self.finish_run(
            client, payload, owner, tracking, thread, headers, end, raw, scope
        )

    def find_existing_run(
        self,
        client: httpx.Client,
        tracking: RemoteRun,
        thread: str,
        headers: dict[str, str],
        end: float,
    ) -> None:
        try:
            if tracking.run_id is None:
                records = self.request(
                    client, "GET", thread + "/runs", end, headers=headers, retry=True
                )
                if not isinstance(records, list) or len(records) != 1:
                    raise RemoteAnalysisError("remote_submit_unconfirmed")
                record = records[0]
            else:
                record = self.request(
                    client,
                    "GET",
                    f"{thread}/runs/{tracking.run_id}",
                    end,
                    headers=headers,
                    retry=True,
                )
            self.update(tracking, record)
        except RemoteAnalysisError, KeyError, TypeError, ValueError:
            raise RemoteAnalysisError("remote_submit_unconfirmed") from None

    def finish_run(
        self,
        client: httpx.Client,
        payload: AnalysisInput,
        owner: UUID,
        tracking: RemoteRun,
        thread: str,
        headers: dict[str, str],
        end: float,
        raw: bytes,
        scope: EvidenceScope,
    ) -> AnalysisOutput:
        tracking.phase = "remote_execution"
        self.persist(payload.task_id, owner, tracking)
        run_path = thread + "/runs/" + str(tracking.run_id)
        while tracking.status in ACTIVE:
            sleep(max(0, min(0.35, end - monotonic())))
            self.update(
                tracking, self.request(client, "GET", run_path, end, headers=headers)
            )
        self.persist(payload.task_id, owner, tracking)
        if tracking.status not in {"success", "error"}:
            raise RemoteAnalysisError(
                "deadline_exceeded"
                if tracking.status == "timeout"
                else "gateway_run_failed"
            )
        digest = sha256(raw).hexdigest()
        tracking.phase = "evidence_validation"
        response = self.request(
            client,
            "POST",
            f"/api/dataagent/v1/threads/{tracking.thread_id}/runs/{tracking.run_id}/validated",
            end,
            headers=headers,
            json={"input_sha256": digest, "scope": scope},
        )
        if tracking.status != "success":
            raise RemoteAnalysisError("gateway_run_failed")
        output = unpack_bundle(
            response, tracking.thread_id, tracking.run_id, digest, payload.analysis_type
        )
        tracking.status = "validated"
        tracking.validated_at = datetime.now(UTC)
        self.persist(payload.task_id, owner, tracking)
        return output

    @staticmethod
    def update(tracking: RemoteRun, record: Mapping[str, Any]) -> None:
        run_id = UUID(record["run_id"])
        if (
            record["thread_id"] != str(tracking.thread_id)
            or record["status"] not in RUN_STATES
            or (tracking.run_id is not None and tracking.run_id != run_id)
        ):
            raise RemoteAnalysisError("artifact_mismatch")
        tracking.run_id, tracking.status = run_id, record["status"]

    def cancel_owned(
        self,
        client: httpx.Client,
        payload: AnalysisInput,
        owner: UUID,
        tracking: RemoteRun,
        headers: dict[str, str],
    ) -> None:
        if self.durable_execution:
            self.persist(payload.task_id, owner, tracking)
        self.cancel(client, tracking, headers)

    def cancel(
        self,
        client: httpx.Client,
        tracking: RemoteRun,
        headers: dict[str, str],
        *,
        end: float | None = None,
    ) -> None:
        path = f"/api/threads/{tracking.thread_id}/runs/{tracking.run_id}/cancel"
        try:
            self.request(
                client,
                "POST",
                path,
                end or monotonic() + 2,
                headers=headers,
                params={"action": "interrupt"},
            )
            tracking.status = "cancel_requested"
        except RemoteAnalysisError:
            tracking.status = "cancel_unconfirmed"

    def reconcile(
        self, owner: UUID, progress: Mapping[str, Any], end: float
    ) -> RemoteRun:
        tracking = RemoteRun.model_validate(progress)
        headers = self.headers(owner)
        with self.client() as client:
            try:
                path = f"/api/threads/{tracking.thread_id}/runs"
                if tracking.run_id:
                    self.update(
                        tracking,
                        self.request(
                            client,
                            "GET",
                            path + "/" + str(tracking.run_id),
                            end,
                            headers=headers,
                        ),
                    )
                else:
                    records = self.request(client, "GET", path, end, headers=headers)
                    if len(records) != 1:
                        tracking.status = "reconcile_unconfirmed"
                        return tracking
                    self.update(tracking, records[0])
                if tracking.status in ACTIVE:
                    self.cancel(client, tracking, headers, end=end)
            except RemoteAnalysisError, KeyError, TypeError, ValueError:
                tracking.status = "reconcile_unconfirmed"
        return tracking
