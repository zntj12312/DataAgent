"""P1/P2 to P3 with real Linux workers, Gateway checkpoint and isolated execution."""

import json
import os
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, until

pytestmark = pytest.mark.skipif(
    os.getenv("P3_DOCKER_TESTS") != "1",
    reason="Requires the isolated P3 Docker profile",
)

CSV = (
    "月份,地区,营收,成本\n"
    "2026-01,北区,10,5\n2026-01,南区,20,10\n"
    "2026-02,北区,14,7\n2026-02,南区,30,15\n"
    "2026-03,北区,20,10\n2026-03,南区,40,20\n"
).encode()
SCHEMA = {
    "fields": [
        {
            "field_id": key,
            "display_name": label,
            "description": label,
            "data_type": kind,
            "unit": unit,
            "semantic_definition": label,
        }
        for key, label, kind, unit in (
            ("month", "月份", "month", None),
            ("region", "地区", "text", None),
            ("sales", "营收", "decimal", None),
            ("cost", "成本", "decimal", None),
        )
    ]
}
FAULT = """
import json
import os
import signal
from pathlib import Path
from app.services import workflow_runner
from app.services.queue_worker import app

save = workflow_runner.persist_remote

def final_receipt_loss(lease, **changes):
    save(lease, **changes)
    marker = Path("/app/storage/reports/p3-worker-killed")
    if changes["step"] == "analysis_released" and lease.generation == 1 and not marker.exists():
        marker.write_text(json.dumps({"job": str(lease.job_id), "owner": str(lease.owner)}), encoding="ascii")
        os.kill(os.getpid(), signal.SIGKILL)

workflow_runner.persist_remote = final_receipt_loss
"""

DB_AUDIT = """
import json
from pathlib import Path
from sys import argv
from uuid import UUID
from sqlmodel import Session, col, select
from app.analysis_models import AnalysisPlan, ClaimVerification
from app.cleaning_models import ExecutionAttempt
from app.core.db import engine
from app.services.execution_lease import LeaseLost, WorkflowLease
from app.workflow_models import WorkflowContextRevision, WorkflowJob

job_id = UUID(argv[1])
fault = json.loads(Path("/app/storage/reports/p3-worker-killed").read_text())
assert fault["job"] == str(job_id)
with Session(engine) as session:
    try:
        WorkflowLease(job_id, 1, UUID(fault["owner"])).lock(session)
    except LeaseLost:
        pass
    else:
        raise AssertionError("P3 old lease remained valid")
    job = session.get(WorkflowJob, job_id)
    attempts = session.exec(select(ExecutionAttempt).where(
        col(ExecutionAttempt.job_id) == job_id
    ).order_by(col(ExecutionAttempt.attempt_number))).all()
    assert len(attempts) == 1
    assert [row.generation for row in attempts] == [2]
    assert all(row.candidate_id and row.code_id for row in attempts)
    plans = session.exec(select(AnalysisPlan).where(col(AnalysisPlan.workflow_job_id) == job_id)).all()
    assert len(plans) == 1 and plans[0].active_number == 1
    revisions = session.exec(select(WorkflowContextRevision).where(
        col(WorkflowContextRevision.workflow_id) == job.workflow_id
    ).order_by(col(WorkflowContextRevision.revision))).all()
    final = revisions[-1].context_json
    assert final["last_committed_effect_id"] == str(job.id)
    assert final["remaining_budget"]["executions"] >= 0
    assert len(final["claim_refs"]) == len(final["verification_refs"]) == 3
    assert all(session.get(ClaimVerification, UUID(ref)).result["status"] == "submitted"
               for ref in final["verification_refs"])
    print(json.dumps({"run_id": str(job.gateway_run_id), "analysis_usage": final["analysis_usage"],
                      "execution_wall": final["execution_metrics"], "remaining": final["remaining_budget"]}))
"""


