"""Real P4 lineage, native semantic runs, Office readback and publication."""

import base64
import hashlib
import json
import os
import subprocess
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4, uuid5
from zipfile import ZipFile

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, until
from tests_redis.test_p3_system import CSV, SCHEMA

pytestmark = pytest.mark.skipif(
    os.getenv("P4_DOCKER_TESTS") != "1", reason="P4 requires the isolated Docker stack"
)
PROBE_NUMBER = "777.889000"
MAKE_FIXTURES = """
import base64, json
from io import BytesIO
from docx import Document
from openpyxl import Workbook

data = {}
for kind in ("historical_report", "blank_template"):
    word = Document()
    word.add_heading("Summary" if kind == "historical_report" else "同比收入与利润率图", 1)
    word.add_heading("Details", 2)
    table = word.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "Metric"
    table.rows[0].cells[1].text = "Value"
    if kind == "historical_report":
        table.rows[1].cells[0].text = "Historic amount"
        table.rows[1].cells[1].text = "777.889000"
    buffer = BytesIO()
    word.save(buffer)
    data["docx-" + kind] = base64.b64encode(buffer.getvalue()).decode()
    book = Workbook()
    book.active.title = "Summary"
    for sheet in (book.active, book.create_sheet("Details")):
        sheet.append(["Metric", "Value"])
        sheet.column_dimensions["B"].width = 24
        sheet["B2"].number_format = "0.00"
        if kind == "historical_report":
            sheet.append(["Historic amount", "777.889000"])
    buffer = BytesIO()
    book.save(buffer)
    data["xlsx-" + kind] = base64.b64encode(buffer.getvalue()).decode()
print(json.dumps(data))
"""

FAULT = """
import json
import os
import signal
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile
from app.services import report_runner
from app.services.queue_worker import app

save = report_runner.persist_report

def stop_before_publish(lease, *args, **kwargs):
    note = Path("/app/storage/reports/p4-worker-killed")
    if lease.generation == 1 and not note.exists():
        note.write_text(json.dumps({"job": str(lease.job_id), "owner": str(lease.owner)}))
        os.kill(os.getpid(), signal.SIGKILL)
    return save(lease, *args, **kwargs)

report_runner.persist_report = stop_before_publish

run_report = report_runner.run_report
decode = report_runner.candidate_bytes

def tampered_bytes(*args, **kwargs):
    source = BytesIO(decode(*args, **kwargs))
    changed = BytesIO()
    with ZipFile(source) as reader, ZipFile(changed, "w", compression=ZIP_DEFLATED) as writer:
        for name in reader.namelist():
            item = reader.read(name)
            if name == "word/document.xml":
                assert b">40<" in item
                item = item.replace(b">40<", b">99<", 1)
            writer.writestr(name, item)
    return changed.getvalue()

def tamper_after_render(gateway, lease, job, context):
    if context.get("report_goal") != "Verify a deliberately tampered candidate.":
        return run_report(gateway, lease, job, context)
    report_runner.candidate_bytes = tampered_bytes
    try:
        return run_report(gateway, lease, job, context)
    finally:
        report_runner.candidate_bytes = decode

report_runner.run_report = tamper_after_render
"""

AUDIT = """
import json
from pathlib import Path
from sys import argv
from uuid import UUID
from sqlmodel import Session, col, select
from app.core.db import engine
from app.report_models import GeneratedReport, ReportTemplateVersion
from app.services.execution_lease import LeaseLost, WorkflowLease
from app.workflow_models import WorkflowArtifact, WorkflowJob

job_id = UUID(argv[1])
fault = json.loads(Path("/app/storage/reports/p4-worker-killed").read_text())
assert fault["job"] == str(job_id)
with Session(engine) as db:
    try:
        WorkflowLease(job_id, 1, UUID(fault["owner"])).lock(db)
    except LeaseLost:
        pass
    else:
        raise AssertionError("P4 allowed stale publication")
    reports = db.exec(select(GeneratedReport).where(col(GeneratedReport.job_id) == job_id)).all()
    files = db.exec(select(WorkflowArtifact).where(col(WorkflowArtifact.job_id) == job_id)).all()
    job = db.get(WorkflowJob, job_id)
    assert len(reports) == len(files) == 1
    assert job.generation == 2 and files[0].generation == 2 and not job.remote_capacity_held
    history = db.get(ReportTemplateVersion, UUID(argv[2])).historical_facts
    assert "777.889000" in json.dumps(history)
    print(json.dumps({"run_id": str(job.gateway_run_id), "generation": job.generation, "reports": len(reports), "files": len(files)}))
"""


