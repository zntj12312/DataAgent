import base64
import json
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest

from app.agents.contracts import AnalysisInput
from app.agents.deerflow import (
    DeerFlowAnalysisAgent,
    RemoteAnalysisError,
    unpack_bundle,
)


def synthetic_input(tmp_path):
    path = tmp_path / "sales.csv"
    path.write_bytes(b"amount\n1\n")
    return AnalysisInput(
        task_id=uuid4(),
        dataset_id=uuid4(),
        owner_id=uuid4(),
        title="Test",
        instruction="Original user text",
        analysis_type="summary",
        dataset_path=path,
        metadata={
            "row_count": 1,
            "column_count": 1,
            "columns": [{"name": "amount", "dtype": "int64"}],
        },
    )


def test_approved_input_profile_rejects_csv_before_any_remote_request(tmp_path):
    payload = synthetic_input(tmp_path)
    agent = DeerFlowAnalysisAgent(
        "http://127.0.0.1:18088",
        "synthetic-token",
        10,
        lambda *_: pytest.fail("Out-of-scope CSV should never establish a remote run"),
        transport=httpx.MockTransport(
            lambda _: pytest.fail("Unexpected outbound request")
        ),
        approved_inputs=frozenset({"0" * 64}),
    )
    with pytest.raises(RemoteAnalysisError) as error:
        agent.execute(payload)
    assert error.value.code == "unapproved_input"


def bundle(thread, run, digest):
    content = {
        "schema_version": "1.0",
        "input_sha256": digest,
        "scope": {
            "row_count": 1,
            "column_count": 1,
            "operations": ["schema", "describe"],
        },
        "evidence": [
            {
                "ref": "shape",
                "operation": "schema",
                "data": {
                    "columns": [
                        {
                            "name": "amount",
                            "dtype": "int64",
                            "missing_count": 0,
                            "missing_ratio": 0,
                            "nonfinite_count": 0,
                        }
                    ]
                },
            }
        ],
        "limitations": [],
        "artifacts": [{"name": "report.md"}, {"name": "result.json"}],
    }
    files = {
        "report.md": b"# Test report\n",
        "result.json": json.dumps(content).encode(),
    }
    return {
        "version": 1,
        "thread_id": str(thread),
        "run_id": str(run),
        "files": [
            {
                "name": filename,
                "size": len(raw),
                "sha256": sha256(raw).hexdigest(),
                "content": base64.b64encode(raw).decode(),
            }
            for filename, raw in files.items()
        ],
    }


def test_lost_run_response_replays_same_idempotency_request(tmp_path):
    payload = synthetic_input(tmp_path)
    run = uuid4()
    output = bundle(
        payload.task_id, run, sha256(payload.dataset_path.read_bytes()).hexdigest()
    )
    submissions = []
    persisted = []

    def respond(request):
        path = request.url.path
        assert (
            request.headers["X-DeerFlow-Owner-User-Id"]
            == "fastapi-" + payload.owner_id.hex
        )
        assert (
            request.headers["Cookie"] == "csrf_token=" + request.headers["X-CSRF-Token"]
        )
        if path == "/api/threads":
            return httpx.Response(200, json={"thread_id": str(payload.task_id)})
        files = {"files": [{"virtual_path": "/mnt/user-data/uploads/dataset.csv"}]}
        if path.endswith("/uploads/list"):
            return httpx.Response(200, json=files)
        if path.endswith("/runs"):
            submissions.append((request.headers["Idempotency-Key"], request.content))
            if len(submissions) == 1:
                raise httpx.ReadTimeout("Synthetic response loss")
            return httpx.Response(
                200,
                json={
                    "thread_id": str(payload.task_id),
                    "run_id": str(run),
                    "status": "success",
                },
            )
        assert path.endswith("/validated")
        return httpx.Response(200, json=output)

    agent = DeerFlowAnalysisAgent(
        "http://127.0.0.1:18088",
        "test-only-credential",
        5,
        lambda task, owner, value: persisted.append(value.model_copy()),
        transport=httpx.MockTransport(respond),
    )
    assert agent.execute(payload).report == "# Test report\n"
    assert len(submissions) == 2 and submissions[0] == submissions[1]
    assert b"Original user text" in submissions[0][1]
    assert (
        persisted[0].run_id is None
        and persisted[-1].run_id == run
        and persisted[-1].status == "validated"
    )


@pytest.mark.parametrize("mutation", ["unknown_artifact", "digest", "bad_base64"])
def test_verified_wire_bundle_rejects_invalid_content(mutation):
    thread, run, digest = uuid4(), uuid4(), "1" * 64
    output = bundle(thread, run, digest)
    if mutation == "unknown_artifact":
        output["files"][0]["name"] = "../outside.md"
    elif mutation == "digest":
        output["files"][0]["sha256"] = "0" * 64
    else:
        output["files"][0]["content"] = "~~~~"
    with pytest.raises(RemoteAnalysisError) as error:
        unpack_bundle(output, thread, run, digest, "summary")
    assert error.value.code == "artifact_mismatch"


def test_remote_business_budget_and_transport_errors_are_sanitized():
    with httpx.Client(
        base_url="http://127.0.0.1:18088",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                422, json={"detail": "model_budget_exceeded"}
            )
        ),
    ) as client:
        with pytest.raises(RemoteAnalysisError) as error:
            DeerFlowAnalysisAgent.request(
                client, "POST", "/validated", 10**9, headers={}
            )
        assert error.value.code == "gateway_usage_exceeded"
    with httpx.Client(
        base_url="http://127.0.0.1:18088",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                500, json={"detail": "private upstream details"}
            )
        ),
    ) as client:
        with pytest.raises(RemoteAnalysisError) as error:
            DeerFlowAnalysisAgent.request(
                client, "GET", "/api/threads/example", 10**9, headers={}
            )
        assert error.value.code == "gateway_unavailable" and "private" not in str(
            error.value
        )


def test_legacy_business_stats_preserve_exact_large_numeric_strings():
    thread, run, digest = uuid4(), uuid4(), "1" * 64
    output = bundle(thread, run, digest)
    entry = next(file for file in output["files"] if file["name"] == "result.json")
    raw = json.loads(base64.b64decode(entry["content"]))
    column = raw["evidence"][0]["data"]["columns"][0]
    exact = "18446744073709551615"
    raw["evidence"].append(
        {
            "ref": "described",
            "operation": "describe",
            "data": {
                "columns": [
                    column
                    | {
                        "dtype": "uint64",
                        "statistics": {
                            "valid_count": 1,
                            "minimum": exact,
                            "maximum": exact,
                            "q1": exact,
                        },
                    }
                ]
            },
        }
    )
    encoded = json.dumps(raw).encode()
    entry.update(
        content=base64.b64encode(encoded).decode(),
        size=len(encoded),
        sha256=sha256(encoded).hexdigest(),
    )
    stats = (
        unpack_bundle(output, thread, run, digest, "summary")
        .result_data.columns[0]
        .statistics
    )
    assert stats is not None and stats.maximum == exact and stats.q1 == exact
