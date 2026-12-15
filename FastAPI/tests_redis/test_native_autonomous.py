"""Regression for autonomous planning, rejected code output and report publication."""

import json
import os
from decimal import Decimal

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack
from tests_redis.test_p4_system import fixtures
from tests_redis.test_p5_reliability import (
    CONFIG,
    completed,
    journal_state,
    native_runs,
    post,
    prepared,
    upload,
)

pytestmark = pytest.mark.skipif(
    os.getenv("NATIVE_ANALYSIS_DOCKER_TESTS") != "1",
    reason="Requires isolated MySQL, Redis, Celery and AIO",
)


def test_natural_goal_publishes_report_from_execution(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("R3_P4_REPORTS", "1")
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            extra_env=CONFIG | {"WORKER_DATASET_MODE": "rw"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=20) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=5) as internal,
    ):
        account = owner(api)
        live.compose("up", "-d", "publisher", "worker")
        workflow, data = prepared(api, account)
        receipt = post(
            api,
            account,
            "/workflows",
            {
                "kind": "analysis",
                "workflow_id": workflow,
                "source_data_version_id": data,
                "analysis_goal": "计算总营收及月度汇总，并生成图表",
                "expected_outputs": ["table", "chart"],
            },
        )
        completed(api, account, receipt)
        base = f"/workflows/{workflow}"
        summary = api.get(API + base, headers=account.headers).raise_for_status().json()
        plan_version = summary["analysis_plan_version_id"]
        records = (
            api.get(API + base + "/claims", headers=account.headers)
            .raise_for_status()
            .json()["claims"]
        )
        assert len(records) == 2 and all(row["available"] for row in records)
        verified = [
            row
            for row in records
            if row["analysis_plan_version_id"] == plan_version
            and row["available"]
        ]
        assert {row["metric_id"] for row in verified} == {"total", "monthly"}
        (total,) = [row for row in verified if row["metric_id"] == "total"]
        (month,) = [row for row in verified if row["metric_id"] == "monthly"]
        assert Decimal(total["value"]) == 134
        assert [Decimal(item["value"]) for item in month["value"]] == [30, 44, 60]
        (remote_run,) = native_runs(internal, remote, account, receipt)
        journal = journal_state(remote, account, receipt)
        assert remote_run["run_id"] == journal["run_id"]
        assert journal["usage"]["executions"] == len(journal["plans"]) == 1
        assert len(journal["claims"]) == 2
        assert all(item["receipt"]["status"] == "submitted" for item in journal["claims"].values())
        assert all(
            attempt["runner_input_sha256"] for attempt in journal["attempts"].values()
        )
        assert all("print(" in code["source"] for code in journal["codes"].values())

        template = post(
            api,
            account,
            "/report-templates",
            {
                "source_id": upload(
                    api, account, "blank.xlsx", fixtures()["xlsx-blank_template"]
                ),
                "display_name": "Native regression report",
                "template_type": "blank_template",
            },
        )
        completed(api, account, template)
        path = f"/report-templates/{template['template_id']}/versions/1"
        draft = api.get(API + path, headers=account.headers).raise_for_status()
        confirmed = post(
            api, account, path + "/confirm", {}, {"If-Match": draft.headers["ETag"]}
        )
        body = {
            "workflow_id": workflow,
            "data_version_id": data,
            "analysis_plan_version_id": plan_version,
            "template_version_id": confirmed["template_version_id"],
            "claim_ids": [row["claim_id"] for row in verified],
            "report_goal": "记录已复核的营收和月度汇总",
        }
        report = post(api, account, "/generated-reports", body)
        completed(api, account, report)
        public = (
            api.get(
                API + "/generated-reports/" + report["report_id"],
                headers=account.headers,
            )
            .raise_for_status()
            .json()
        )
        assert public["status"] == "published"
        (tmp_path / "native-offline.json").write_text(
            json.dumps(
                {"job": receipt, "usage": journal["usage"], "reports": [public]}
            ),
            encoding="utf-8",
        )
