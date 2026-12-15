"""Offline only. Run with the FastAPI test interpreter. Never approve incomplete extractions."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from uuid import uuid4

import httpx


def main(case):
    root = Path.cwd()
    assert (root / "tests_redis/r3_support.py").is_file()
    sys.path[:0] = [str(root), str(root / "backend")]
    for name in ("DEEPSEEK_API_KEY", "NATIVE_TEST_RETAIL_DEEPSEEK"):
        os.environ.pop(name, None)
    os.environ.update(
        R3_P4_REPORTS="1", R3_BACKEND_IMAGE="dataagent-v12-native-backend:local",
        R1_TEST_BACKEND_IMAGE="dataagent-v12-native-backend:local",
        R3_NATIVE_AIO_IMAGE="dataagent-v12-native-aio:local",
        MYSQL_IMAGE="mysql:8.4@sha256:8c233bad33d520a7aae1c1e619c3a9775f4a1ba2d463d692fada04ec7f40be00",
        R3_AGENT_ROOT=str(root.parent / "agent"), R3_DEERFLOW_ROOT=str(root.parent / "DeerFlow"),
        DATAAGENT_ENV_FILE=".p5-synthetic", PROJECT_NAME="Enterprise offline intake",
        SECRET_KEY=uuid4().hex + uuid4().hex, FIRST_SUPERUSER="retail@example.com",
        FIRST_SUPERUSER_PASSWORD=uuid4().hex, DATABASE_URL="mysql+pymysql://placeholder@127.0.0.1:1/placeholder",
    )
    from tests_redis.r3_support import API, gateway, owner, stack, until
    from tests_redis.test_p5_reliability import CONFIG, post, upload

    inputs = [
        "finance_policy.docx", "marketing_review.pdf", "store_operations.docx", "management_revision.pdf",
        "product_catalog.xlsx", "store_campaign_data.xlsx", "sales_transactions.csv", "inventory_daily.xlsx",
    ]
    result = {"profile": "offline", "files": {}, "deepseek_requests": 0}
    proof = case / "review" / "http-intake.json"
    proof.parent.mkdir(exist_ok=True)
    assert not proof.exists()
    with (
        tempfile.TemporaryDirectory(dir=root / ".dataagent") as temp,
        gateway(Path(temp)) as remote,
        stack(Path(temp), remote=remote, production_queue=True,
              extra_env=CONFIG | {"WORKER_DATASET_MODE": "rw"}) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=30) as api,
    ):
        account = owner(api)
        live.compose("up", "-d", "publisher", "worker")
        for name in inputs:
            raw = (case / "inputs" / name).read_bytes()
            item = upload(api, account, name, raw)
            stored = api.get(API + f"/source-documents/{item}", headers=account.headers).raise_for_status().json()
            assert stored["sha256"] == hashlib.sha256(raw).hexdigest()
            result["files"][name] = {"id": item, "sha256": stored["sha256"]}
        def finish(job):
            def status():
                item = api.get(job["status_url"], headers=account.headers).raise_for_status().json()
                return item if item["status"] in {"succeeded", "failed", "cancelled"} else None
            return until(status, 210)

        def save():
            proof.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

        save()
        name = "management_template.docx"
        template = post(api, account, "/report-templates", {
            "source_id": upload(api, account, name, (case / "template" / name).read_bytes()),
            "display_name": "Management review", "template_type": "blank_template",
        })
        result["template_job"] = finish(template)
        if result["template_job"]["status"] == "succeeded":
            result["template"] = api.get(API + f"/report-templates/{template['template_id']}/versions/1",
                                         headers=account.headers).raise_for_status().json()
        save()
        # Separate review drafts. Never accept a missing source or merge either draft into a dataset.
        for group, names in [("narrative", inputs[:4]), ("structured", inputs[4:])]:
            receipt = post(api, account, "/workflows", {
                "goal": (case / "request.txt").read_text(encoding="utf-8").strip(),
                "document_ids": [result["files"][name]["id"] for name in names],
            })
            outcome = result[group] = {"job": finish(receipt)}
            wf = api.get(API + "/workflows/" + receipt["workflow_id"], headers=account.headers).raise_for_status().json()
            outcome["workflow"] = wf
            if wf.get("extraction_version_id"):
                response = api.get(API + f"/extractions/{wf['extraction_id']}/records",
                                   params={"limit": 10}, headers=account.headers).raise_for_status().json()
                outcome["first_page"] = {k: v for k, v in response.items() if k != "next_cursor"}
            assert not wf.get("data_version_id")
            print(group, wf["status"], outcome["job"]["failure_code"], flush=True)
            save()
        print("Uploaded", len(inputs), "template", result["template_job"]["status"])


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
