"""Exercise P4 database ownership, evidence bindings and version constraints."""

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from app import cleaning_models  # noqa: F401
from app.analysis_models import AnalysisPlan, AnalysisPlanVersion
from app.models import User
from app.report_models import GeneratedReport, ReportTemplate, ReportTemplateVersion
from app.workflow_models import (
    DataVersion,
    Extraction,
    ExtractionVersion,
    SourceDocument,
    WorkflowContextRevision,
    WorkflowJob,
    WorkflowRun,
)
from sqlalchemy import Engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

OWNER = UUID(int=1)
OTHER = UUID(int=2)
DIGEST = "a" * 64


@pytest.fixture
def storage() -> Iterator[Engine]:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )

    @event.listens_for(engine, "connect")
    def initialize(connection: sqlite3.Connection, _record: object) -> None:
        def sort_key(first: str, second: str) -> int:
            return (first > second) - (first < second)

        for name in ("utf8mb4_0900_as_ci", "utf8mb4_0900_bin"):
            connection.create_collation(name, sort_key)
        connection.execute("PRAGMA foreign_keys=ON")

    SQLModel.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def save[T: SQLModel](db: Session, row: T) -> T:
    db.add(row)
    db.flush()
    return row


@dataclass(frozen=True)
class ReportScope:
    workflow_id: UUID
    job_id: UUID
    data_version_id: UUID
    analysis_plan_version_id: UUID
    source_document_id: UUID
    template_id: UUID
    template_version_id: UUID


def make_scope(db: Session, owner: UUID) -> ReportScope:
    key = uuid4().hex
    workflow = save(
        db,
        WorkflowRun(
            user_id=owner, goal="Revenue report", request_key=key, request_hash=DIGEST
        ),
    )
    save(
        db,
        WorkflowContextRevision(
            user_id=owner,
            workflow_id=workflow.id,
            revision=1,
            phase="report",
            context_json={},
        ),
    )
    job = save(
        db,
        WorkflowJob(
            user_id=owner,
            workflow_id=workflow.id,
            context_revision=1,
            phase="report",
        ),
    )
    extraction = save(db, Extraction(user_id=owner, workflow_id=workflow.id))
    revision = save(
        db, ExtractionVersion(user_id=owner, extraction_id=extraction.id, number=1)
    )
    data = save(
        db,
        DataVersion(
            user_id=owner,
            extraction_version_id=revision.id,
            schema_definition={},
            row_count=1,
            content_sha256=DIGEST,
            storage_key=key,
            lineage_key=key,
            lineage_sha256=DIGEST,
        ),
    )
    plan = save(
        db,
        AnalysisPlan(
            user_id=owner,
            workflow_id=workflow.id,
            workflow_job_id=job.id,
            source_data_version_id=data.id,
            input_fingerprint=DIGEST,
        ),
    )
    plan_version = save(
        db,
        AnalysisPlanVersion(
            user_id=owner,
            workflow_id=workflow.id,
            source_data_version_id=data.id,
            plan_id=plan.id,
            number=1,
            definition={},
            plan_sha256=DIGEST,
        ),
    )
    source = save(
        db,
        SourceDocument(
            user_id=owner,
            file_name="fixture.docx",
            document_type="docx",
            size_bytes=64,
            sha256=DIGEST,
            storage_key=key,
        ),
    )
    template = save(
        db,
        ReportTemplate(
            user_id=owner,
            workflow_id=workflow.id,
            source_document_id=source.id,
            display_name="Revenue report",
            template_type="blank_template",
            output_format="docx",
            source_sha256=DIGEST,
        ),
    )
    version = save(
        db,
        ReportTemplateVersion(
            user_id=owner,
            template_id=template.id,
            version=1,
            spec={"report_sections": [{"id": "revenue"}]},
            spec_sha256=DIGEST,
            status="confirmed",
            confirmed_at=datetime.now(UTC),
        ),
    )
    return ReportScope(
        workflow.id,
        job.id,
        data.id,
        plan_version.id,
        source.id,
        template.id,
        version.id,
    )


@pytest.fixture
def scopes(storage: Engine) -> tuple[ReportScope, ReportScope, ReportScope]:
    with Session(storage) as db:
        db.add_all(
            [
                User(
                    id=OWNER,
                    email="report-owner@example.com",
                    hashed_password="fixture",
                ),
                User(
                    id=OTHER,
                    email="report-other@example.com",
                    hashed_password="fixture",
                ),
            ]
        )
        db.flush()
        result = make_scope(db, OWNER), make_scope(db, OWNER), make_scope(db, OTHER)
        db.commit()
        return result


def make_report(scope: ReportScope, **changes: Any) -> GeneratedReport:
    return GeneratedReport(
        **(
            {
                "user_id": OWNER,
                "workflow_id": scope.workflow_id,
                "job_id": scope.job_id,
                "data_version_id": scope.data_version_id,
                "analysis_plan_version_id": scope.analysis_plan_version_id,
                "template_version_id": scope.template_version_id,
                "series_id": uuid4(),
                "version": 1,
                "request_goal": "Summarize verified revenue",
                "evidence_sha256": DIGEST,
            }
            | changes
        )
    )


