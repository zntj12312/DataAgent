"""Isolated P1 -> reviewed version -> P3 independent recomputation. All model paths offline."""

import base64
import json
import os
import subprocess
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest

from tests_redis.r3_support import API, gateway, owner, stack
from tests_redis.test_p5_reliability import CONFIG, completed, post, upload
from tests_redis.test_report_sources import schema

FIXTURE = """
from io import BytesIO
from docx import Document
from openpyxl import Workbook
import base64,json
files={}
def emit(name,obj):
    raw=BytesIO()
    obj.save(raw)
    files[name]=base64.b64encode(raw.getvalue()).decode()
book=Workbook()
book.active.title="东区"
book.active.append(["单号","销售量"])
book.active.append(["A",3])
west=book.create_sheet("西区")
west.append(["销量","订单"])
west.append([5,"B"])
emit("orders.xlsx",book)
template=Document()
template.add_heading("门店销量",1)
table=template.add_table(rows=2, cols=2)
table.rows[0].cells[0].text="指标"
table.rows[0].cells[1].text="结果"
emit("report.docx",template)
for u in ["件","箱"]:
    note=Document()
    if u=="件":
        for i in range(6):
            note.add_paragraph("销量背景。"*85)
    note.add_paragraph("已批准：本期全部门店的销量按"+u+"统计。")
    emit("policy-"+u+".docx",note)
print(json.dumps(files))
"""


def fixtures():
    payload = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--read-only",
            "--user",
            "65534:65534",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--cpus",
            "1",
            "--memory",
            "512m",
            "--pids-limit",
            "32",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=48m",
            "-e",
            "PYTHONPATH=/opt/dataagent-p1/vendor",
            "--entrypoint",
            "python3",
            os.environ["R3_NATIVE_AIO_IMAGE"],
            "-B",
            "-",
        ],
        input=FIXTURE.encode(),
        timeout=50,
    )
    return {k: base64.b64decode(v) for k, v in json.loads(payload).items()}


