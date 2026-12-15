"""Synthetic P3 evidence; real P4 routes, journal, native offline model, Office containers.
Standalone child of reporting.tests.evaluate_review. Reuses P4's SQLite fixtures and test auth.
"""

import base64
import json
import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.analysis_models import AnalysisClaim, ClaimVerification
from app.api.deps import get_current_user, get_db
from app.api.routes import reports, workflows
from app.core.config import settings
from app.models import AnalysisQueueGate, User
from app.report_models import GeneratedReport, ReportTemplate, ReportTemplateVersion
from app.services import execution_lease, report_runner, workflow_runner
from app.services.cleaning_storage import digest
from app.services.execution_lease import WorkflowLease
from app.services.workflow_context import advance_revision, read_revision
from app.services.workflow_storage import document_file, publish_bytes
from app.workflow_models import (
    DataVersion,
    ExtractionSource,
    SourceDocument,
    WorkflowContextRevision,
    WorkflowJob,
    WorkflowOutbox,
    WorkflowRun,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from tests_redis.test_p4_models import OTHER, OWNER, save, scopes, storage

PAYLOAD = {}


def setup_scope(db, scope, raw, *, multi=False):
    db.add(AnalysisQueueGate(id=1))
    db.get(WorkflowJob, scope.job_id).status = "succeeded"
    db.get(WorkflowRun, scope.workflow_id).context_revision = 1
    template = db.get(ReportTemplateVersion, scope.template_version_id)
    template.spec = {
        "confirmation_status": "confirmed",
        "display_name": "营业情况",
        "writing_style": "简洁",
        "unresolved_rules": [],
        "report_sections": [
            {
                "id": "business",
                "title": "经营摘要",
                "level": 1,
                "required": True,
                "metric_ids": [],
                "headers": [],
                "column_widths": [],
                "chart_required": False,
            }
        ],
    }
    template.spec_sha256 = digest(template.spec)
    document = db.get(SourceDocument, scope.source_document_id)
    target = document_file(OWNER, document.id, "docx")
    document.storage_key = target.key
    document.size_bytes = len(raw)
    document.sha256 = publish_bytes(target, raw, len(raw) + 1)
    db.get(ReportTemplate, scope.template_id).source_sha256 = document.sha256
    data = db.get(DataVersion, scope.data_version_id)
    data.schema_definition = {"fields": []}
    other = save(
        db,
        SourceDocument(
            user_id=OWNER,
            file_name="records.csv",
            document_type="csv",
            size_bytes=16,
            sha256=data.content_sha256,
            storage_key=uuid4().hex,
        ),
    )
    save(
        db,
        ExtractionSource(
            user_id=OWNER,
            extraction_version_id=data.extraction_version_id,
            document_id=other.id,
            position=0,
            input_sha256=other.sha256,
            parse_status="parsed",
        ),
    )
    claims = []
    for metric, method, value, unit in [
        ("实收额", "sum", "24500", "元"),
        ("停业", "source", "北区门店停业检修", ""),
        *(
            [
                ("复业", "source", "北区门店复业", ""),
                ("盘点", "source", "仓库已盘点", ""),
                ("调货", "source", "仓库已调货", ""),
            ]
            if multi
            else []
        ),
    ]:
        claim = save(
            db,
            AnalysisClaim(
                user_id=OWNER,
                workflow_id=scope.workflow_id,
                source_data_version_id=data.id,
                plan_version_id=scope.analysis_plan_version_id,
                claim_type="numeric" if method == "sum" else "fact",
                claim={"metric_id": metric, "unit": unit, "value": value},
            ),
        )
        receipt = save(
            db,
            ClaimVerification(
                user_id=OWNER,
                claim_id=claim.id,
                ordinal=1,
                status="passed",
                method=method,
                result={"recomputed": value},
                evidence_sha256=digest(value),
            ),
        )
        claim.latest_verification_id, claim.verification_status = receipt.id, "passed"
        claims.append(str(claim.id))
    db.commit()
    return {
        "workflow_id": str(scope.workflow_id),
        "data_version_id": str(scope.data_version_id),
        "analysis_plan_version_id": str(scope.analysis_plan_version_id),
        "template_version_id": str(scope.template_version_id),
        "claim_ids": claims,
        "report_goal": "实收额以及停业" + ("以及复业以及盘点以及调货" if multi else ""),
    }


def test_scenario(storage, scopes, monkeypatch):
    state = Path(PAYLOAD["state"])
    assert settings.REPORT_STORAGE_ROOT.resolve() == (state / "files").resolve()
    assert settings.DEERFLOW_ENDPOINT.startswith("http://127.0.0.1:")
    monkeypatch.setattr(settings, "ANALYSIS_EXECUTION", "celery")
    monkeypatch.setattr(settings, "REPORT_WORKFLOWS_ENABLED", True)
    now = datetime.now(UTC)
    for module in (reports, workflows, execution_lease, workflow_runner, report_runner):
        monkeypatch.setattr(module, "database_now", lambda db: now, raising=False)
    for module in (workflow_runner, report_runner):
        monkeypatch.setattr(module, "engine", storage)
    multi = PAYLOAD.get("multi", False)
    with Session(storage) as db:
        body = setup_scope(
            db, scopes[0], base64.b64decode(PAYLOAD["template"]), multi=multi
        )

    app = FastAPI()
    app.include_router(reports.router)

    def dbdep():
        with Session(storage) as db:
            yield db

    who = OWNER

    def user():
        return User(id=who, email="test@example.org", hashed_password="fixture")

    app.dependency_overrides[get_db] = dbdep
    app.dependency_overrides[get_current_user] = user

    with TestClient(app) as client:
        result = (
            client.post(
                "/generated-reports",
                json=body,
                headers={"Idempotency-Key": "review-case"},
            )
            .raise_for_status()
            .json()
        )
        report_id = UUID(result["report_id"])
        path = "/generated-reports/" + str(report_id)

        def take_lease(report_id):
            with Session(storage) as db:
                row = db.get(GeneratedReport, report_id)
                job = db.get(WorkflowJob, row.job_id)
                context = (
                    db.exec(
                        select(WorkflowContextRevision).where(
                            WorkflowContextRevision.workflow_id == job.workflow_id,
                            WorkflowContextRevision.revision == job.context_revision,
                        )
                    )
                    .one()
                    .context_json
                )
                job.execution_owner = uuid4()
                job.lease_expires_at = now + timedelta(seconds=120)
                job.status = "running"
                lease = WorkflowLease(job.id, job.generation, job.execution_owner)
                db.commit()
                db.refresh(job)
                db.expunge(job)
            return lease, job, context

        def execute(identifier):
            report_runner.run_report_job(*take_lease(identifier))

        if multi:
            from app.services import report_review as rr
            from app.services.report_gateway import ReportGateway

            # A conservative test writer fixes one real omission per turn.
            # HTTP, offline assessment, render, verify, journal and persistence are real.
            amend = rr.amend
            monkeypatch.setattr(
                rr, "amend", lambda draft, issues: amend(draft, issues[:1])
            )
            real_review = ReportGateway.review
            interrupted = []

            class LostResponse(Exception):
                pass

            def review_once(gateway, stage, data, revision=0):
                response = real_review(gateway, stage, data, revision)
                if stage == "report" and revision == 2:
                    interrupted.append(response)
                    if len(interrupted) == 1:
                        raise LostResponse
                return response

            monkeypatch.setattr(ReportGateway, "review", review_once)
            with pytest.raises(LostResponse):
                execute(report_id)
            with Session(storage) as db:
                report = db.get(GeneratedReport, report_id)
                assert report.status == "pending"
                job = db.get(WorkflowJob, report.job_id)
                original_run = job.gateway_run_id
                assert original_run
                job.generation += 1
                db.add(job)
                db.commit()
        execute(report_id)
        row = client.get(path).raise_for_status().json()
        (state / "result.json").write_text(
            json.dumps(row, ensure_ascii=False, indent=2), encoding="utf8"
        )
        print(
            "delivery",
            row["status"],
            row["delivery_state"],
            row["failure_code"],
            row["review"].get("reason"),
            flush=True,
        )
        assert row["delivery_state"] == "ready_for_review"
        review = row["manifest"]["review"]
        if multi:
            assert len(interrupted) == 2 and interrupted[0] == interrupted[1]
            assert [len(r["issues"]) for r in review["rounds"]] == [4, 3, 2, 1]
            assert [
                h["revision"] for h in review["history"] if h["stage"] == "report"
            ] == list(range(5))
            with Session(storage) as db:
                job = db.get(WorkflowJob, db.get(GeneratedReport, report_id).job_id)
                assert (
                    job.gateway_run_id == original_run and not job.remote_capacity_held
                )
            receipt = row["manifest"]["artifacts"][0]
            raw = (
                client.get(path + "/artifacts/" + receipt["id"])
                .raise_for_status()
                .content
            )
            assert sha256(raw).hexdigest() == receipt["sha256"]
            assert (
                len({receipt["sha256"], *(r["sha256"] for r in review["rounds"])}) == 5
            )
            text = "".join(row["manifest"]["verification"]["layout"][0]["paragraphs"])
            assert all(k in text for k in ("停业", "复业", "盘点", "调货"))
            (state / "four-revisions.docx").write_bytes(raw)
            print(
                "4 revisions, 5 unique verified files, round 2 receipt replay, original run retained",
                flush=True,
            )
            return
        assert (
            len(review["rounds"]) == 1
            and review["rounds"][0]["issues"][0]["original"] == "停业"
        )
        assert [h["stage"] for h in review["history"]] == [
            "requirements",
            "calculation",
            "report",
            "report",
        ]
        receipt = row["manifest"]["artifacts"][0]
        url = path + "/artifacts/" + receipt["id"]
        raw = client.get(url).raise_for_status().content
        assert sha256(raw).hexdigest() == receipt["sha256"]
        assert any(
            "北区门店停业检修" in p
            for p in row["manifest"]["verification"]["layout"][0]["paragraphs"]
        )
        (state / "report.docx").write_bytes(raw)
        acceptance = {"version": 1, "sha256": receipt["sha256"]}
        who = OTHER
        assert client.get(path).status_code == client.get(url).status_code == 404
        assert client.post(path + "/accept", json=acceptance).status_code == 404
        who = OWNER
        assert client.get(path + "/draft").status_code == 404
        assert (
            client.post(
                path + "/accept", json=acceptance | {"sha256": "b" * 64}
            ).status_code
            == 409
        )

        # Simulate a superseding failure in an isolated transaction. Roll it back
        # so the valid adoption case still uses the original, unmodified fixture.
        def failed_verification():
            with Session(storage) as db:
                current = db.get(AnalysisClaim, UUID(body["claim_ids"][0]))
                newer = save(
                    db,
                    ClaimVerification(
                        user_id=OWNER,
                        claim_id=current.id,
                        ordinal=2,
                        status="failed",
                        method="sum",
                        result={"reason": "changed"},
                    ),
                )
                current.verification_status = "failed"
                current.latest_verification_id = newer.id
                db.flush()
                yield db

        app.dependency_overrides[get_db] = failed_verification
        refused = client.post(path + "/accept", json=acceptance)
        assert (
            refused.status_code == 409
            and refused.json()["detail"] == "Evidence or file no longer valid"
        )
        app.dependency_overrides[get_db] = dbdep
        adopted = (
            client.post(path + "/accept", json=acceptance).raise_for_status().json()
        )
        assert adopted == client.post(path + "/accept", json=acceptance).json()
        assert client.get(path).json()["delivery_state"] == "accepted"
        changed = (
            client.post(
                "/generated-reports",
                json=body
                | {
                    "previous_report_id": str(report_id),
                    "report_goal": "实收额、客流",
                    "allow_partial": True,
                },
                headers={"Idempotency-Key": "revision-case"},
            )
            .raise_for_status()
            .json()
        )
        assert (
            client.get("/generated-reports/" + changed["report_id"]).json()["version"]
            == 2
        )
        assert (
            client.get(url).content == raw
            and client.get(path).json()["delivery_state"] == "accepted"
        )
        child = "/generated-reports/" + changed["report_id"]
        execute(UUID(changed["report_id"]))
        preview = client.get(child).raise_for_status().json()
        print(
            "draft",
            preview["delivery_state"],
            preview["failure_code"],
            preview["review"].get("reason"),
            flush=True,
        )
        assert (
            preview["delivery_state"] == "partial"
            and preview["draft_available"]
            and not preview["manifest"]
        )
        with Session(storage) as db:
            candidate = db.get(GeneratedReport, UUID(changed["report_id"])).manifest[
                "private_candidates"
            ][0]
        partial = client.get(child + "/draft").raise_for_status()
        assert "PARTIAL-DRAFT" in partial.headers["content-disposition"]
        from io import BytesIO
        from zipfile import ZipFile

        with ZipFile(BytesIO(partial.content)) as z:
            xml = z.read("word/document.xml").decode()
            assert "部分草稿" in xml and "客流" in xml
        assert client.get(child + "/artifacts/" + candidate["id"]).status_code == 404
        assert (
            client.post(
                child + "/accept", json={"sha256": candidate["sha256"], "version": 2}
            ).status_code
            == 409
        )
        who = OTHER
        assert client.get(child + "/draft").status_code == 404
        who = OWNER
        assert client.get(url).content == raw
        # Simulate a recoverable calculation finding on the confirmed scope.
        # Keep the follow-up in this isolated SQL outbox. Do not run the P3 model.
        with Session(storage) as db:
            flow = db.get(WorkflowRun, UUID(body["workflow_id"]))
            data = db.get(DataVersion, UUID(body["data_version_id"]))
            scope = {"fact_refs": [], "metric_definitions": []}
            advance_revision(
                db,
                flow,
                "analysis",
                {
                    "analysis_purpose": "report",
                    "source_data_version_id": str(data.id),
                    "active_plan_version": body["analysis_plan_version_id"],
                    "analysis_scope": scope,
                    "input_fingerprint": digest(
                        {
                            "version": str(data.id),
                            "csv": data.content_sha256,
                            "lineage": data.lineage_sha256,
                            "scope": scope,
                        }
                    ),
                },
                expected_revision=flow.context_revision,
            )
            db.commit()
        pending = (
            client.post(
                "/generated-reports",
                json=body,
                headers={"Idempotency-Key": "calculation-case"},
            )
            .raise_for_status()
            .json()
        )
        report_key = UUID(pending["report_id"])
        lease, _job, context = take_lease(report_key)
        with Session(storage) as db:
            current = db.get(GeneratedReport, report_key)
            db.expunge(current)
        finding = {
            "requirement": "r0",
            "action": "recalculate",
            "original": "实收额",
            "advice": "模型生成的不可信操作",
        }
        hold = {
            "issues": [finding],
            "state": "needs_review",
            "spec_sha256": review["spec_sha256"],
            "sources_sha256": review["sources_sha256"],
        }
        report_runner.hold_report(lease, current, context, hold)
        with Session(storage) as db:
            follow = db.exec(
                select(WorkflowJob).where(WorkflowJob.phase == "analysis")
            ).one()
            assert (
                follow.status == "queued"
                and db.get(WorkflowOutbox, follow.id).job_id == follow.id
            )
            revision = read_revision(
                db, OWNER, follow.workflow_id, follow.context_revision
            ).context_json
            assert revision["review_recalculation"]["report_id"] == str(report_key)
            assert (
                revision["analysis_purpose"] == "task"
                and "实收额" in revision["analysis_goal"]
            )
            assert finding["advice"] not in revision["analysis_goal"]
            from app.services.report_review import queue_recalculation

            queue_recalculation(
                db, db.get(WorkflowRun, follow.workflow_id), current, revision, hold
            )
            assert (
                len(
                    db.exec(
                        select(WorkflowJob).where(WorkflowJob.phase == "analysis")
                    ).all()
                )
                == 1
            )
        print(
            "calculation finding -> one job + outbox, no repeated scheduling",
            flush=True,
        )
        print(
            "omission repaired, verified, adopted, owner isolation + v2 parent retained",
            flush=True,
        )


if __name__ == "__main__":
    PAYLOAD.update(json.load(sys.stdin))
    with pytest.MonkeyPatch.context() as mp:
        test_db = storage.__wrapped__()
        db = next(test_db)
        try:
            test_scenario(db, scopes.__wrapped__(db), mp)
        finally:
            test_db.close()
