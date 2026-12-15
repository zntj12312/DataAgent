"""Real P5 workflow cancellation and Linux worker recovery."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, until
from tests_redis.test_integration import docker
from tests_redis.test_p3_system import CSV, SCHEMA
from tests_redis.test_p4_system import fixtures
from tests_redis.test_r34_recovery import fault_worker
from tests_redis.test_r43_sse import progress, read_session
from tests_redis.test_r53_parallel import aio_ids

pytestmark = pytest.mark.skipif(
    os.getenv("P5_DOCKER_TESTS") != "1",
    reason="Requires isolated Linux Docker services",
)

CONFIG = {
    "WORKFLOWS_ENABLED": "true",
    "ANALYSIS_WORKFLOWS_ENABLED": "true",
    "REPORT_WORKFLOWS_ENABLED": "true",
    "PROGRESS_STREAM_ENABLED": "true",
    "ANALYSIS_WORKER_SLOTS": "1",
    "ANALYSIS_EXECUTION_LIMIT": "2",
    "ANALYSIS_USER_EXECUTION_LIMIT": "1",
    "ANALYSIS_LEASE_SECONDS": "6",
    "DEERFLOW_DEADLINE_SECONDS": "90",
    "P3_TOKEN_BUDGET": "0",
}
STORAGE = "/app/storage/reports"
TERMINAL = {"succeeded", "failed", "cancelled"}

WORKER_PROBE = """
import json
import os
import signal
from pathlib import Path
from socket import gethostname
from time import monotonic, sleep

from sqlmodel import Session
from app.core.db import engine
from app.services import analysis_runner, report_runner, workflow_queue, workflow_runner
from app.services.queue_worker import app
from app.workflow_models import WorkflowJob

root = Path("/app/storage/reports")

def selected(stage):
    rule = root / ".p5-rule"
    return rule.is_file() and rule.read_text().strip() == stage

def mark(stage, job_id, generation, owner=None, **fields):
    if generation != 1 or not selected(stage):
        return False
    data = {
        "stage": stage, "job_id": str(job_id), "generation": generation,
        "owner": str(owner) if owner else None,
        "node": gethostname(), "pid": os.getpid(), **fields,
    }
    marker = root / (".p5-" + stage)
    try:
        with marker.open("x", encoding="utf-8") as out:
            json.dump(data, out)
            out.flush()
            os.fsync(out.fileno())
    except FileExistsError:
        return False
    return True

def crash(stage, job_id, generation, owner=None, **fields):
    if mark(stage, job_id, generation, owner, **fields):
        os.kill(os.getpid(), signal.SIGKILL)

claim = workflow_queue.claim_workflow_execution
def claim_workflow(job_id, generation):
    if selected("before_claim"):
        with Session(engine) as session:
            job = session.get(WorkflowJob, job_id)
            if job is not None and job.phase == "analysis":
                crash("before_claim", job_id, generation)
    return claim(job_id, generation)
workflow_queue.claim_workflow_execution = claim_workflow

persist_remote = workflow_runner.persist_remote
def track_remote(lease, **kwargs):
    persist_remote(lease, **kwargs)
    if kwargs["step"] != "analysis_run":
        return
    details = {"run_id": str(kwargs["run_id"])}
    crash("during_analysis", lease.job_id, lease.generation, lease.owner, **details)
    for stage in ("after_analysis", "active_cancel"):
        if not mark(stage, lease.job_id, lease.generation, lease.owner, **details):
            continue
        end = monotonic() + 80
        while not (root / ".p5-resume-application").is_file() and monotonic() < end:
            sleep(0.07)
workflow_runner.persist_remote = track_remote

publish_progress = analysis_runner.publish_progress
def validate_then_crash(job, stage):
    publish_progress(job, stage)
    if stage == "artifacts_validated" and selected("after_verification"):
        with Session(engine) as session:
            current = session.get(WorkflowJob, job.id)
            crash(
                "after_verification", current.id, current.generation,
                current.execution_owner, run_id=str(current.gateway_run_id),
            )
analysis_runner.publish_progress = validate_then_crash

persist_report = report_runner.persist_report
def verify_office_then_crash(lease, report, fmt, raw, verdict, *args, **kwargs):
    if verdict.get("passed") is True:
        crash(
            "report_before_mysql", lease.job_id, lease.generation, lease.owner,
            checked_rows=verdict["checked_rows"], checked_sections=verdict["checked_sections"],
        )
    return persist_report(lease, report, fmt, raw, verdict, *args, **kwargs)
