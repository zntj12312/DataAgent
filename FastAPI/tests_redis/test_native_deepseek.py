"""Opt-in real DeepSeek acceptance of exactly two synthetic retail workflows."""

import csv
import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
from io import StringIO
from itertools import pairwise

import httpx
import pytest

from tests_redis.r3_support import AGENT, API, GATEWAY_URL, gateway, owner, stack, until
from tests_redis.test_p4_system import fixtures
from tests_redis.test_p5_reliability import (
    CONFIG,
    completed,
    journal_state,
    native_runs,
    post,
    upload,
)

pytestmark = pytest.mark.skipif(
    os.getenv("NATIVE_TEST_RETAIL_DEEPSEEK") != "1",
    reason="Contains exactly two real, budgeted retail analyses",
)
SAMPLE_SHA256 = "f9dc09fb01b3809314f132f9fca7def4e9a52d4281d4c3e76c7af55314426a9e"
FIELDS = (
    ("store", "门店", "text"),
    ("sales", "实收额", "decimal"),
    ("purchased", "成交日", "date"),
    ("category", "商品类别", "text"),
    ("order_id", "订单号", "text"),
)
GOALS = {
    "basic": "按门店合计实收额，并另外按成交日的自然月汇总实收额，展示两种独立的图表。",
    "combined": (
        "计算各门店实收额占总额的百分比，按成交日计算各自然月实收额的环比增长率，"
        "指出贡献最高的门店并单独给出它的实收额。生成图表，并根据已核实的数据说明趋势。"
    ),
}


def read(api, account, path):
    return api.get(API + path, headers=account.headers).raise_for_status()


def prepare(api, account, raw):
    document = upload(api, account, "retail.csv", raw)
    intake = post(
        api,
        account,
        "/workflows",
        {
            "goal": "导入合成零售流水",
            "document_ids": [document],
            "csv_fast_path": True,
            "target_schema": {
                "fields": [
                    {
                        "field_id": key,
                        "display_name": name,
                        "description": name,
                        "unit": None,
                        "data_type": kind,
                        "semantic_definition": name,
                    }
                    for key, name, kind in FIELDS
                ]
            },
        },
    )
    completed(api, account, intake)
    path = f"/workflows/{intake['workflow_id']}"
    extraction = "/extractions/" + read(api, account, path).json()["extraction_id"]
    records = read(api, account, extraction + "/records")
    publish = post(
        api,
        account,
        extraction + "/confirm",
        {
            "version_id": records.json()["extraction_version_id"],
        },
        {"If-Match": records.headers["ETag"]},
    )
    completed(api, account, publish)
    return path, read(api, account, path).json()["data_version_id"]


def template_version(api, account):
    document = upload(
        api, account, "review-template.xlsx", fixtures()["xlsx-blank_template"]
    )
    receipt = post(
        api,
        account,
        "/report-templates",
        {
            "source_id": document,
            "display_name": "Retail review template",
            "template_type": "blank_template",
        },
    )
    completed(api, account, receipt)
    path = f"/report-templates/{receipt['template_id']}/versions/1"
    draft = read(api, account, path)
    return post(
        api, account, path + "/confirm", {}, {"If-Match": draft.headers["ETag"]}
    )["template_version_id"]


def _done(api, account, receipt):
    response = (
        api.get(receipt["status_url"], headers=account.headers)
        .raise_for_status()
        .json()
    )
    return (
        response if response["status"] in {"succeeded", "failed", "cancelled"} else None
    )


def proof_file(root, name, data):
    (root / name).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def collect(api, account, workflow, receipt, internal, remote, root, name):
    status = until(lambda: _done(api, account, receipt), 135)
    proof_file(
        root, f"{name}-business.json", {"request": GOALS[name], "result": status}
    )
    (run,) = native_runs(internal, remote, account, receipt)
    run_id = run["run_id"]
    progress = (
        internal.get(
            f"/api/dataagent/v1/threads/{receipt['job_id']}/runs/{run_id}/progress",
            headers=remote.headers(account.id),
        )
        .raise_for_status()
        .json()
    )
    ledger = (AGENT / ".runtime/a31-deepseek/budget.sqlite3").resolve()
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        metered = [
            dict(row)
            for row in db.execute(
                "SELECT id, started, output_cap, status, input_tokens, cache_hit_tokens, "
                "output_tokens, usage_known, charged_microyuan FROM attempts WHERE run_id=? ORDER BY id",
                (run_id,),
            )
        ]
    proof_file(
        root,
        f"{name}-provider.json",
        {"run_id": run_id, "progress": progress, "requests": metered},
    )
    journal = journal_state(remote, account, receipt)
    proof_file(root, f"{name}-plans.json", journal["plans"])
    proof_file(root, f"{name}-model-turns.json", journal["model_turns"])
    proof_file(root, f"{name}-verification.json", journal["claims"])
    proof_file(
        root,
        f"{name}-aio.json",
        {"operations": journal["operations"], "attempts": journal["attempts"]},
    )
    for key, code in journal["codes"].items():
        (root / f"{name}-candidate-{key}.py").write_text(
            code["source"], encoding="utf-8"
        )
    assert metered and all(row["usage_known"] for row in metered), (
        f"{name}: see provider evidence"
    )
    assert status["status"] == "succeeded", f"{name}: {status.get('failure_code')}"
    plan = read(api, account, workflow).json()["analysis_plan_version_id"]
    claims = (
        api.get(
            API + workflow + "/claims",
            params={"plan_version_id": plan},
            headers=account.headers,
        )
        .raise_for_status()
        .json()["claims"]
    )
    return plan, [row for row in claims if row["available"]]


