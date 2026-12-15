"""Offline only. Run with the FastAPI test interpreter. Never approve incomplete extractions."""

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import httpx


def main(case, *, claims=False):
    root = Path.cwd()
    assert (root / "tests_redis/r3_support.py").is_file()
    sys.path[:0] = [str(root), str(root / "backend")]
    for name in ("DEEPSEEK_API_KEY", "NATIVE_TEST_RETAIL_DEEPSEEK"):
        os.environ.pop(name, None)
    os.environ.update(
        R3_P4_REPORTS="1",
        R3_WORKSPACE_CLI="1",
        R3_BACKEND_IMAGE="dataagent-plan-bundle-backend:local",
        R1_TEST_BACKEND_IMAGE="dataagent-plan-bundle-backend:local",
        R3_NATIVE_AIO_IMAGE="dataagent-context-stack:local",
        MYSQL_IMAGE="mysql:8.4@sha256:8c233bad33d520a7aae1c1e619c3a9775f4a1ba2d463d692fada04ec7f40be00",
        R3_AGENT_ROOT=str(root.parent / "agent"),
        R3_DEERFLOW_ROOT=str(root.parent / "DeerFlow"),
        DATAAGENT_ENV_FILE=".p5-synthetic",
        PROJECT_NAME="Enterprise offline intake",
        SECRET_KEY=uuid4().hex + uuid4().hex,
        FIRST_SUPERUSER="retail@example.com",
        FIRST_SUPERUSER_PASSWORD=uuid4().hex,
        DATABASE_URL="mysql+pymysql://placeholder@127.0.0.1:1/placeholder",
    )
    from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, until
    from tests_redis.test_p5_reliability import (
        CONFIG,
        audit,
        fault_worker,
        post,
        upload,
    )

    if claims:
        import pytest

        # Exercise the deployment default without a test override.
        os.environ.pop("P3_TOKEN_BUDGET", None)
        os.environ["NATIVE_ANALYSIS_DOCKER_TESTS"] = "1"
        CONFIG.pop("P3_TOKEN_BUDGET")
        raise SystemExit(
            pytest.main(
                [
                    "-q",
                    "-p",
                    "no:cacheprovider",
                    "--tb=short",
                    "tests_redis/test_native_autonomous.py",
                ]
            )
        )

    inputs = [
        "finance_policy.docx",
        "marketing_review.pdf",
        "store_operations.docx",
        "management_revision.pdf",
        "product_catalog.xlsx",
        "store_campaign_data.xlsx",
        "sales_transactions.csv",
        "inventory_daily.xlsx",
    ]
    result = {"profile": "offline", "files": {}, "deepseek_requests": 0}
    proof = case / "review" / ("semantic-" + uuid4().hex[:10] + ".json")
    proof.parent.mkdir(exist_ok=True)
    assert not proof.exists()
    print(proof.name, flush=True)
    # Use the workbench default for the full catalog.
    CONFIG.pop("P3_TOKEN_BUDGET", None)
    os.environ.pop("P3_TOKEN_BUDGET", None)
    worker = fault_worker()
    worker["volumes"] = [
        f"{Path(__file__).with_name('semantic_probe.py').resolve().as_posix()}:/probe/semantic_probe.py:ro"
    ]
    worker["environment"] = CONFIG | {"PYTHONPATH": "/app/backend:/probe"}
    worker["command"][2] = "semantic_probe:app"
    with (
        tempfile.TemporaryDirectory(dir=root / ".dataagent") as temp,
        gateway(Path(temp)) as remote,
        stack(
            Path(temp),
            remote=remote,
            production_queue=True,
            worker_override=worker,
            extra_env=CONFIG | {"WORKER_DATASET_MODE": "rw"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=30) as api,
    ):
        account = owner(api)
        live.compose("up", "-d", "publisher", "worker")
        for name in inputs:
            raw = (case / "inputs" / name).read_bytes()
            item = upload(api, account, name, raw)
            stored = (
                api.get(API + f"/source-documents/{item}", headers=account.headers)
                .raise_for_status()
                .json()
            )
            assert stored["sha256"] == hashlib.sha256(raw).hexdigest()
            result["files"][name] = {"id": item, "sha256": stored["sha256"]}

        def finish(job):
            def status():
                item = (
                    api.get(job["status_url"], headers=account.headers)
                    .raise_for_status()
                    .json()
                )
                return (
                    item
                    if item["status"] in {"succeeded", "failed", "cancelled"}
                    else None
                )

            return until(status, 210)

        def save():
            proof.write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        save()

        def submit(names):
            receipt = post(
                api,
                account,
                "/workflows",
                {
                    "goal": "提取各部门审核口径和目标并复核销售、商品、库存及活动核销关联。",
                    "document_ids": [result["files"][n]["id"] for n in names],
                },
            )
            job = finish(receipt)
            result[str(len(names)) + "-job"] = job
            print(
                "intake", len(names), job["status"], job.get("failure_code"), flush=True
            )
            save()
            assert job["status"] == "succeeded"
            path = API + "/workflows/" + receipt["workflow_id"]
            wf = api.get(path, headers=account.headers).raise_for_status().json()

            def published():
                item = api.get(path, headers=account.headers).raise_for_status().json()
                assert item["status"] not in {"failed", "needs_review"}, item.get(
                    "failure_code"
                )
                return item if item.get("data_version_id") else None

            wf = until(published, 60)
            assert wf["status"] == "succeeded" and wf["job_id"] != receipt["job_id"]
            result["publication"] = wf
            base = "/extractions/" + wf["extraction_id"]
            records = api.get(
                API + base + "/records", headers=account.headers
            ).raise_for_status()
            data = records.json()
            body = {
                "version_id": data["extraction_version_id"],
                "review_sha256": data["review_sha256"],
            }
            headers = {"If-Match": records.headers["ETag"]}
            return receipt, path, base, body, headers, data["review"]

        receipt, path, base, body, headers, review = submit(inputs)
        result["review"] = review
        save()
        assert not review["blockers"], review["blockers"]
        assert review["profile"] == "source-bundle-v2"
        assert review["mode"] == "parsed" and review["commands"] == 0
        assert len(review["sources"]) == len(inputs) and len(review["tables"]) == 8
        assert review["section_count"] == 12
        assert not {"source_statements", "relations"}.intersection(review)
        assert not list(remote.state.rglob(".p1-discovery"))
        assert not list(remote.state.rglob("p1-extraction-preparation.json"))
        other = owner(api)
        assert (
            api.get(API + base + "/records", headers=other.headers).status_code == 404
        )

        def refusal(base, body, headers):
            res = api.post(
                API + base + "/confirm",
                json=body,
                headers=account.headers
                | headers
                | {"Idempotency-Key": "deny-" + uuid4().hex},
            )
            assert res.status_code == 409, res.status_code
            return res.json()["detail"]

        result["wrong_digest"] = refusal(
            base, body | {"review_sha256": "0" * 64}, headers
        )
        confirmed = result["publication"]
        data_id = (
            api.get(path, headers=account.headers)
            .raise_for_status()
            .json()["data_version_id"]
        )
        url = API + "/data-versions/" + data_id
        assert api.get(url, headers=other.headers).status_code == 404
        version = api.get(url, headers=account.headers).raise_for_status().json()
        quality = version.pop("quality")
        assert (
            quality["status"] == "published"
            and "confirmed_by" not in quality
            and quality["validation"] == "source_integrity"
            and quality["review_sha256"] == body["review_sha256"]
        )
        result["confirmed"] = version | {"review_sha256": quality["review_sha256"]}
        result["workflow_audit"] = audit(live, receipt, confirmed)
        assert all(not j["run"] for j in result["workflow_audit"]["jobs"])
        check = live.compose("exec", "-T", "backend", "python", "-c", CHECK, data_id)
        result["stored"] = json.loads(check)
        print("published", version["row_count"], result["stored"], flush=True)
        save()

        analysis = post(
            api,
            account,
            "/workflows",
            {
                "kind": "analysis",
                "workflow_id": receipt["workflow_id"],
                "source_data_version_id": data_id,
                "analysis_goal": "统计主表的记录数量",
                "expected_outputs": ["table"],
            },
        )
        result["analysis"] = finish(analysis)
        save()
        print(
            "analysis",
            result["analysis"]["status"],
            result["analysis"].get("failure_code"),
            flush=True,
        )
        assert result["analysis"]["status"] == "succeeded"

        # Real AIO call; simulate a lost response after cleanup and before creating a Run.
        lost = post(
            api,
            account,
            "/workflows",
            {
                "document_ids": [result["files"][inputs[0]]["id"]],
                "goal": "解析回执丢失",
                "target_schema": {
                    "fields": [
                        {
                            "field_id": "note",
                            "display_name": "说明",
                            "description": "说明",
                            "semantic_definition": "说明",
                            "data_type": "text",
                        }
                    ]
                },
            },
        )
        result["lost"] = finish(lost)
        save()
        assert result["lost"]["status"] == "failed"

        def freed():
            state = audit(live, lost)
            return state if state["holds"] == 0 else None

        result["lost_audit"] = until(freed, 45)
        assert result["lost_audit"]["jobs"][0]["run"] is None
        assert result["lost_audit"]["jobs"][0]["generation"] == 2
        with httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=12) as private:
            retire = "/api/dataagent/v1/p1/threads/" + lost["job_id"] + "/retire-parser"
            assert (
                private.post(retire, headers=remote.headers(other.id)).status_code
                == 404
            )
            for _ in range(2):
                assert private.post(
                    retire, headers=remote.headers(account.id)
                ).raise_for_status().json() == {
                    "thread_id": lost["job_id"],
                    "released": True,
                }
            result["retire"] = {"other_owner": 404, "repeat": 2}
        save()
        print("parse recovered", flush=True)
        # Omission of an industry-specific file is no longer an automatic error.
        # The new publication gate checks the actual manifest and pending questions.
        print("confirmed and isolated", flush=True)


