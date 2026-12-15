"""One disposable P1 business integration with the real queue and offline Gateway."""

import os
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, until

pytestmark = pytest.mark.skipif(
    os.getenv("P1_DOCKER_TESTS") != "1",
    reason="Uses isolated MySQL, Redis, Celery and AIO",
)

CSV_ONE = (
    "门店,月份,销售额\n北京,2026-01,9007199254740993.12\n上海,2026-02,95.00\n".encode()
)
CSV_TWO = "门店,月份,销售额\n北京,2026-01,120.00\n".encode()
GOLD = {"门店": "北京", "月份": "2026-01", "销售额": "9007199254740993.12"}
SCHEMA = {
    "fields": [
        {
            "field_id": key,
            "display_name": label,
            "description": label,
            "data_type": kind,
            "semantic_definition": label,
        }
        for key, label, kind in (
            ("store", "门店", "text"),
            ("month", "月份", "month"),
            ("sales", "销售额", "decimal"),
        )
    ]
}


FAULT_MODULE = """
import os
from pathlib import Path
import signal

from app.services import workflow_runner
from app.services.queue_worker import app

persist_remote = workflow_runner.persist_remote

def crash_after_recording(lease, **changes):
    persist_remote(lease, **changes)
    marker = Path("/app/storage/reports/p1-crashed-run")
    if changes["step"] == "run_bound" and lease.generation == 1 and not marker.exists():
        marker.write_text(str(changes["run_id"]), encoding="ascii")
        os.kill(os.getpid(), signal.SIGKILL)

workflow_runner.persist_remote = crash_after_recording
"""