def publish_report(api, account, workflow, data, plan, claims, template, root, name):
    receipt = post(
        api,
        account,
        "/generated-reports",
        {
            "workflow_id": workflow.split("/")[-1],
            "data_version_id": data,
            "analysis_plan_version_id": plan,
            "template_version_id": template,
            "claim_ids": [row["claim_id"] for row in claims],
            "report_goal": "整理已独立核对的门店销售分析结果及图表",
        },
    )
    completed(api, account, receipt)
    path = f"/generated-reports/{receipt['report_id']}"
    result = read(api, account, path).json()
    assert (
        result["status"] == "published" and result["manifest"]["verification"]["passed"]
    )
    (artifact,) = result["manifest"]["artifacts"]
    raw = read(api, account, path + "/artifacts/" + artifact["id"]).content
    assert sha256(raw).hexdigest() == artifact["sha256"]
    (root / f"{name}-report.xlsx").write_bytes(raw)
    proof_file(root, f"{name}-report-manifest.json", result)
    for index, claim in enumerate(claims):
        if claim["latest_verification"].get("chart_artifact_id"):
            chart = read(
                api, account, workflow + "/claims/" + claim["claim_id"] + "/chart"
            ).content
            assert chart.startswith(b"\x89PNG")
            (root / f"{name}-chart-{index + 1}.png").write_bytes(chart)


def assert_observed(claims, case, stores, months):
    def amounts(claim, dimension=None):
        return {
            (item["groups"][dimension] if dimension else item["period"]): Decimal(
                item["value"]
            )
            for item in claim["value"]
        }

    assert all(row["latest_verification"]["code"] == "submission_recorded" for row in claims)
    if case == "basic":
        (grouped,) = [
            row
            for row in claims
            if row["formula"]["method"] == "sum" and row["group_by"] == ["store"]
        ]
        (series,) = [
            row
            for row in claims
            if row["formula"]["method"] == "sum"
            and row["time_period"]
            and not row["group_by"]
        ]
        assert amounts(grouped, "store") == stores
        assert amounts(series) == months
        return
    (share,) = [row for row in claims if row["formula"]["method"] == "share"]
    (growth,) = [row for row in claims if row["formula"]["method"] == "growth_rate"]
    (leader,) = [row for row in claims if row["formula"]["method"] == "leading_group"]
    total = sum(stores.values())
    expected_shares = {key: value * 100 / total for key, value in stores.items()}
    periods = sorted(months)
    expected_growth = {
        newer: (months[newer] - months[older]) * 100 / months[older]
        for older, newer in pairwise(periods)
    }
    for actual, expected in (
        (amounts(share, "store"), expected_shares),
        (amounts(growth), expected_growth),
    ):
        assert actual.keys() == expected.keys()
        assert all(
            abs(actual[key] - value) <= Decimal("1e-9")
            for key, value in expected.items()
        )
    assert amounts(leader, "store") == {
        key: value for key, value in stores.items() if value == max(stores.values())
    }


def test_real_deepseek_autonomous_retail(tmp_path, monkeypatch):
    monkeypatch.setenv("R3_P4_REPORTS", "1")
    raw = (AGENT / "operations/fixtures/retail.csv").read_bytes()
    assert sha256(raw).hexdigest() == SAMPLE_SHA256
    stores, months = defaultdict(Decimal), defaultdict(Decimal)
    for row in csv.DictReader(StringIO(raw.decode("utf-8-sig"))):
        value = Decimal(row["实收额"])
        stores[row["门店"]] += value
        months[row["成交日"][:7]] += value
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            extra_env=CONFIG
            | {"WORKER_DATASET_MODE": "rw", "ANALYSIS_EXECUTION_LIMIT": "1"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=20) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=5) as internal,
    ):
        live.compose("up", "-d", "publisher", "worker")
        account = owner(api)
        workflow, data = prepare(api, account, raw)
        template = template_version(api, account)
        selected = os.getenv("NATIVE_DEEPSEEK_CASE")
        if selected is not None and selected not in GOALS:
            raise ValueError("Unexpected evaluation case")
        failures = []
        for name, goal in GOALS.items():
            if selected is not None and name != selected:
                continue
            try:
                receipt = post(
                    api,
                    account,
                    "/workflows",
                    {
                        "kind": "analysis",
                        "workflow_id": workflow.split("/")[-1],
                        "source_data_version_id": data,
                        "analysis_goal": goal,
                        "expected_outputs": ["table", "chart"],
                    },
                )
                plan, claims = collect(
                    api, account, workflow, receipt, internal, remote, tmp_path, name
                )
                assert_observed(claims, name, stores, months)
                publish_report(
                    api, account, workflow, data, plan, claims, template, tmp_path, name
                )
            except (AssertionError, httpx.HTTPStatusError) as error:
                failures.append(f"{name}: {error}")
        assert not failures, failures