CHECK = """
import sys,json
from uuid import UUID
from sqlmodel import Session
from app.core.db import engine
from app.services.cleaning_storage import source_snapshot
from app.workflow_models import DataVersion
from app.services.dataset_storage import LocalDatasetStorage
from app.core.config import settings
from app.services.workflow_storage import checked_bytes,DOCUMENT_LIMIT
import csv,io
with Session(engine) as s:
    v=s.get(DataVersion,UUID(sys.argv[1]))
    assert len(source_snapshot(v).rows)==v.row_count
    from app.services.source_snapshot import authorized_views
    schema=dict(fields=list(v.schema_definition["fields"]))
    views,raw=authorized_views(s,v,v,source_snapshot(v).rows,schema)
    from app.schemas.workflow_documents import ExtractionSchema
    ExtractionSchema.model_validate(schema)
    assert sum(len(x["rows"]) for x in views.values())+v.row_count==sum(t["rows"] for t in v.quality_json["tables"])
    assert not {"links","rules"}.intersection(raw)
    assert len(raw["files"])==8 and all(s["location"] and s["document_id"] in raw["files"] for s in raw["sections"].values())
    assert all(len(raw["positions"][t["view"]])==t["rows"] for t in raw["tables"])
    print(json.dumps(dict(views=len(views),sections=len(raw["sections"]),tables=len(raw["tables"]),
                          total_rows=sum(t["rows"] for t in raw["tables"]))))
"""


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), claims=sys.argv[1] == "--claims")