@pytest.mark.skipif(
    os.getenv("P4_DOCKER_TESTS") != "1", reason="Needs isolated offline services"
)
def test_confirm_units_and_recompute(tmp_path, monkeypatch):
    files = fixtures()
    monkeypatch.setenv("R3_P4_REPORTS", "1")
    monkeypatch.setenv("NATIVE_TEST_RETAIL_DEEPSEEK", "0")
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            extra_env=CONFIG
            | {"WORKER_DATASET_MODE": "rw", "CLEANING_ENABLED": "true"},
            production_queue=True,
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=50) as api,
    ):
        live.compose("up", "-d", "publisher", "worker")
        user, other = owner(api), owner(api)

        def read(path):
            return api.get(API + path, headers=user.headers).raise_for_status()

        def wait(job):
            try:
                completed(api, user, job)
            except AssertionError:
                status = api.get(job["status_url"], headers=user.headers).json()
                origins = [
                    l
                    for l in live.logs("worker").splitlines()
                    if "workflow_job_failed" in l
                ]
                raise AssertionError(
                    (status.get("failure_code"), origins[-1:])
                ) from None

        template = post(
            api,
            user,
            "/report-templates",
            {
                "source_id": upload(api, user, "report.docx", files.pop("report.docx")),
                "display_name": "门店销量",
                "template_type": "blank_template",
                "goal": "核实销量及优惠金额",
            },
        )
        wait(template)
        versions = "/report-templates/" + template["template_id"] + "/versions"
        draft = read(versions + "/1")
        edit = {
            "report_sections": [
                {
                    "id": row["id"],
                    "title": row["title"],
                    "level": row["level"],
                    "metric_ids": ["qty_total"],
                }
                for row in draft.json()["spec"]["report_sections"]
            ],
            "metrics": ["qty_total"],
            "metric_definitions": {
                "qty_total": {"field": "qty", "method": "sum", "unit": "件"}
            },
        }
        edited = api.post(
            API + versions,
            json=edit,
            headers=user.headers
            | {
                "If-Match": draft.headers["ETag"],
                "Idempotency-Key": uuid4().hex,
            },
        ).raise_for_status()
        confirmed = post(
            api, user, versions + "/2/confirm", {}, {"If-Match": edited.headers["ETag"]}
        )
        ids = [upload(api, user, name, blob) for name, blob in files.items()]
        ids.insert(
            1,
            upload(
                api,
                user,
                "credits.csv",
                "订单,核销号,核销金额（元）\nA,X,2.50\nA,Y,1.25\nB,Z,1.00\n".encode(),
            ),
        )
        receipt = post(
            api,
            user,
            "/workflows",
            {
                "goal": "按订单核实销售量及优惠金额",
                "document_ids": ids,
                "template_version_id": confirmed["template_version_id"],
                "target_schema": schema().model_dump(mode="json"),
                "identity_fields": ["order"],
                "source_scope": {
                    "period": "2026-04",
                    "subject": "全部门店",
                    "required_units": ["credit"],
                    "additive_fields": ["qty", "credit"],
                },
            },
        )
        wait(receipt)
        path = "/workflows/" + receipt["workflow_id"]
        wf = read(path).json()
        assert wf["status"] == "needs_review"
        extract = "/extractions/" + wf["extraction_id"]
        response = read(extract + "/records")
        body = response.json()
        assert (
            api.get(API + extract + "/records", headers=other.headers).status_code
            == 404
        )
        review = body["review"]
        assert wf["template_version_id"] == confirmed["template_version_id"]
        assert review["scope"]["metric_fields"] == ["qty"]
        assert review["scope"]["required_units"] == ["credit", "qty"]
        assert review["blockers"] == ["conflicting_unit:qty"], review["blockers"]
        assert review["relations"][0]["fanout"] == 1 and review["relations"][0][
            "after"
        ] == {"qty": "8"}
        assert len(body["records"]) == 2
        assert (
            next(f for f in body["schema"]["fields"] if f["field_id"] == "qty")["unit"]
            is None
        )
        candidates = review["units"]["qty"]["evidence"]
        assert len(candidates) == 2 and all(
            e["location"]["paragraph"] for e in candidates
        )
        chosen = next(e["id"] for e in candidates if e["unit"] == "件")
        confirm = {
            "version_id": body["extraction_version_id"],
            "review_sha256": body["review_sha256"],
        }
        headers = {"If-Match": response.headers["ETag"]}
        for change in (
            {},
            {"unit_resolutions": {"qty": "unknown"}},
            {"review_sha256": "0" * 64, "unit_resolutions": {"qty": chosen}},
        ):
            rejected = api.post(
                API + extract + "/confirm",
                headers=user.headers | headers | {"Idempotency-Key": uuid4().hex},
                json=confirm | change,
            )
            assert rejected.status_code == 422
        wait(
            post(
                api,
                user,
                extract + "/confirm",
                confirm | {"unit_resolutions": {"qty": chosen}},
                headers,
            )
        )
        vid = read(path).json()["data_version_id"]
        dataset = read("/data-versions/" + vid).json()
        assert dataset["row_count"] == 2
        assert {t["role"] for t in dataset["quality"]["tables"]} == {"detail", "related"}
        assert "orders.xlsx" in dataset["quality"]["filenames"].values()
        assert {"东区", "西区"} <= {
            m["location"].get("sheet") for m in dataset["quality"]["mapping"]
        }
        assert dataset["quality"]["units"]["qty"]["decision"] == chosen
        assert (
            next(f for f in dataset["schema"]["fields"] if f["field_id"] == "qty")[
                "unit"
            ]
            == "件"
        )
        assert (
            api.get(API + "/data-versions/" + vid, headers=other.headers).status_code
            == 404
        )
        plan = post(
            api,
            user,
            "/data-versions/" + vid + "/cleaning-plans",
            {"operations": [{"op": "normalize", "field": "order", "mode": "strip"}]},
        )
        plan_path = "/cleaning-plans/" + plan["plan_id"]
        version = {"plan_version_id": plan["plan_version_id"]}
        wait(post(api, user, plan_path + "/preview", version))
        preview = read(plan_path).json()
        assert preview["preview"]["passed"] is True
        wait(
            post(
                api,
                user,
                plan_path + "/confirm",
                version
                | {
                    "input_data_version_id": vid,
                    "preview_fingerprint": preview["preview_fingerprint"],
                    "approve_high_risk": True,
                },
            )
        )
        original_id = vid
        child = read(plan_path).json()["published_data_version_id"]
        assert read("/data-versions/" + child).json()["parent_data_version_id"] == vid
        vid = child
        wait(
            post(
                api,
                user,
                "/workflows",
                {
                    "kind": "analysis",
                    "workflow_id": wf["workflow_id"],
                    "source_data_version_id": vid,
                    "analysis_goal": "按订单汇总核销金额",
                    "expected_outputs": ["table"],
                },
            )
        )
        status = read(path).json()
        assert status["plan_review"]["decision"] == "pass"
        coverage = status["analysis_coverage"]
        assert coverage["version"] == vid and coverage["basis"] == "plan_only"
        assert coverage["complete"] and all(
            row["evidence"] for row in coverage["items"]
        )
        claims = read(path + "/claims").json()["claims"]
        (proof,) = [
            c
            for c in claims
            if c["available"] and c["metric_id"] == "grain_1"
        ]
        assert sorted(Decimal(p["value"]) for p in proof["value"]) == [
            Decimal("1.00"),
            Decimal("3.75"),
        ]
        wait(
            post(
                api,
                user,
                "/workflows",
                {
                    "kind": "analysis",
                    "workflow_id": wf["workflow_id"],
                    "source_data_version_id": vid,
                    "analysis_goal": "汇总销量",
                    "expected_outputs": ["table"],
                    "metric_definitions": [
                        {
                            "id": "qty_total",
                            "method": "sum",
                            "field": "qty",
                            "unit": "件",
                        }
                    ],
                },
            )
        )
        (proof,) = [
            c
            for c in read(path + "/claims").json()["claims"]
            if c["metric_id"] == "qty_total" and c["available"]
        ]
        assert Decimal(proof["value"]) == 8 and proof["unit"] == "件"
        wait(
            post(
                api,
                user,
                "/workflows",
                {
                    "kind": "analysis",
                    "workflow_id": wf["workflow_id"],
                    "source_data_version_id": original_id,
                    "analysis_purpose": "report",
                    "analysis_goal": "按原始数据完成模板要求并核对核销明细",
                    "expected_outputs": ["table"],
                },
            )
        )
        full = read(path).json()
        assert full["plan_review"]["decision"] == "pass"
        result = full["analysis_coverage"]
        assert (
            result["basis"] == "confirmed_metrics" and result["version"] == original_id
        )
        assert result["complete"] and result["items"][0]["evidence"]
        assert result["plan_id"] != coverage["plan_id"]
        assert api.get(API + path, headers=other.headers).status_code == 404

        # Cross the Gateway's single page boundary with regular tables. A
        # retail block manifest alone would lose the generic cell anchors.
        refs = [
            upload(api, user, f"part-{i}.csv", f"ref,units\nA{i},{i}\n".encode())
            for i in range(25)
        ]
        intake = post(
            api,
            user,
            "/workflows",
            {
                "goal": "核对多份销售明细",
                "document_ids": [refs[:24], refs[24:]],
            },
        )
        wait(intake)
        state = read("/workflows/" + intake["workflow_id"]).json()
        page = read(
            "/extractions/" + state["extraction_id"] + "/records?limit=50"
        ).json()
        assert len(page["records"]) == len(refs)
        assert {
            v["document_id"] for row in page["records"] for v in row["field_values"]
        } == set(refs)