def test_template_source_and_versions_are_owner_scoped(storage: Engine, scopes) -> None:
    own, _, outsider = scopes
    with Session(storage) as db:
        with pytest.raises(IntegrityError), db.begin_nested():
            save(
                db,
                ReportTemplate(
                    user_id=OTHER,
                    workflow_id=outsider.workflow_id,
                    source_document_id=own.source_document_id,
                    display_name="Unauthorized copy",
                    template_type="historical_report",
                    output_format="docx",
                    source_sha256=DIGEST,
                ),
            )
        for owner, version in ((OTHER, 2), (OWNER, 1)):
            with pytest.raises(IntegrityError), db.begin_nested():
                save(
                    db,
                    ReportTemplateVersion(
                        user_id=owner, template_id=own.template_id, version=version
                    ),
                )
        saved = save(
            db,
            ReportTemplateVersion(
                user_id=OWNER, template_id=own.template_id, version=2
            ),
        )
        assert saved.status == "pending"
        assert saved.spec == {}
        assert saved.historical_facts == saved.diagnostics == []


@pytest.mark.parametrize(
    ("field", "source"),
    [
        ("job_id", "other-workflow"),
        ("data_version_id", "other-workflow"),
        ("analysis_plan_version_id", "other-workflow"),
        ("template_version_id", "other-owner"),
    ],
)
def test_report_rejects_mismatched_references(
    storage: Engine, scopes, field: str, source: str
) -> None:
    own, another, outsider = scopes
    target = another if source == "other-workflow" else outsider
    with Session(storage) as db, pytest.raises(IntegrityError):
        save(db, make_report(own, **{field: getattr(target, field)}))


def test_report_keeps_a_single_version_per_series_and_report_per_job(
    storage: Engine, scopes
) -> None:
    own, another, _ = scopes
    with Session(storage) as db:
        first = save(db, make_report(own))
        assert first.status == "pending"
        assert first.manifest == {}
        assert first.claim_snapshot == []
        with pytest.raises(IntegrityError), db.begin_nested():
            save(db, make_report(own))
        with pytest.raises(IntegrityError), db.begin_nested():
            save(db, make_report(another, series_id=first.series_id))
        with pytest.raises(IntegrityError), db.begin_nested():
            save(
                db,
                make_report(
                    another, series_id=first.series_id, version=2, parent_id=first.id
                ),
            )


def test_report_revision_keeps_the_published_parent(storage: Engine, scopes) -> None:
    own, _, _ = scopes
    with Session(storage) as db:
        published = save(
            db,
            make_report(
                own,
                status="published",
                published_at=datetime.now(UTC),
                manifest={"sha256": DIGEST},
            ),
        )
        next_job = save(
            db,
            WorkflowJob(
                user_id=OWNER,
                workflow_id=own.workflow_id,
                context_revision=1,
                phase="report",
            ),
        )
        revision = save(
            db,
            make_report(
                own,
                job_id=next_job.id,
                parent_id=published.id,
                series_id=published.series_id,
                version=2,
            ),
        )
        db.refresh(published)
        assert revision.parent_id == published.id
        assert published.version == 1
        assert published.status == "published"
        assert published.manifest == {"sha256": DIGEST}


def test_report_and_template_version_status_values_are_checked(
    storage: Engine, scopes
) -> None:
    own, _, _ = scopes
    with Session(storage) as db:
        with pytest.raises(IntegrityError), db.begin_nested():
            save(db, make_report(own, status="PUBLISHED"))
        with pytest.raises(IntegrityError), db.begin_nested():
            save(
                db,
                ReportTemplateVersion(
                    user_id=OWNER,
                    template_id=own.template_id,
                    version=2,
                    status="CONFIRMED",
                ),
            )