def test_native_submission_and_worker_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fault = tmp_path / "p3_fault.py"
    fault.write_text(FAULT, encoding="utf-8")
    config = {
        "WORKFLOWS_ENABLED": "true",
        "CLEANING_ENABLED": "true",
        "ANALYSIS_WORKFLOWS_ENABLED": "true",
        "WORKER_DATASET_MODE": "rw",
        "PROGRESS_STREAM_ENABLED": "true",
        "ANALYSIS_WORKER_SLOTS": "2",
        "ANALYSIS_LEASE_SECONDS": "6",
        "DEERFLOW_DEADLINE_SECONDS": "90",
        "P3_TOKEN_BUDGET": "0",
        "P3_DEADLINE_SECONDS": "95",
    }
    monkeypatch.setenv("R3_P3_ANALYSIS", "1")
    worker = {
        "environment": config | {"PYTHONPATH": "/p3-test"},
        "volumes": [f"{fault.as_posix()}:/p3-test/p3_fault.py:ro"],
        "command": [
            "celery",
            "-A",
            "p3_fault:app",
            "worker",
            "--pool=prefork",
            "--concurrency=2",
            "--without-gossip",
            "--without-mingle",
            "--loglevel=INFO",
        ],
    }
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            extra_env=config,
            worker_override=worker,
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=18) as client,
    ):
        live.compose("up", "-d", "publisher", "worker")
        user, stranger = owner(client), owner(client)

        def post(
            path: str, key: str, body: dict, headers: dict | None = None
        ) -> httpx.Response:
            return client.post(
                path,
                headers=(headers or user.headers) | {"Idempotency-Key": key},
                json=body,
            )

        def get(path: str) -> dict:
            return client.get(path, headers=user.headers).raise_for_status().json()

        def terminal(receipt, status="succeeded"):
            def current():
                reply = get(receipt["status_url"])
                if reply["status"] == status:
                    return reply
                if reply["status"] in {"failed", "succeeded", "cancelled"}:
                    (tmp_path / "worker-failure.log").write_text(
                        live.logs("worker"), encoding="utf-8"
                    )
                    pytest.fail(
                        f"Unexpected {reply['status']} at {reply['phase']}: {reply['failure_code']}"
                    )
                return None

            return until(current, 135)

        document = (
            client.post(
                API + "/source-documents",
                headers=user.headers,
                files={"file": ("p3-sales.csv", CSV, "text/csv")},
            )
            .raise_for_status()
            .json()
        )
        intake = (
            post(
                API + "/workflows",
                "p3-source",
                {
                    "goal": "按月份和地区登记营收和成本",
                    "document_ids": [document["id"]],
                    "target_schema": SCHEMA,
                },
            )
            .raise_for_status()
            .json()
        )
        terminal(intake)
        wf = API + f"/workflows/{intake['workflow_id']}"
        extraction = API + f"/extractions/{get(wf)['extraction_id']}"
        source_records = client.get(
            extraction + "/records", headers=user.headers
        ).raise_for_status()
        fact_id = next(
            field["id"]
            for field in source_records.json()["records"][0]["field_values"]
            if field["field_id"] == "sales"
        )
        published = (
            post(
                extraction + "/confirm",
                "p3-source-confirm",
                {
                    "version_id": source_records.json()["extraction_version_id"],
                },
                user.headers | {"If-Match": source_records.headers["ETag"]},
            )
            .raise_for_status()
            .json()
        )
        terminal(published)
        original_id = get(wf)["data_version_id"]

        clean = (
            post(
                API + f"/data-versions/{original_id}/cleaning-plans",
                "p3-clean-plan",
                {
                    "operations": [
                        {"op": "normalize", "field": "region", "mode": "strip"}
                    ],
                },
            )
            .raise_for_status()
            .json()
        )
        clean_url = API + f"/cleaning-plans/{clean['plan_id']}"
        preview = (
            post(
                clean_url + "/preview",
                "p3-clean-preview",
                {
                    "plan_version_id": clean["plan_version_id"],
                },
            )
            .raise_for_status()
            .json()
        )
        terminal(preview)
        clean_confirm = (
            post(
                clean_url + "/confirm",
                "p3-clean-confirm",
                {
                    "plan_version_id": clean["plan_version_id"],
                    "input_data_version_id": original_id,
                    "preview_fingerprint": get(clean_url)["preview_fingerprint"],
                },
            )
            .raise_for_status()
            .json()
        )
        terminal(clean_confirm)
        source_id = get(clean_url)["published_data_version_id"]
        assert (
            get(API + f"/data-versions/{source_id}")["parent_data_version_id"]
            == original_id
        )

        scope = {
            "kind": "analysis",
            "source_data_version_id": source_id,
            "workflow_id": intake["workflow_id"],
            "analysis_goal": "对比各地区每月营收、营收成本比和环比，生成已验证图表。",
            "metric_definitions": [
                {"id": "revenue", "method": "sum", "field": "sales"},
                {
                    "id": "cost_ratio",
                    "method": "ratio",
                    "field": "sales",
                    "other_field": "cost",
                },
                {"id": "growth", "method": "growth_rate", "field": "sales"},
            ],
            "dimensions": ["region"],
            "filters": [{"field": "sales", "op": "gte", "value": "10"}],
            "time_range": {
                "field": "month",
                "start": "2026-01",
                "end": "2026-04",
                "grain": "month",
            },
            "expected_outputs": ["table", "chart"],
        }
        assert (
            post(API + "/workflows", "p3-other", scope, stranger.headers).status_code
            == 404
        )
        assert (
            post(
                API + "/workflows", "p3-no-code", scope | {"python": "print(1)"}
            ).status_code
            == 422
        )
        receipt = post(API + "/workflows", "p3-native", scope).raise_for_status().json()
        assert (
            post(API + "/workflows", "p3-native", scope).raise_for_status().json()
            == receipt
        )
        assert (
            post(
                API + "/workflows", "p3-native", scope | {"analysis_goal": "另一要求"}
            ).status_code
            == 409
        )
        assert terminal(receipt)["generation"] == 2
        state = get(wf)
        plan = get(wf + f"/analysis-plans/{state['analysis_plan_id']}")
        assert plan["version"]["number"] == 1
        assert plan["version"]["definition"]["filters"] == scope["filters"]
        verification_report = get(wf + "/claims")
        claims = verification_report["claims"]
        assert len(claims) == 3 and all(c["available"] for c in claims)
        verified = {
            claim["metric_id"]: claim
            for claim in claims
            if claim["available"]
        }
        assert set(verified) == {"revenue", "cost_ratio", "growth"}
        rev = verified["revenue"]
        months = {
            (row["groups"]["region"], row["period"]): Decimal(row["value"])
            for row in rev["value"]
        }
        assert months == {
            ("北区", "2026-01"): 10,
            ("南区", "2026-01"): 20,
            ("北区", "2026-02"): 14,
            ("南区", "2026-02"): 30,
            ("北区", "2026-03"): 20,
            ("南区", "2026-03"): 40,
        }
        assert {Decimal(row["value"]) for row in verified["cost_ratio"]["value"]} == {
            Decimal(2)
        }
        history = get(wf + f"/claims/{rev['claim_id']}/verifications")["verifications"]
        assert len(history) == 1 and history[0]["code"] == "submission_recorded"
        chart_url = wf + f"/claims/{rev['claim_id']}/chart"
        chart = client.get(chart_url, headers=user.headers).raise_for_status()
        assert chart.headers[
            "content-type"
        ] == "image/png" and chart.content.startswith(b"\x89PNG\r\n\x1a\n")
        assert client.get(chart_url, headers=stranger.headers).status_code == 404
        assert client.get(wf + "/claims", headers=stranger.headers).status_code == 404
        audit = json.loads(
            live.compose(
                "exec", "-T", "backend", "python", "-c", DB_AUDIT, receipt["job_id"]
            )
        )
        with httpx.Client(
            base_url=GATEWAY_URL, trust_env=False, timeout=10
        ) as remote_http:
            runs = (
                remote_http.get(
                    f"/api/threads/{receipt['job_id']}/runs",
                    headers=remote.headers(user.id),
                )
                .raise_for_status()
                .json()
            )
            assert [row["run_id"] for row in runs] == [audit["run_id"]]
            assert (
                remote_http.post(
                    f"/api/dataagent/v1/p3/threads/{receipt['job_id']}/execute",
                    headers=remote.headers(user.id),
                ).status_code
                == 404
            )
        with client.stream(
            "GET",
            receipt["events_url"],
            headers=user.headers | {"Last-Event-ID": "bad"},
        ) as events:
            assert events.is_success
            for line in events.iter_lines():
                if '"stage": "task_succeeded"' in line:
                    break
            else:
                pytest.fail("Missing committed terminal business progress")

        stats = (
            post(
                API + "/workflows",
                "p3-stats-fact",
                {
                    "kind": "analysis",
                    "source_data_version_id": source_id,
                    "analysis_goal": "请验证营收和成本 Pearson 相关性并复核原始首条营收记录",
                    "metric_definitions": [
                        {
                            "id": "association",
                            "method": "pearson",
                            "field": "cost",
                            "other_field": "sales",
                        }
                    ],
                    "assumptions": [
                        "paired complete rows; correlation does not establish causality"
                    ],
                    "fact_refs": [fact_id],
                },
            )
            .raise_for_status()
            .json()
        )
        terminal(stats)
        new_state = get(wf)
        filtered = get(
            wf + f"/claims?plan_version_id={new_state['analysis_plan_version_id']}"
        )["claims"]
        assert len(filtered) == 2
        assert {claim["claim_type"] for claim in filtered} == {"fact", "statistical"}
        assert all(claim["available"] for claim in filtered)
        fact = next(claim for claim in filtered if claim["claim_type"] == "fact")
        assert fact["value"] == "10" and fact["evidence_refs"] == [fact_id]
        original_location = fact["latest_verification"]["evidence_locations"][0]
        assert (
            original_location["ref"] == fact_id
            and original_location["location"]["kind"] == "csv"
        )
        assert original_location["location"]["row"] == 2

        rejected = (
            post(
                API + "/workflows",
                "p3-missing-source",
                {
                    "kind": "analysis",
                    "source_data_version_id": source_id,
                    "analysis_goal": "复核无来源声明",
                    "fact_refs": [str(uuid4())],
                },
            )
            .raise_for_status()
            .json()
        )
        assert terminal(rejected, "failed")["failure_code"] == "analysis_incomplete"
        bad_state = get(wf)
        rejected_claims = get(
            wf + f"/claims?plan_version_id={bad_state['analysis_plan_version_id']}"
        )["claims"]
        assert rejected_claims == []
        assert (
            get(API + f"/data-versions/{source_id}")["parent_data_version_id"]
            == original_id
        )
        summary = {
            "scope": scope,
            "recovery": audit,
            "claims": claims,
            "statistics_and_source_fact": filtered,
            "unverified_source": rejected_claims,
            "published_chart_bytes": len(chart.content),
        }
        (tmp_path / "p3-evidence.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