report_runner.persist_report = verify_office_then_crash
"""

AUDIT = """
import json
import sys
from uuid import UUID
from sqlmodel import Session, col, select
from app.analysis_models import AnalysisPlan, AnalysisPlanVersion, AnalysisClaim, ClaimVerification
from app.cleaning_models import ExecutionAttempt
from app.core.db import engine
from app.report_models import GeneratedReport
from app.services.execution_lease import LeaseLost, WorkflowLease
from app.workflow_models import WorkflowArtifact, WorkflowJob

jobs, old_owner = sys.argv[1:-1], sys.argv[-1]
with Session(engine) as db:
    rows = []
    for key in map(UUID, jobs):
        job = db.get(WorkflowJob, key)
        attempts = db.exec(select(ExecutionAttempt).where(ExecutionAttempt.job_id == key)).all()
        artifacts = db.exec(select(WorkflowArtifact).where(WorkflowArtifact.job_id == key)).all()
        plans = db.exec(select(AnalysisPlan).where(AnalysisPlan.workflow_job_id == key)).all()
        claims = db.exec(
            select(AnalysisClaim)
            .join(AnalysisPlanVersion, AnalysisClaim.plan_version_id == AnalysisPlanVersion.id)
            .join(AnalysisPlan, AnalysisPlanVersion.plan_id == AnalysisPlan.id)
            .where(AnalysisPlan.workflow_job_id == key)
        ).all()
        checks = db.exec(
            select(ClaimVerification).where(col(ClaimVerification.claim_id).in_([item.id for item in claims]))
        ).all()
        reports = db.exec(select(GeneratedReport).where(GeneratedReport.job_id == key)).all()
        if old_owner != "-":
            try:
                WorkflowLease(key, 1, UUID(old_owner)).lock(db)
            except LeaseLost:
                pass
            else:
                raise AssertionError("A stale lease can still acquire the publication lock")
        rows.append({
            "status": job.status, "generation": job.generation,
            "started": job.execution_started_at is not None, "run": str(job.gateway_run_id) if job.gateway_run_id else None,
            "held": job.remote_capacity_held, "plans": len(plans),
            "attempts": [item.generation for item in attempts],
            "codes": [str(item.code_id) for item in attempts if item.code_id],
            "checks": [item.status for item in checks],
            "artifacts": [item.generation for item in artifacts],
            "reports": [item.status for item in reports],
        })
    holds = db.exec(select(WorkflowJob.id).where(col(WorkflowJob.remote_capacity_held).is_(True))).all()
    print(json.dumps({"jobs": rows, "holds": len(holds)}))