def test_reviewed_document_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = tmp_path / "p1_fault.py"
    module.write_text(FAULT_MODULE, encoding="utf-8")
    worker = {
        "environment": {
            "PYTHONPATH": "/p1-test",
            "WORKFLOWS_ENABLED": "true",
            "ANALYSIS_LEASE_SECONDS": "6",
            "PROGRESS_STREAM_ENABLED": "true",
            "DEERFLOW_DEADLINE_SECONDS": "90",
        },
        "volumes": [f"{module.as_posix()}:/p1-test/p1_fault.py:ro"],
        "command": [
            "celery",
            "-A",
            "p1_fault:app",
            "worker",
            "--pool=prefork",
            "--concurrency=2",
            "--without-gossip",
            "--without-mingle",
            "--loglevel=INFO",
        ],
    }
    monkeypatch.setenv("R3_P1_DOCUMENTS", "1")
    config = {
        "WORKFLOWS_ENABLED": "true",
        "WORKER_DATASET_MODE": "rw",
        "PROGRESS_STREAM_ENABLED": "true",
        "ANALYSIS_WORKER_SLOTS": "2",
        "DEERFLOW_DEADLINE_SECONDS": "90",
        "ANALYSIS_LEASE_SECONDS": "6",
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
    ):
        live.compose("up", "-d", "publisher", "worker")
        with httpx.Client(base_url=live.base, trust_env=False, timeout=12) as client:
            account, stranger = owner(client), owner(client)
            docs = [
                client.post(
                    API + "/source-documents",
                    headers=account.headers,
                    files={"file": (f"source-{i}.csv", raw, "text/csv")},
                )
                .raise_for_status()
                .json()
                for i, raw in enumerate((CSV_ONE, CSV_TWO))
            ]
            assert docs[0]["sha256"] == sha256(CSV_ONE).hexdigest()
            assert all(
                client.get(
                    API + f"/source-documents/{doc['id']}", headers=stranger.headers
                ).status_code
                == 404
                for doc in docs
            )

            body = {
                "goal": "提取门店月度销售额并保留来源",
                "document_ids": [doc["id"] for doc in docs],
                "target_schema": SCHEMA,
                "identity_fields": ["store", "month"],
            }
            idempotency = account.headers | {"Idempotency-Key": "p1-gold-fixture"}
            assert (
                client.post(
                    API + "/workflows",
                    headers=stranger.headers | {"Idempotency-Key": "p1-foreign"},
                    json=body,
                ).status_code
                == 404
            )
            admitted = (
                client.post(API + "/workflows", headers=idempotency, json=body)
                .raise_for_status()
                .json()
            )
            assert (
                client.post(API + "/workflows", headers=idempotency, json=body)
                .raise_for_status()
                .json()
                == admitted
            )
            assert (
                client.get(admitted["events_url"], headers=stranger.headers).status_code
                == 404
            )

            def completed(receipt):
                status = (
                    client.get(receipt["status_url"], headers=account.headers)
                    .raise_for_status()
                    .json()
                )
                assert status["status"] != "failed", (
                    f"{status}; Gateway state under {remote.state}"
                )
                return status if status["status"] == "succeeded" else None

            recovered = until(lambda: completed(admitted), 130)
            assert recovered["generation"] == 2
            crash_run = live.compose(
                "exec",
                "-T",
                "backend",
                "cat",
                "/app/storage/reports/p1-crashed-run",
            ).strip()
            with httpx.Client(
                base_url=GATEWAY_URL, trust_env=False, timeout=8
            ) as gateway_client:
                runs = (
                    gateway_client.get(
                        f"/api/threads/{admitted['job_id']}/runs",
                        headers=remote.headers(account.id),
                    )
                    .raise_for_status()
                    .json()
                )
                assert [UUID(run["run_id"]) for run in runs] == [UUID(crash_run)]
            base = API + f"/workflows/{admitted['workflow_id']}"
            workflow = (
                client.get(base, headers=account.headers).raise_for_status().json()
            )
            assert workflow["status"] == "needs_review"
            extraction = API + f"/extractions/{workflow['extraction_id']}"
            preview = client.get(
                extraction + "/records", headers=account.headers, params={"limit": 1}
            )
            preview.raise_for_status()
            page = preview.json()
            assert (
                len(page["records"]) == 1
                and len(page["records"][0]["field_values"]) == 6
            )
            rest = (
                client.get(
                    extraction + "/records",
                    headers=account.headers,
                    params={"cursor": page["next_cursor"]},
                )
                .raise_for_status()
                .json()
            )
            records = page["records"] + rest["records"]
            assert (
                len(records) == 2
                and len({r["logical_record_id"] for r in records}) == 2
            )
            values = [field for record in records for field in record["field_values"]]
            gold = {
                (docs[source]["id"], row, column, key, value)
                for source, row, fields in (
                    (0, 2, ("北京", "2026-01", "9007199254740993.12")),
                    (0, 3, ("上海", "2026-02", "95")),
                    (1, 2, ("北京", "2026-01", "120")),
                )
                for column, (key, value) in enumerate(
                    zip(("store", "month", "sales"), fields, strict=True), 1
                )
            }
            observations = {
                (
                    field["document_id"],
                    field["source_location"]["row"],
                    field["source_location"]["column"],
                    field["field_id"],
                    field["normalized_value"],
                )
                for field in values
            }
            assert len(values) == len(gold) == 9
            assert observations == gold
            conflicted = [field for field in values if field["conflict_group_id"]]
            assert len(conflicted) == 2
            assert len({field["conflict_group_id"] for field in conflicted}) == 1
            selected = next(
                record
                for record in records
                if any(
                    field["normalized_value"] == GOLD["销售额"]
                    for field in record["field_values"]
                )
            )
            actual = {
                f["field_id"]: f["normalized_value"]
                for f in selected["field_values"]
                if f["document_id"] == docs[0]["id"]
            }
            assert actual == {
                "store": GOLD["门店"],
                "month": GOLD["月份"],
                "sales": GOLD["销售额"],
            }
            field = next(
                f
                for f in selected["field_values"]
                if f["field_id"] == "sales" and f["document_id"] == docs[0]["id"]
            )
            assert (
                field["source_location"]["row"] == 2
                and field["source_location"]["column"] == 3
            )
            assert field["document_id"] == docs[0]["id"]
            frozen_input = {
                "version_id": page["extraction_version_id"],
                "accepted_record_ids": [selected["logical_record_id"]],
            }
            decision_headers = account.headers | {
                "Idempotency-Key": "p1-confirm-fixture",
                "If-Match": preview.headers["ETag"],
            }
            assert (
                client.post(
                    extraction + "/confirm", headers=decision_headers, json=frozen_input
                ).status_code
                == 422
            )
            frozen_input["resolutions"] = {field["conflict_group_id"]: field["id"]}
            published = (
                client.post(
                    extraction + "/confirm", headers=decision_headers, json=frozen_input
                )
                .raise_for_status()
                .json()
            )
            until(lambda: completed(published), 40)
            assert (
                client.post(
                    extraction + "/confirm", headers=decision_headers, json=frozen_input
                )
                .raise_for_status()
                .json()
                == published
            )
            data_id = (
                client.get(base, headers=account.headers)
                .raise_for_status()
                .json()["data_version_id"]
            )
            data_path = API + f"/data-versions/{data_id}"
            assert client.get(data_path, headers=stranger.headers).status_code == 404
            result = (
                client.get(data_path, headers=account.headers).raise_for_status().json()
            )
            golden_csv = f"门店,月份,销售额\n北京,2026-01,{GOLD['销售额']}\n".encode()
            assert (
                result["row_count"] == 1
                and result["sha256"] == sha256(golden_csv).hexdigest()
            )
            assert result["dataset_id"] and len(result["lineage_sha256"]) == 64
            assert client.get(
                API + f"/datasets/{result['dataset_id']}", headers=account.headers
            ).is_success
            with client.stream(
                "GET",
                published["events_url"],
                headers=account.headers | {"Last-Event-ID": "invalid"},
            ) as events:
                assert events.is_success
                seen = set()
                for line in events.iter_lines():
                    if line == "event: gap":
                        seen.add("gap")
                    if '"stage": "task_succeeded"' in line:
                        seen.add("committed")
                        break
                assert seen == {"gap", "committed"}

            revision_headers = account.headers | {"Idempotency-Key": "p1-gold-v2"}
            revision_body = body | {
                "workflow_id": admitted["workflow_id"],
                "document_ids": [docs[0]["id"]],
            }
            revision = (
                client.post(
                    API + "/workflows", headers=revision_headers, json=revision_body
                )
                .raise_for_status()
                .json()
            )
            until(lambda: completed(revision), 90)
            for headers, payload, receipt in (
                (revision_headers, revision_body, revision),
                (idempotency, body, admitted),
            ):
                assert (
                    client.post(API + "/workflows", headers=headers, json=payload)
                    .raise_for_status()
                    .json()
                    == receipt
                )
            records_url = extraction + "/records"
            new_page = (
                client.get(records_url, headers=account.headers)
                .raise_for_status()
                .json()
            )
            old_id = page["extraction_version_id"]
            assert len(new_page["records"]) == 2
            assert new_page["extraction_version_id"] != old_id
            assert (
                client.get(
                    records_url,
                    headers=account.headers,
                    params={"version_id": old_id},
                )
                .raise_for_status()
                .json()["status"]
                == "confirmed"
            )
            assert client.get(
                records_url,
                headers=account.headers,
                params={"cursor": page["next_cursor"]},
            ).raise_for_status().json() == rest | {"status": "confirmed"}
            assert (
                client.get(
                    records_url,
                    headers=account.headers,
                    params={
                        "cursor": page["next_cursor"],
                        "version_id": new_page["extraction_version_id"],
                    },
                ).status_code
                == 400
            )
            assert (
                client.get(data_path, headers=account.headers).raise_for_status().json()
                == result
            )
            assert (
                client.post(
                    extraction + "/confirm", headers=decision_headers, json=frozen_input
                )
                .raise_for_status()
                .json()
                == published
            )