@pytest.mark.skipif(
    os.getenv("P4_DOCKER_TESTS") != "1", reason="Needs isolated offline services"
)
def test_exhausted_run_keeps_verified_batch_and_outstanding_metrics(
    tmp_path, monkeypatch
):
    from tests_redis.test_p5_reliability import prepared

    monkeypatch.setenv("R3_P4_REPORTS", "1")
    monkeypatch.setenv("NATIVE_TEST_RETAIL_DEEPSEEK", "0")
    config = CONFIG | {
        "WORKER_DATASET_MODE": "rw",
        "CLEANING_ENABLED": "true",
        "P3_METRICS_PER_BATCH": "1",
        "P3_EXECUTION_BUDGET": "1",
        "P3_SUBMISSION_BUDGET": "1",
    }
    with (
        gateway(tmp_path) as remote,
        stack(tmp_path, remote=remote, extra_env=config, production_queue=True) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=50) as api,
    ):
        live.compose("up", "-d", "publisher", "worker")
        user, other = owner(api), owner(api)
        workflow, source = prepared(api, user)
        request = post(
            api,
            user,
            "/workflows",
            {
                "kind": "analysis",
                "workflow_id": workflow,
                "source_data_version_id": source,
                "analysis_goal": "核对总营收和总成本",
                "metric_definitions": [
                    {"id": "sales_total", "field": "sales", "method": "sum"},
                    {"id": "cost_total", "field": "cost", "method": "sum"},
                ],
                "expected_outputs": ["table"],
            },
        )
        job = completed(api, user, request, expected="failed")
        assert job["failure_code"] == "analysis_needs_review"
        url = API + "/workflows/" + workflow
        status = api.get(url, headers=user.headers).raise_for_status().json()
        assert status["status"] == "needs_review"
        assert status["analysis_pending"] == {
            "version": source,
            "plan_id": status["analysis_plan_version_id"],
            "submitted_count": 1,
            "missing_metrics": ["cost_total"],
            "missing_facts": [],
            "reason": "resource_limit",
        }
        assert api.get(url, headers=other.headers).status_code == 404