def test_report_admission_and_pending_report_recheck_latest_verification(
    storage: Engine, scopes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Generator

    from app.analysis_models import AnalysisClaim, ClaimVerification
    from app.api.deps import get_current_user, get_db
    from app.api.routes import reports, workflows
    from app.core.config import settings
    from app.models import AnalysisQueueGate
    from app.services import report_runner
    from app.services.cleaning_storage import digest
    from app.services.report_content import ReportFailure
    from app.workflow_models import WorkflowOutbox, ExtractionSource
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlmodel import col, select

    scope = scopes[0]
    now = datetime(2026, 12, 12, tzinfo=UTC)
    monkeypatch.setattr(settings, "ANALYSIS_EXECUTION", "celery")
    monkeypatch.setattr(workflows, "database_now", lambda _session: now)
    monkeypatch.setattr(report_runner, "engine", storage)

    def db_dependency() -> Generator[Session]:
        with Session(storage) as db:
            yield db

    def owner_dependency() -> User:
        return User(
            id=OWNER, email="report-owner@example.com", hashed_password="fixture"
        )

    with Session(storage) as db:
        db.add(AnalysisQueueGate(id=1))
        analysis_job = db.get(WorkflowJob, scope.job_id)
        assert analysis_job
        analysis_job.status = "succeeded"
        workflow = db.get(WorkflowRun, scope.workflow_id)
        assert workflow
        workflow.context_revision = 1
        # The analysis data and the template must have distinct source documents.
        data = db.get(DataVersion, scope.data_version_id)
        assert data
        data.schema_definition = {"fields": [{"field_id": "sales", "display_name": "Sales"}]}
        original = save(db, SourceDocument(
            user_id=OWNER, file_name="sales.csv", document_type="csv",
            size_bytes=16, sha256="b" * 64, storage_key=uuid4().hex,
        ))
        save(db, ExtractionSource(
            user_id=OWNER, extraction_version_id=data.extraction_version_id,
            document_id=original.id, position=0, input_sha256=original.sha256,
            parse_status="parsed",
        ))
        template = db.get(ReportTemplateVersion, scope.template_version_id)
        assert template
        template.spec = {
            "confirmation_status": "confirmed",
            "display_name": "Verified sales",
            "unresolved_rules": [],
            "report_sections": [
                {
                    "id": "sales",
                    "title": "Sales",
                    "required": True,
                    "metric_ids": [],
                    "chart_required": False,
                }
            ],
        }
        template.spec_sha256 = digest(template.spec)
        claim = save(
            db,
            AnalysisClaim(
                user_id=OWNER,
                workflow_id=scope.workflow_id,
                source_data_version_id=scope.data_version_id,
                plan_version_id=scope.analysis_plan_version_id,
                claim_type="numeric",
                claim={"metric_id": "sales", "unit": None, "value": "24.50"},
            ),
        )
        first = save(
            db,
            ClaimVerification(
                user_id=OWNER,
                claim_id=claim.id,
                ordinal=1,
                status="passed",
                method="sum",
                result={"recomputed": "24.50"},
                evidence_sha256=DIGEST,
            ),
        )
        claim.latest_verification_id = first.id
        claim.verification_status = first.status
        claim_id, first_id = claim.id, first.id
        db.commit()

    app = FastAPI()
    app.include_router(reports.router)
    app.dependency_overrides[get_db] = db_dependency
    app.dependency_overrides[get_current_user] = owner_dependency
    body = {
        "workflow_id": str(scope.workflow_id),
        "data_version_id": str(scope.data_version_id),
        "analysis_plan_version_id": str(scope.analysis_plan_version_id),
        "template_version_id": str(scope.template_version_id),
        "claim_ids": [str(claim_id)],
    }
    with TestClient(app) as client:
        admitted = client.post(
            "/generated-reports",
            json=body,
            headers={"Idempotency-Key": "before-review"},
        )
        assert admitted.status_code == 202, admitted.json()
        report_id = UUID(admitted.json()["report_id"])
        with Session(storage) as db:
            pending = db.get(GeneratedReport, report_id)
            claim = db.get(AnalysisClaim, claim_id)
            assert pending and claim
            assert pending.claim_snapshot[0]["verification_id"] == str(first_id)
            assert claim.latest_verification_id == first_id
            job = db.get(WorkflowJob, pending.job_id)
            assert job
            context = {
                "report_id": str(report_id),
                "report_evidence_sha256": pending.evidence_sha256,
            }

            second = save(
                db,
                ClaimVerification(
                    user_id=OWNER,
                    claim_id=claim.id,
                    ordinal=2,
                    status="failed",
                    method="sum",
                    result={"recomputed": "23.00", "code": "value_mismatch"},
                    evidence_sha256=DIGEST,
                ),
            )
            claim.latest_verification_id, claim.verification_status = (
                second.id,
                second.status,
            )
            second_id = second.id
            db.commit()
            with pytest.raises(ReportFailure, match="report_claim_unverified"):
                report_runner.load_report(job, context)
            job.status = "cancelled"
            db.commit()

        refused = client.post(
            "/generated-reports", json=body, headers={"Idempotency-Key": "after-review"}
        )
        assert refused.status_code == 422
        assert refused.json() == {"detail": "report_claim_unverified"}
        pending_response = client.get("/generated-reports/" + str(report_id))
        assert pending_response.json()["manifest"] is None
        with Session(storage) as db:
            claim = db.get(AnalysisClaim, claim_id)
            pending = db.get(GeneratedReport, report_id)
            assert claim and pending
            assert claim.latest_verification_id == second_id
            assert pending.claim_snapshot[0]["verification_id"] == str(first_id)
            assert pending.status == "pending"
            assert len(db.exec(select(GeneratedReport)).all()) == 1
            assert len(db.exec(select(WorkflowOutbox)).all()) == 1
            assert (
                len(
                    db.exec(
                        select(ClaimVerification).where(
                            col(ClaimVerification.claim_id) == claim_id
                        )
                    ).all()
                )
                == 2
            )
