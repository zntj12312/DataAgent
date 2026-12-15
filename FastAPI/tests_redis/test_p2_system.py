"""P1-to-P2 publication with real MySQL, Redis, Linux Celery, Gateway and AIO."""

import json
import os
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, until

pytestmark = pytest.mark.skipif(
    os.getenv("P2_DOCKER_TESTS") != "1", reason="Dedicated synthetic P2 Docker stack"
)
SOURCE = (
    "门店,类别,金额\n北京, 零售 ,9007199254740993.12\n北京, 零售 ,9007199254740993.12\n"
    "上海,在线,\n广州,批发,12.50\n"
).encode()
STANDARD = (
    "门店,类别,金额,amount_outlier\n北京,零售,9007199254740993.12,false\n"
    "上海,在线,0,false\n广州,批发,12.5,false\n"
).encode()

FAULT = """
import json
import os
import signal
from pathlib import Path
from app.services import cleaning_runner
from app.services.queue_worker import app

release = cleaning_runner.mark_released

def crash_after_release(lease, attempt_id, image):
    release(lease, attempt_id, image)
    with cleaning_runner.Session(cleaning_runner.engine) as session:
        row = session.get(cleaning_runner.WorkflowJob, lease.job_id)
        fail_this = row.phase == "clean_execute"
    if fail_this and lease.generation == 1:
        Path("/app/storage/reports/p2-stale-worker.json").write_text(json.dumps({
            "job": str(lease.job_id), "generation": lease.generation, "owner": str(lease.owner),
        }), encoding="ascii")
        os.kill(os.getpid(), signal.SIGKILL)

cleaning_runner.mark_released = crash_after_release
"""

DB_AUDIT = """
import json
from sys import argv
from uuid import UUID
from sqlmodel import Session, col, select
from app.cleaning_models import ExecutionAttempt
from app.core.db import engine
from app.services.cleaning_storage import source_snapshot
from app.services.dataset_storage import LocalDatasetStorage, owned_file
from app.services.execution_lease import LeaseLost, WorkflowLease
from app.services.workflow_storage import storage_root
from app.core.config import settings
from app.workflow_models import DataVersion, WorkflowContextRevision, WorkflowJob

old_id, new_id = map(UUID, argv[1:])
with Session(engine) as session:
    old, new = session.get(DataVersion, old_id), session.get(DataVersion, new_id)
    assert new.parent_version_id == old.id
    inherited = source_snapshot(old)
    old_key = inherited.rows[0]["id"]
    removed_key = inherited.rows[1]["id"]
    trace = json.loads(owned_file(storage_root("lineage"), new.user_id, new.id, ".json").live.read_bytes())
    assert trace["rows"][0]["row_id"] == old_key
    assert trace["deleted"] == {removed_key: "deduplicate"}
    assert len(session.exec(select(DataVersion).where(col(DataVersion.parent_version_id) == old.id)).all()) == 1
    from pathlib import Path
    failed = json.loads(Path("/app/storage/reports/p2-stale-worker.json").read_text(encoding="ascii"))
    try:
        WorkflowLease(UUID(failed["job"]), failed["generation"], UUID(failed["owner"])).lock(session)
    except LeaseLost:
        pass
    else:
        raise AssertionError("P2 stale lease remained valid")
    receipts = session.exec(select(ExecutionAttempt).where(
        col(ExecutionAttempt.job_id) == UUID(failed["job"])
    ).order_by(col(ExecutionAttempt.generation))).all()
    assert [receipt.status for receipt in receipts] == ["superseded", "succeeded"]
    assert receipts[1].candidate_id and receipts[1].verification_id
    job = session.get(WorkflowJob, UUID(failed["job"]))
    revisions = session.exec(select(WorkflowContextRevision).where(
        col(WorkflowContextRevision.workflow_id) == job.workflow_id,
    ).order_by(col(WorkflowContextRevision.revision))).all()
    compacted = [row.context_json["context_compaction"] for row in revisions
                 if row.context_json.get("context_compaction")]
    assert compacted and compacted[-1]["strategy_version"] == 1
    archived = {row.revision: row.context_json for row in revisions}
    assert archived[compacted[-1]["archived_context_revision"]]["expired_tool_outputs"]
    assert revisions[-1].context_json["failed_checks"][0]["code"] == "cleaning_validation_failed"
    csv = LocalDatasetStorage(settings.DATASET_STORAGE_ROOT).dataset(new.user_id, new.dataset_id).live.read_bytes()
    print(json.dumps({"rows": len(trace["rows"]), "csv": csv.decode(), "deleted": len(trace["deleted"])}))
"""


