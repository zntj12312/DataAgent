"""Offline template-before-extraction in an isolated Linux Celery stack."""

import os
from uuid import uuid4

import httpx
import pytest
from tests_redis.r3_support import API, gateway, owner, stack
from tests_redis.test_p4_system import fixtures
from tests_redis.test_p5_reliability import (
    CONFIG,
    CSV,
    SCHEMA,
    analyze,
    post,
    upload,
)
from tests_redis.test_p5_reliability import (
    completed as wait_for_job,
)


@pytest.mark.skipif(
    os.getenv("P4_DOCKER_TESTS") != "1", reason="Requires the isolated P4 stack"
)
def test_scope_through_publication(tmp_path, monkeypatch):
    monkeypatch.setenv("R3_P4_REPORTS", "1")
    monkeypatch.setenv("NATIVE_TEST_RETAIL_DEEPSEEK", "0")
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            extra_env=CONFIG | {"WORKER_DATASET_MODE": "rw"},
            production_queue=True,
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=50) as api,
    ):
        live.compose("up", "-d", "publisher", "worker")
        user, other = owner(api), owner(api)

        def completed(api, user, receipt):
            try:
                return wait_for_job(api, user, receipt)
            except AssertionError:
                status = api.get(receipt["status_url"], headers=user.headers).json()
                origins = [
                    line
                    for line in live.logs("worker").splitlines()
                    if "workflow_job_failed" in line
                ]
                raise AssertionError(
                    (status.get("failure_code"), origins[-1:])
                ) from None

        def read(path):
            return api.get(API + path, headers=user.headers).raise_for_status()

        def deny(account, payload, code):
            r = api.post(
                API + "/workflows",
                json=payload,
                headers=account.headers | {"Idempotency-Key": uuid4().hex},
            )
            assert r.status_code == code, r.status_code

        raw = fixtures()["docx-historical_report"]
        template_source = upload(api, user, "summary.docx", raw)
        goal = "核对总营收"
        receipt = post(
            api,
            user,
            "/report-templates",
            {
                "source_id": template_source,
                "goal": goal,
                "display_name": "reviewed summary",
                "template_type": "historical_report",
            },
        )
        completed(api, user, receipt)
        path = f"/report-templates/{receipt['template_id']}/versions/1"
        draft = read(path)
        spec = draft.json()["spec"]
        assert spec["interpretation"]["audience"] and spec["forbidden_regions"]
        assert "777.889" not in str(spec)
        intake = {
            "goal": goal,
            "document_ids": [upload(api, user, "sales.csv", CSV)],
            "target_schema": SCHEMA,
            "template_version_id": draft.json()["template_version_id"],
            "template_section_ids": ["section-1"],
        }
        deny(user, intake, 409)
        confirmed = post(
            api, user, path + "/confirm", {}, {"If-Match": draft.headers["ETag"]}
        )
        assert intake["template_version_id"] == confirmed["template_version_id"]
        deny(user, intake | {"document_ids": [template_source]}, 422)
        deny(
            other, intake | {"document_ids": [upload(api, other, "mine.csv", CSV)]}, 404
        )
        receipt = post(api, user, "/workflows", intake)
        completed(api, user, receipt)
        wid = receipt["workflow_id"]
        web = f"/workflows/{wid}"
        wf = read(web).json()
        requirements = wf["report_requirements"]
        assert wf["template_version_id"] == confirmed["template_version_id"]
        assert [r["section_id"] for r in requirements if r["origin"] == "template"] == [
            "section-1"
        ]
        assert "777.889" not in str(requirements)
        extract = "/extractions/" + wf["extraction_id"]
        records = read(extract + "/records")
        completed(
            api,
            user,
            post(
                api,
                user,
                extract + "/confirm",
                {"version_id": records.json()["extraction_version_id"]},
                {"If-Match": records.headers["ETag"]},
            ),
        )
        data = read(web).json()["data_version_id"]
        completed(api, user, analyze(api, user, (wid, data)))
        planning = read(web).json()
        assert planning["report_requirements"] == requirements
        plan = planning["analysis_plan_version_id"]
        (claim,) = read(web + "/claims?plan_version_id=" + plan).json()["claims"]
        assert claim["available"]
        report = post(
            api,
            user,
            "/generated-reports",
            {
                "workflow_id": wid,
                "data_version_id": data,
                "analysis_plan_version_id": plan,
                "template_version_id": confirmed["template_version_id"],
                "claim_ids": [claim["claim_id"]],
                "report_goal": goal,
            },
        )
        completed(api, user, report)
        assert read(web).json()["report_requirements"] == requirements
        assert (
            read("/generated-reports/" + report["report_id"]).json()["status"]
            == "published"
        )