"""


@contextmanager
def profile(tmp_path, monkeypatch):
    monkeypatch.setenv("R3_P4_REPORTS", "1")
    probe = tmp_path / "p5_worker_probe.py"
    probe.write_text(WORKER_PROBE, encoding="utf-8")
    worker = fault_worker()
    worker["volumes"] = [f"{probe.as_posix()}:/p5/p5_worker_probe.py:ro"]
    worker["environment"] = CONFIG | {"PYTHONPATH": "/app/backend:/p5"}
    worker["command"][2] = "p5_worker_probe:app"
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            extra_env=CONFIG,
            worker_override=worker,
            production_queue=True,
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=50) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=5) as internal,
    ):
        try:
            yield live, api, remote, internal
        finally:
            for service in ("worker", "publisher", "backend"):
                (tmp_path / f"{service}.log").write_text(
                    live.logs(service), encoding="utf-8"
                )


def post(api, account, path, body, headers=None):
    return (
        api.post(
            API + path,
            json=body,
            headers=account.headers
            | (headers or {})
            | {"Idempotency-Key": "p5-" + uuid4().hex},
        )
        .raise_for_status()
        .json()
    )


def upload(api, account, name, content):
    return (
        api.post(
            API + "/source-documents",
            headers=account.headers,
            files={"file": (name, content)},
        )
        .raise_for_status()
        .json()["id"]
    )


def completed(api, account, receipt, expected="succeeded"):
    def done():
        status = (
            api.get(receipt["status_url"], headers=account.headers)
            .raise_for_status()
            .json()
        )
        if status["status"] in TERMINAL:
            assert status["status"] == expected, status
            return status
        return None

    return until(done, 135)


def intake(api, account, raw=CSV):
    source = upload(api, account, "p5-synthetic.csv", raw)
    return post(
        api,
        account,
        "/workflows",
        {
            "goal": "按月份和地区登记营收和成本",
            "document_ids": [source],
            "target_schema": SCHEMA,
        },
    )


def prepared(api, account, raw=CSV):
    receipt = intake(api, account, raw)
    completed(api, account, receipt)
    web = API + "/workflows/" + receipt["workflow_id"]
    wf = api.get(web, headers=account.headers).raise_for_status().json()
    extract = "/extractions/" + wf["extraction_id"]
    response = api.get(
        API + extract + "/records", headers=account.headers
    ).raise_for_status()
    confirmed = post(
        api,
        account,
        extract + "/confirm",
        {"version_id": response.json()["extraction_version_id"]},
        {"If-Match": response.headers["ETag"]},
    )
    completed(api, account, confirmed)
    data_id = (
        api.get(web, headers=account.headers)
        .raise_for_status()
        .json()["data_version_id"]
    )
    return receipt["workflow_id"], data_id


def analyze(api, account, prepared_source):
    workflow, data_id = prepared_source
    return post(
        api,
        account,
        "/workflows",
        {
            "kind": "analysis",
            "workflow_id": workflow,
            "source_data_version_id": data_id,
            "analysis_goal": "核对总营收",
            "metric_definitions": [
                {"id": "sales_total", "method": "sum", "field": "sales"}
            ],
            "expected_outputs": ["table"],
        },
    )


def report(api, account, prepared_source, raw):
    workflow, data_id = prepared_source
    web = f"/workflows/{workflow}"
    plan_version_id = (
        api.get(API + web, headers=account.headers)
        .raise_for_status()
        .json()["analysis_plan_version_id"]
    )
    (claim,) = (
        api.get(
            API + web + "/claims",
            headers=account.headers,
            params={"plan_version_id": plan_version_id},
        )
        .raise_for_status()
        .json()["claims"]
    )
    assert claim["available"]
    template = post(
        api,
        account,
        "/report-templates",
        {
            "source_id": upload(api, account, "p5-template.xlsx", raw),
            "display_name": "P5 reliability fixture",
            "template_type": "blank_template",
        },
    )
    completed(api, account, template)
    version = f"/report-templates/{template['template_id']}/versions/1"
    draft = api.get(API + version, headers=account.headers).raise_for_status()
    confirmed = post(
        api, account, version + "/confirm", {}, {"If-Match": draft.headers["ETag"]}
    )
    return post(
        api,
        account,
        "/generated-reports",
        {
            "workflow_id": workflow,
            "data_version_id": data_id,
            "analysis_plan_version_id": plan_version_id,
            "template_version_id": confirmed["template_version_id"],
            "claim_ids": [claim["claim_id"]],
            "report_goal": "Publish verified revenue.",
        },
    )


def set_rule(live, stage):
    live.compose(
        "exec",
        "-T",
        "backend",
        "sh",
        "-c",
        'printf %s "$1" > "$2"',
        "_",
        stage,
        STORAGE + "/.p5-rule",
    )


def marker(live, stage):
    def exists():
        try:
            raw = live.compose(
                "exec", "-T", "backend", "cat", STORAGE + "/.p5-" + stage
            )
            return json.loads(raw)
        except (RuntimeError, json.JSONDecodeError):
            return None

    return until(exists, 80)


def audit(live, *receipts, old_owner=None):
    return json.loads(
        live.compose(
            "exec",
            "-T",
            "backend",
            "python",
            "-c",
            AUDIT,
            *(item["job_id"] for item in receipts),
            old_owner or "-",
        )
    )


def native_runs(internal, remote, account, receipt):
    result = internal.get(
        f"/api/threads/{receipt['job_id']}/runs",
        headers=remote.headers(account.id),
    )
    return [] if result.status_code == 404 else result.raise_for_status().json()


def evidence(path, data):
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def test_queued_and_active_cancellation_fences_stale_publication(tmp_path, monkeypatch):
    with profile(tmp_path, monkeypatch) as (live, api, remote, internal):
        user, stranger = owner(api), owner(api)
        queued = intake(api, user)
        cancel = queued["status_url"] + "/cancel"
        assert api.post(cancel, headers=stranger.headers).status_code == 404
        assert api.post(cancel).status_code == 401
        assert (
            api.post(cancel, headers=user.headers).raise_for_status().json()["status"]
            == "cancelled"
        )
        assert api.post(cancel, headers=user.headers).status_code == 202
        live.compose("up", "-d", "--scale", "worker=2", "publisher", "worker")
        code = (
            "from uuid import UUID; from sys import argv; from app.core.config import settings;"
            "from app.core.task_queue import create_celery, publish_workflow;"
            "app=create_celery(settings); publish_workflow(app, UUID(argv[1]), 1); app.close()"
        )
        live.compose("exec", "-T", "publisher", "python", "-c", code, queued["job_id"])
        until(lambda: "workflow_message_skipped" in live.logs("worker"), 35)
        assert native_runs(internal, remote, user, queued) == []
        assert (
            progress(read_session(api, queued["status_url"], user.headers))[-1]["data"][
                "stage"
            ]
            == "task_cancelled"
        )

        source = prepared(api, user)
        set_rule(live, "active_cancel")
        active = analyze(api, user, source)
        fault = marker(live, "active_cancel")
        assert fault["job_id"] == active["job_id"]
        (run,) = native_runs(internal, remote, user, active)
        assert run["run_id"] == fault["run_id"] and run["status"] in {
            "pending",
            "running",
        }
        active_path = active["status_url"]
        first = read_session(
            api,
            active_path,
            user.headers,
            stop_at=lambda frame: frame["data"].get("stage") == "task_started",
        )
        cursor = progress(first)[-1]["id"]
        reply = (
            api.post(active_path + "/cancel", headers=user.headers)
            .raise_for_status()
            .json()
        )
        assert reply["status"] == "cancel_requested"
        completed(api, user, active, "cancelled")
        live.compose(
            "exec", "-T", "backend", "touch", STORAGE + "/.p5-resume-application"
        )
        until(lambda: not aio_ids(remote.state), 30)
        (stopped,) = native_runs(internal, remote, user, active)
        assert stopped["run_id"] == run["run_id"] and stopped["status"] == "interrupted"
        resumed = read_session(api, active_path, user.headers, after=cursor)
        assert [item["data"]["stage"] for item in progress(resumed)] == [
            "task_cancelled"
        ]
        assert cursor not in {item["id"] for item in progress(resumed)}
        check = audit(live, queued, active)
        assert check["holds"] == 0
        assert [item["started"] for item in check["jobs"]] == [False, True]
        for item in check["jobs"]:
            assert item["status"] == "cancelled"
            assert not any(
                item[key] for key in ("artifacts", "attempts", "plans", "reports")
            )
        audit(live, active, old_owner=fault["owner"])
        evidence(
            tmp_path / "cancellation.json",
            {
                "database": check,
                "active_before": run["status"],
                "remote_after": stopped["status"],
                "worker": fault,
                "sse_before": first,
                "sse_after": resumed,
            },
        )


def journal_path(remote, account, receipt, filename):
    return (
        remote.state
        / "data"
        / "users"
        / ("fastapi-" + account.id.hex)
        / "threads"
        / receipt["job_id"]
        / filename
    )


def journal_state(remote, account, receipt):
    path = journal_path(remote, account, receipt, "p3-analysis.sqlite3")
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        (value,) = db.execute("SELECT state FROM analysis").fetchone()
        return json.loads(value)


def kill_after_candidate(live, remote, account, receipt, fault):
    workers = live.compose("ps", "-q", "worker").splitlines()
    (target,) = [
        cid
        for cid in workers
        if docker("inspect", "--format", "{{.Config.Hostname}}", cid) == fault["node"]
    ]
    end = monotonic() + 50
    while monotonic() < end:
        journal = journal_state(remote, account, receipt)
        if journal and any(
            item["status"] == "succeeded" for item in journal["attempts"].values()
        ):
            assert not any(
                entry["receipt"]["status"] == "submitted"
                for entry in journal["claims"].values()
            ), "The execution result was already submitted"
            break
        sleep(0.025)
    else:
        pytest.fail("Missing durable native candidate before the Worker signal")
    docker("exec", target, "sh", "-c", 'kill -KILL "$1"', "_", str(fault["pid"]))
    return {
        "usage_at_signal": journal["usage"],
        "recorded_checks_at_signal": len(journal["claims"]),
    }


def assert_recovered_analysis(
    live, internal, remote, account, receipt, fault, generation
):
    state = audit(live, receipt, old_owner=fault["owner"])
    (row,) = state["jobs"]
    assert state["holds"] == 0 and row["generation"] == generation
    assert row["attempts"] == [generation] and len(row["codes"]) == 1
    assert row["plans"] == 1 and row["checks"] == ["passed"]
    assert row["artifacts"] == [generation] * 3
    (run,) = native_runs(internal, remote, account, receipt)
    assert run["run_id"] == row["run"] and run["status"] == "success"
    if fault.get("run_id"):
        assert fault["run_id"] == row["run"]
    native = journal_state(remote, account, receipt)
    assert native["usage"]["executions"] == native["usage"]["submissions"] == 1
    assert native["usage"]["model_calls"] == len(native["model_turns"]) > 0
    with sqlite3.connect(
        (remote.state / "sqlite/deerflow.db").as_uri() + "?mode=ro", uri=True
    ) as db:
        (count,) = db.execute(
            "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", (receipt["job_id"],)
        ).fetchone()
        assert count > 0
    return {
        "fault": fault,
        "database": row,
        "native_usage": native["usage"],
        "checkpoints": count,
    }


def test_worker_sigkill_windows_recover_without_duplicate_effects(
    tmp_path, monkeypatch
):
    with profile(tmp_path, monkeypatch) as (live, api, remote, internal):
        account = owner(api)
        live.compose("up", "-d", "--scale", "worker=2", "publisher", "worker")
        source = prepared(api, account)
        observations = {}
        windows = (
            ("before_claim", 1),
            ("during_analysis", 2),
            ("after_analysis", 2),
            ("after_verification", 2),
        )
        for stage, generation in windows:
            set_rule(live, stage)
            request = analyze(api, account, source)
            fault = marker(live, stage)
            assert fault["job_id"] == request["job_id"]
            when = {}
            if stage == "after_analysis":
                when = kill_after_candidate(live, remote, account, request, fault)
            completed(api, account, request)
            observations[stage] = (
                assert_recovered_analysis(
                    live, internal, remote, account, request, fault, generation
                )
                | when
            )
            evidence(tmp_path / "worker-faults.json", observations)
        assert {
            item["native_usage"]["model_calls"] for item in observations.values()
        } == {observations["before_claim"]["native_usage"]["model_calls"]}


def test_worker_sigkill_after_office_verification_recovers_publication(
    tmp_path, monkeypatch
):
    template = fixtures()["xlsx-blank_template"]
    with profile(tmp_path, monkeypatch) as (live, api, remote, internal):
        account = owner(api)
        live.compose("up", "-d", "--scale", "worker=2", "publisher", "worker")
        source = prepared(api, account)
        completed(api, account, analyze(api, account, source))
        set_rule(live, "report_before_mysql")
        request = report(api, account, source, template)
        fault = marker(live, "report_before_mysql")
        assert fault["job_id"] == request["job_id"]
        # The verified claim appears once on each of the fixture's two sheets.
        assert fault["checked_sections"] == fault["checked_rows"] == 2
        completed(api, account, request)
        result = audit(live, request, old_owner=fault["owner"])
        (row,) = result["jobs"]
        assert result["holds"] == 0 and row["generation"] == 2
        assert row["artifacts"] == [2] and row["reports"] == ["published"]
        (actual,) = native_runs(internal, remote, account, request)
        assert actual["status"] == "success" and actual["run_id"] == row["run"]
        path = journal_path(remote, account, request, "p4-report.sqlite3")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            bound_run, outcome = db.execute(
                "SELECT run_id, outcome FROM report_state"
            ).fetchone()
            phases = db.execute(
                "SELECT operation, finished_at IS NOT NULL, error FROM office_phase ORDER BY operation"
            ).fetchall()
        model_calls = json.loads(outcome)["model_calls"]
        assert bound_run == row["run"] and model_calls == 1
        # Check the entire journal, including the independent review receipts.
        # No missing, failed, duplicate or extra operation may survive recovery.
        assert phases == [
            ("render", 1, None),
            ("review:calculation:0", 1, None),
            ("review:report:0", 1, None),
            ("review:requirements:0", 1, None),
            ("verify", 1, None),
        ]
        evidence(
            tmp_path / "office-fault.json",
            {
                "fault": fault,
                "database": row,
                "model_calls": model_calls,
                "office_phases": phases,
            },
        )