def test_isolated_cleaning_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fault = tmp_path / "p2_fault.py"
    fault.write_text(FAULT, encoding="utf-8")
    config = {
        "WORKFLOWS_ENABLED": "true",
        "CLEANING_ENABLED": "true",
        "WORKER_DATASET_MODE": "rw",
        "PROGRESS_STREAM_ENABLED": "true",
        "ANALYSIS_WORKER_SLOTS": "2",
        "DEERFLOW_DEADLINE_SECONDS": "90",
        "ANALYSIS_LEASE_SECONDS": "6",
    }
    worker = {
        "environment": config | {"PYTHONPATH": "/p2-test"},
        "volumes": [f"{fault.as_posix()}:/p2-test/p2_fault.py:ro"],
        "command": [
            "celery",
            "-A",
            "p2_fault:app",
            "worker",
            "--pool=prefork",
            "--concurrency=2",
            "--without-gossip",
            "--without-mingle",
            "--loglevel=INFO",
        ],
    }
    monkeypatch.setenv("R3_P2_CLEANING", "1")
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
        account, other = owner(client), owner(client)

        def post(path: str, key: str, body: dict) -> httpx.Response:
            return client.post(
                path, headers=account.headers | {"Idempotency-Key": key}, json=body
            )

        def await_success(receipt: dict) -> dict:
            def check():
                status = (
                    client.get(receipt["status_url"], headers=account.headers)
                    .raise_for_status()
                    .json()
                )
                if status["status"] == "failed":
                    (tmp_path / "worker-failure.log").write_text(
                        live.logs("worker"), encoding="utf-8"
                    )
                    pytest.fail(
                        f"Job {status['job_id']} failed: {status.get('failure_code')}; see worker-failure.log"
                    )
                return status if status["status"] == "succeeded" else None

            return until(check, 140)

        doc = (
            client.post(
                API + "/source-documents",
                headers=account.headers,
                files={"file": ("p2-source.csv", SOURCE, "text/csv")},
            )
            .raise_for_status()
            .json()
        )
        task = (
            post(
                API + "/workflows",
                "p2-extract",
                {
                    "goal": "提取表内门店、类别、金额并保留证据",
                    "document_ids": [doc["id"]],
                    "target_schema": {
                        "fields": [
                            {
                                "field_id": key,
                                "display_name": label,
                                "description": label,
                                "data_type": kind,
                                "semantic_definition": label,
                                "required": required,
                            }
                            for key, label, kind, required in (
                                ("store", "门店", "text", True),
                                ("category", "类别", "text", True),
                                ("amount", "金额", "decimal", False),
                            )
                        ]
                    },
                },
            )
            .raise_for_status()
            .json()
        )
        await_success(task)
        work_url = API + "/workflows/" + task["workflow_id"]
        work = client.get(work_url, headers=account.headers).raise_for_status().json()
        extraction = API + "/extractions/" + work["extraction_id"]
        preview = client.get(
            extraction + "/records", headers=account.headers
        ).raise_for_status()
        receipt = (
            client.post(
                extraction + "/confirm",
                headers=account.headers
                | {
                    "Idempotency-Key": "p2-publish-source",
                    "If-Match": preview.headers["ETag"],
                },
                json={"version_id": preview.json()["extraction_version_id"]},
            )
            .raise_for_status()
            .json()
        )
        await_success(receipt)
        input_id = (
            client.get(work_url, headers=account.headers)
            .raise_for_status()
            .json()["data_version_id"]
        )
        input_url = API + "/data-versions/" + input_id
        original = (
            client.get(input_url, headers=account.headers).raise_for_status().json()
        )

        body = {
            "operations": [
                {"op": "normalize", "field": "category", "mode": "strip"},
                {"op": "deduplicate", "keys": ["store", "category", "amount"]},
                {
                    "op": "handle_missing",
                    "field": "amount",
                    "strategy": "fill",
                    "value": "0",
                },
                {"op": "mark_outliers", "field": "amount", "target": "amount_outlier"},
            ]
        }
        invalid = body | {
            "quality": {
                "fields": {"amount": {"type": "decimal", "nullable": False, "min": "1"}}
            }
        }
        path = input_url + "/cleaning-plans"
        assert (
            client.post(
                path, headers=other.headers | {"Idempotency-Key": "foreign"}, json=body
            ).status_code
            == 404
        )
        assert (
            post(
                path,
                "p2-bad-python",
                {"operations": [{"op": "python", "code": "print(1)"}]},
            ).status_code
            == 422
        )
        plan = post(path, "p2-invalid-quality", invalid).raise_for_status().json()
        plan_url = API + "/cleaning-plans/" + plan["plan_id"]
        assert client.get(plan_url, headers=other.headers).status_code == 404
        assert (
            post(path, "p2-invalid-quality", invalid).raise_for_status().json() == plan
        )
        bad = (
            post(
                plan_url + "/preview",
                "p2-first-preview",
                {"plan_version_id": plan["plan_version_id"]},
            )
            .raise_for_status()
            .json()
        )
        await_success(bad)
        rejected = (
            client.get(plan_url, headers=account.headers).raise_for_status().json()
        )
        assert rejected["preview"]["passed"] is False
        assert rejected["preview"]["quality"]["error_count"] == 1
        assert not rejected["published_data_version_id"]
        confirm = {
            "plan_version_id": plan["plan_version_id"],
            "input_data_version_id": input_id,
            "preview_fingerprint": rejected["preview_fingerprint"],
            "approve_high_risk": True,
        }
        assert (
            post(plan_url + "/confirm", "p2-reject-quality", confirm).status_code == 422
        )

        new = (
            post(path, "p2-next-plan", body | {"plan_id": plan["plan_id"]})
            .raise_for_status()
            .json()
        )
        assert new["plan_version"] == 2
        assert (
            post(plan_url + "/confirm", "p2-reject-stale", confirm).status_code == 412
        )
        payload = {"plan_version_id": new["plan_version_id"]}
        approved = (
            post(plan_url + "/preview", "p2-next-preview", payload)
            .raise_for_status()
            .json()
        )
        await_success(approved)
        assert (
            post(plan_url + "/preview", "p2-next-preview", payload)
            .raise_for_status()
            .json()
            == approved
        )
        proposal = (
            client.get(plan_url, headers=account.headers).raise_for_status().json()
        )
        assert proposal["preview"]["passed"] is True
        assert proposal["preview"]["summary"]["deleted_rows"] == 1
        assert proposal["preview"]["summary"]["missing_before"]["amount"] == 1
        assert proposal["preview"]["summary"]["missing_after"]["amount"] == 0
        assert not proposal["published_data_version_id"]
        confirm |= {
            "plan_version_id": new["plan_version_id"],
            "preview_fingerprint": proposal["preview_fingerprint"],
        }
        assert (
            post(
                plan_url + "/confirm",
                "p2-bad-fingerprint",
                confirm | {"preview_fingerprint": "0" * 64},
            ).status_code
            == 412
        )
        assert (
            post(
                plan_url + "/confirm",
                "p2-no-risk",
                confirm | {"approve_high_risk": False},
            ).status_code
            == 422
        )
        accepted = (
            post(plan_url + "/confirm", "p2-confirm", confirm).raise_for_status().json()
        )
        outcome = await_success(accepted)
        assert outcome["generation"] == 2
        assert (
            post(plan_url + "/confirm", "p2-confirm", confirm).raise_for_status().json()
            == accepted
        )
        read = client.get(plan_url, headers=account.headers).raise_for_status().json()
        result_url = API + "/data-versions/" + read["published_data_version_id"]
        result = (
            client.get(result_url, headers=account.headers).raise_for_status().json()
        )
        assert result["parent_data_version_id"] == input_id
        assert result["sha256"] == sha256(STANDARD).hexdigest()
        assert result["quality"]["passed"] is True
        assert client.get(result_url, headers=other.headers).status_code == 404
        assert (
            client.get(input_url, headers=account.headers).raise_for_status().json()
            == original
        )
        report = json.loads(
            live.compose(
                "exec",
                "-T",
                "backend",
                "python",
                "-c",
                DB_AUDIT,
                input_id,
                result["data_version_id"],
            )
        )
        assert report == {"rows": 3, "csv": STANDARD.decode(), "deleted": 1}
        assert (
            httpx.post(
                GATEWAY_URL
                + f"/api/dataagent/v1/p2/threads/{accepted['job_id']}/python",
                headers=remote.headers(account.id),
                trust_env=False,
                timeout=3,
            ).status_code
            == 404
        )
        (tmp_path / "p2-evidence.json").write_text(
            json.dumps(
                {
                    "input_sha256": original["sha256"],
                    "result_sha256": result["sha256"],
                    "lineage_sha256": result["lineage_sha256"],
                    "preview": proposal["preview"],
                    "generation": outcome["generation"],
                    "quality_negative": rejected["preview"]["quality"],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