def fixtures():
    run = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--entrypoint",
            "python3",
            "-e",
            "PYTHONPATH=/opt/dataagent-p1/vendor",
            "dataagent-p4-aio:local",
            "-",
        ],
        input=MAKE_FIXTURES.encode("utf-8"),
        capture_output=True,
        check=False,
        timeout=30,
    )
    if run.returncode:
        pytest.fail(run.stderr.decode("utf-8", errors="replace"))
    return {key: base64.b64decode(data) for key, data in json.loads(run.stdout).items()}


def office_parts(raw):
    with ZipFile(BytesIO(raw)) as archive:
        return [
            archive.read(item) for item in archive.namelist() if item.endswith(".xml")
        ]


def test_office_report_publication_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    templates = fixtures()
    monkeypatch.setenv("R3_P4_REPORTS", "1")
    fault = tmp_path / "p4_fault.py"
    fault.write_text(FAULT, encoding="utf-8")
    config = {
        "WORKFLOWS_ENABLED": "true",
        "ANALYSIS_WORKFLOWS_ENABLED": "true",
        "REPORT_WORKFLOWS_ENABLED": "true",
        "PROGRESS_STREAM_ENABLED": "true",
        "ANALYSIS_WORKER_SLOTS": "2",
        "ANALYSIS_LEASE_SECONDS": "6",
        "DEERFLOW_DEADLINE_SECONDS": "90",
        "P3_TOKEN_BUDGET": "0",
    }
    worker = {
        "environment": config | {"PYTHONPATH": "/p4-test"},
        "volumes": [f"{fault.as_posix()}:/p4-test/p4_fault.py:ro"],
        "command": [
            "celery",
            "-A",
            "p4_fault:app",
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
        httpx.Client(base_url=live.base, trust_env=False, timeout=20) as client,
    ):
        live.compose("up", "-d", "publisher", "worker")
        user, stranger = owner(client), owner(client)

        def post(path, payload, key=None, headers=None):
            combined = dict(user.headers if headers is None else headers)
            if key:
                combined["Idempotency-Key"] = key
            return client.post(API + path, headers=combined, json=payload)

        def get(path, account=user):
            return client.get(API + path, headers=account.headers).raise_for_status()

        def upload(name, raw):
            return (
                client.post(
                    API + "/source-documents",
                    headers=user.headers,
                    files={"file": (name, raw)},
                )
                .raise_for_status()
                .json()
            )

        def done(receipt, expected="succeeded"):
            def status():
                state = (
                    client.get(receipt["status_url"], headers=user.headers)
                    .raise_for_status()
                    .json()
                )
                if state["status"] == expected:
                    return state
                if state["status"] in {"succeeded", "failed", "cancelled"}:
                    (tmp_path / "worker-failure.log").write_text(
                        live.logs("worker"), encoding="utf-8"
                    )
                    pytest.fail(
                        f"Unexpected state {state['phase']}: {state['failure_code']}"
                    )
                return None

            return until(status, 150)

        first = upload("sales.csv", CSV)
        assert (
            post(
                "/report-templates",
                {
                    "source_id": first["id"],
                    "display_name": "Bad",
                    "template_type": "blank_template",
                },
                "bad",
            ).status_code
            == 415
        )
        intake = (
            post(
                "/workflows",
                {
                    "goal": "Register sales",
                    "document_ids": [first["id"]],
                    "target_schema": SCHEMA,
                },
                "intake",
            )
            .raise_for_status()
            .json()
        )
        done(intake)
        wf_path = f"/workflows/{intake['workflow_id']}"
        extract = f"/extractions/{get(wf_path).json()['extraction_id']}"
        draft = get(extract + "/records")
        approval = (
            post(
                extract + "/confirm",
                {"version_id": draft.json()["extraction_version_id"]},
                "publish-source",
                user.headers | {"If-Match": draft.headers["ETag"]},
            )
            .raise_for_status()
            .json()
        )
        done(approval)
        data_id = get(wf_path).json()["data_version_id"]
        execution = (
            post(
                "/workflows",
                {
                    "kind": "analysis",
                    "workflow_id": intake["workflow_id"],
                    "source_data_version_id": data_id,
                    "analysis_goal": "按月份和地区核对销售与成本",
                    "metric_definitions": [
                        {"id": "sales_total", "method": "sum", "field": "sales"},
                        {"id": "cost_total", "method": "sum", "field": "cost"},
                    ],
                    "dimensions": ["region"],
                    "time_range": {
                        "field": "month",
                        "start": "2026-01",
                        "end": "2026-04",
                        "grain": "month",
                    },
                    "expected_outputs": ["table", "chart"],
                },
                "analyze",
            )
            .raise_for_status()
            .json()
        )
        done(execution)
        version = get(wf_path).json()["analysis_plan_version_id"]
        claims = get(wf_path + "/claims").json()["claims"]
        assert len(claims) == 2 and all(
            row["available"] for row in claims
        )
        ids = [row["claim_id"] for row in claims]
        chart_ids = {row["latest_verification"]["verification_id"] for row in claims}

        accepted = {}
        for key, raw in templates.items():
            fmt, kind = key.split("-")
            source = upload("sample." + fmt, raw)
            payload = {
                "source_id": source["id"],
                "display_name": fmt.upper() + " validated report",
                "template_type": kind,
            }
            assert (
                post(
                    "/report-templates", payload, "other", stranger.headers
                ).status_code
                == 404
            )
            receipt = post("/report-templates", payload, key).raise_for_status().json()
            assert (
                post("/report-templates", payload, key).raise_for_status().json()
                == receipt
            )
            done(receipt)
            path = f"/report-templates/{receipt['template_id']}/versions"
            assert (
                client.get(API + path + "/1", headers=stranger.headers).status_code
                == 404
            )
            view = get(path + "/1")
            row = view.json()
            assert (
                row["spec"]["report_sections"] and row["confirmation_status"] == "draft"
            )
            assert (row["historical_fact_count"] > 0) == (kind == "historical_report")
            assert PROBE_NUMBER not in view.text
            body = {
                "workflow_id": intake["workflow_id"],
                "data_version_id": data_id,
                "analysis_plan_version_id": version,
                "template_version_id": row["template_version_id"],
                "claim_ids": ids,
            }
            assert (
                post("/generated-reports", body, "unconfirmed-" + key).status_code
                == 422
            )
            assert post(path + "/1/confirm", {}).status_code == 428
            if key == "docx-blank_template":
                assert row["spec"]["unresolved_rules"]
                assert (
                    post(
                        path + "/1/confirm",
                        {},
                        headers=user.headers | {"If-Match": view.headers["ETag"]},
                    ).status_code
                    == 422
                )
            edit = {
                "report_sections": [
                    {
                        "id": item["id"],
                        "title": item["title"],
                        "level": item["level"],
                        "chart_required": index == 0,
                    }
                    for index, item in enumerate(row["spec"]["report_sections"])
                ]
            }
            second = post(
                path, edit, headers=user.headers | {"If-Match": view.headers["ETag"]}
            ).raise_for_status()
            assert (
                post(
                    path,
                    edit,
                    headers=user.headers | {"If-Match": view.headers["ETag"]},
                ).status_code
                == 412
            )
            latest = (
                post(
                    path + "/2/confirm",
                    {},
                    headers=user.headers | {"If-Match": second.headers["ETag"]},
                )
                .raise_for_status()
                .json()
            )
            assert latest["confirmation_status"] == "confirmed"
            assert get(path + "/1").json()["spec_sha256"] == row["spec_sha256"]
            accepted[key] = (latest, path)
        assert len(get("/report-templates").json()["data"]) == 4
        assert get("/report-templates", stranger).json()["data"] == []

        snapshots = []

        def report(key, template, claims_to_use, prior=None):
            spec, _ = template
            body = {
                "workflow_id": intake["workflow_id"],
                "data_version_id": data_id,
                "analysis_plan_version_id": version,
                "template_version_id": spec["template_version_id"],
                "claim_ids": claims_to_use,
                "report_goal": "Executive summary and verified evidence.",
            }
            if prior:
                body["previous_report_id"] = prior
            assert (
                post(
                    "/generated-reports", body, "foreign", stranger.headers
                ).status_code
                == 404
            )
            receipt = post("/generated-reports", body, key).raise_for_status().json()
            assert (
                post("/generated-reports", body, key).raise_for_status().json()
                == receipt
            )
            job = done(receipt)
            path = f"/generated-reports/{receipt['report_id']}"
            row = get(path).json()
            assert row["status"] == "published"
            assert {proof["claim_id"] for proof in row["manifest"]["claims"]} == set(
                claims_to_use
            )
            assert {
                proof["verification_id"] for proof in row["manifest"]["claims"]
            } <= chart_ids
            assert row["manifest"]["verification"]["passed"]
            entry = row["manifest"]["artifacts"][0]
            download = path + "/artifacts/" + entry["id"]
            result = get(download)
            assert result.headers["cache-control"] == "private, no-store"
            assert result.content.startswith(b"PK")
            assert hashlib.sha256(result.content).hexdigest() == entry["sha256"]
            xml_parts = office_parts(result.content)
            assert not any(PROBE_NUMBER.encode() in part for part in xml_parts)
            assert all(
                any(value.encode() in part for part in xml_parts)
                for value in claims_to_use
            )
            assert (
                client.get(API + download, headers=stranger.headers).status_code == 404
            )
            assert client.get(API + path, headers=stranger.headers).status_code == 404
            assert (
                client.get(
                    API + path + "/artifacts/" + str(uuid4()), headers=user.headers
                ).status_code
                == 404
            )
            (tmp_path / ("sample-" + key + "." + entry["format"])).write_bytes(
                result.content
            )
            snapshots.append(
                {"job": job, "manifest": row["manifest"], "id": row["report_id"]}
            )
            return row, download, result.content

        before, download, content = report(
            "word-1", accepted["docx-historical_report"], ids
        )
        excel, _, _ = report("excel", accepted["xlsx-blank_template"], ids[:1])
        revision, _, repeated = report(
            "word-2", accepted["docx-historical_report"], ids, before["report_id"]
        )
        assert before["report_id"] != revision["report_id"]
        assert revision["version"] == 2 and revision["parent_id"] == before["report_id"]
        assert revision["series_id"] == before["series_id"]
        assert repeated == get(download).content == content
        assert excel["manifest"]["artifacts"][0]["format"] == "xlsx"
        audit = json.loads(
            live.compose(
                "exec",
                "-T",
                "backend",
                "python",
                "-c",
                AUDIT,
                before["job_id"],
                accepted["docx-historical_report"][0]["template_version_id"],
            )
        )
        with httpx.Client(
            base_url=GATEWAY_URL, trust_env=False, timeout=10
        ) as remote_client:
            runs = (
                remote_client.get(
                    "/api/threads/" + before["job_id"] + "/runs",
                    headers=remote.headers(user.id),
                )
                .raise_for_status()
                .json()
            )
        assert [row["run_id"] for row in runs] == [audit["run_id"]]
        negative = (
            post(
                "/generated-reports",
                {
                    "workflow_id": intake["workflow_id"],
                    "data_version_id": data_id,
                    "analysis_plan_version_id": version,
                    "template_version_id": accepted["docx-historical_report"][0][
                        "template_version_id"
                    ],
                    "claim_ids": ids,
                    "report_goal": "Verify a deliberately tampered candidate.",
                },
                "tampered",
            )
            .raise_for_status()
            .json()
        )
        rejected_report = done(negative, "failed")
        assert rejected_report["failure_code"] == "report_verification_failed"
        negative_path = "/generated-reports/" + negative["report_id"]
        assert get(negative_path).json()["manifest"] is None
        private_id = uuid5(
            UUID(negative["report_id"]), f"office:{rejected_report['generation']}"
        )
        assert (
            client.get(
                API + negative_path + f"/artifacts/{private_id}", headers=user.headers
            ).status_code
            == 404
        )
        failure_audit = """
from sys import argv
from uuid import UUID
from sqlmodel import Session
from app.core.db import engine
from app.report_models import GeneratedReport
from app.workflow_models import WorkflowArtifact
with Session(engine) as db:
    report = db.get(GeneratedReport, UUID(argv[1]))
    candidate = db.get(WorkflowArtifact, UUID(argv[2]))
    assert report.status == "failed" and candidate.kind == "report_candidate"
    assert report.manifest["verification"]["passed"] is False
    assert any(row["code"] == "claim_field_mismatch" for row in report.manifest["verification"]["errors"])
    assert "artifacts" not in report.manifest
    print(candidate.sha256)
"""
        rejected_sha = live.compose(
            "exec",
            "-T",
            "backend",
            "python",
            "-c",
            failure_audit,
            negative["report_id"],
            str(private_id),
        )
        assert len(rejected_sha) == 64
        (tmp_path / "p4-evidence.json").write_text(
            json.dumps(
                {
                    "audit": audit,
                    "snapshots": snapshots,
                    "templates": list(accepted),
                    "tampered_candidate_sha256": rejected_sha,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
