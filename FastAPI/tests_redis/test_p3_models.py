"""Exercise P3 storage and read contracts without remote services."""

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import UUID

import pytest
from app import cleaning_models, workflow_models  # noqa: F401
from app.analysis_models import (
    AnalysisClaim,
    AnalysisPlan,
    AnalysisPlanVersion,
    ClaimVerification,
)
from app.api.deps import get_current_user, get_db
from app.api.routes import analysis_workflow_reads
from app.models import User
from app.workflow_models import (
    DataVersion,
    Extraction,
    ExtractionVersion,
    WorkflowContextRevision,
    WorkflowJob,
    WorkflowRun,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

OWNER = UUID(int=1)
OTHER = UUID(int=2)
DIGEST = "1" * 64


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


def save(session: Session, row):
    session.add(row)
    session.flush()
    return row


@pytest.fixture
def scope(storage) -> tuple[UUID, UUID, UUID, UUID, UUID, UUID]:
    with Session(storage) as db:
        db.add_all(
            [
                User(id=OWNER, email="owner@example.com", hashed_password="fixture"),
                User(id=OTHER, email="other@example.com", hashed_password="fixture"),
            ]
        )
        db.flush()
        workflow = save(
            db,
            WorkflowRun(
                user_id=OWNER,
                goal="Compare revenue",
                request_key="first",
                request_hash=DIGEST,
                context_revision=1,
            ),
        )
        another = save(
            db,
            WorkflowRun(
                user_id=OWNER,
                goal="Another workflow",
                request_key="second",
                request_hash=DIGEST,
            ),
        )
        save(
            db,
            WorkflowContextRevision(
                user_id=OWNER,
                workflow_id=workflow.id,
                phase="analysis",
                revision=1,
                context_json={},
            ),
        )
        job = save(
            db,
            WorkflowJob(
                user_id=OWNER,
                workflow_id=workflow.id,
                phase="analysis",
                context_revision=1,
            ),
        )
        extraction = save(db, Extraction(user_id=OWNER, workflow_id=workflow.id))
        extraction_version = save(
            db,
            ExtractionVersion(
                user_id=OWNER,
                extraction_id=extraction.id,
                number=1,
            ),
        )
        source = save(
            db,
            DataVersion(
                user_id=OWNER,
                extraction_version_id=extraction_version.id,
                schema_definition={},
                row_count=2,
                content_sha256=DIGEST,
                storage_key="fixture",
                lineage_key="fixture",
                lineage_sha256=DIGEST,
            ),
        )
        plan = save(
            db,
            AnalysisPlan(
                user_id=OWNER,
                workflow_id=workflow.id,
                workflow_job_id=job.id,
                source_data_version_id=source.id,
                active_number=2,
                input_fingerprint=DIGEST,
            ),
        )
        older = save(
            db,
            AnalysisPlanVersion(
                user_id=OWNER,
                workflow_id=workflow.id,
                source_data_version_id=source.id,
                plan_id=plan.id,
                number=1,
                definition={"analysis_goal": "Earlier version"},
                plan_sha256=DIGEST,
            ),
        )
        version = save(
            db,
            AnalysisPlanVersion(
                user_id=OWNER,
                workflow_id=workflow.id,
                source_data_version_id=source.id,
                plan_id=plan.id,
                number=2,
                definition={
                    "analysis_goal": "Latest version",
                    "prompt": "private",
                    "metric_definitions": [
                        {"id": "revenue", "method": "sum", "source": "private"}
                    ],
                },
                plan_sha256=DIGEST,
            ),
        )
        result = (workflow.id, another.id, source.id, plan.id, version.id, older.id)
        db.commit()
        return result


def test_claim_scope_and_verification_pointer_are_enforced(storage, scope) -> None:
    workflow, another, source, _, version, older = scope
    with Session(storage) as db:
        with pytest.raises(IntegrityError), db.begin_nested():
            save(
                db,
                AnalysisClaim(
                    user_id=OWNER,
                    workflow_id=another,
                    source_data_version_id=source,
                    plan_version_id=version,
                    claim_type="numeric",
                    claim={},
                ),
            )
        with pytest.raises(IntegrityError), db.begin_nested():
            save(
                db,
                AnalysisClaim(
                    user_id=OTHER,
                    workflow_id=workflow,
                    source_data_version_id=source,
                    plan_version_id=version,
                    claim_type="numeric",
                    claim={},
                ),
            )
        first = save(
            db,
            AnalysisClaim(
                user_id=OWNER,
                workflow_id=workflow,
                source_data_version_id=source,
                plan_version_id=version,
                claim_type="numeric",
                claim={},
            ),
        )
        second = save(
            db,
            AnalysisClaim(
                user_id=OWNER,
                workflow_id=workflow,
                source_data_version_id=source,
                plan_version_id=older,
                claim_type="numeric",
                claim={},
            ),
        )
        saved = save(
            db,
            ClaimVerification(
                user_id=OWNER,
                claim_id=first.id,
                ordinal=1,
                status="passed",
                method="sum",
                result={},
                evidence_sha256=DIGEST,
            ),
        )
        assert first.verification_status == "needs_review"
        with pytest.raises(IntegrityError), db.begin_nested():
            second.verification_status = "passed"
            second.latest_verification_id = saved.id
            db.flush()
        with pytest.raises(IntegrityError), db.begin_nested():
            first.verification_status = "failed"
            first.latest_verification_id = saved.id
            db.flush()
        first.verification_status = "passed"
        first.latest_verification_id = saved.id
        db.commit()


def test_public_reads_scope_history_and_hide_internal_payloads(storage, scope) -> None:
    workflow, another, source, plan, version, older = scope
    app = FastAPI()
    app.include_router(analysis_workflow_reads.router)

    def session_dep():
        with Session(storage) as db:
            yield db

    current = OWNER

    def user_dep():
        return User(id=current, email="reader@example.com", hashed_password="fixture")

    app.dependency_overrides[get_db] = session_dep
    app.dependency_overrides[get_current_user] = user_dep
    client = TestClient(app)
    url = f"/workflows/{workflow}"
    with Session(storage) as db:
        created = datetime(2026, 12, 11, tzinfo=UTC)
        claims = [
            save(
                db,
                AnalysisClaim(
                    user_id=OWNER,
                    workflow_id=workflow,
                    source_data_version_id=source,
                    plan_version_id=version,
                    claim_type="numeric",
                    created_at=created,
                    id=UUID(int=claim_id),
                    claim={"claim_text": "Revenue", "value": "12", "code": "private"},
                ),
            )
            for claim_id in (10, 11)
        ]
        for ordinal, status in [(1, "failed"), (2, "passed")]:
            latest = save(
                db,
                ClaimVerification(
                    user_id=OWNER,
                    claim_id=claims[0].id,
                    ordinal=ordinal,
                    status=status,
                    method="sum",
                    result={
                        "code": "matched",
                        "recomputed": "12",
                        "private_candidate": "private",
                    },
                    evidence_sha256=DIGEST,
                ),
            )
            claims[0].verification_status = latest.status
            claims[0].latest_verification_id = latest.id
        first = str(claims[0].id)
        second = str(claims[1].id)
        db.commit()

    current_plan = client.get(f"{url}/analysis-plans/{plan}")
    assert current_plan.status_code == 200
    assert (
        current_plan.json()["version"]["definition"]["analysis_goal"]
        == "Latest version"
    )
    assert "private" not in current_plan.text
    historical = client.get(
        f"{url}/analysis-plans/{plan}", params={"version_id": str(older)}
    )
    assert (
        historical.json()["version"]["definition"]["analysis_goal"] == "Earlier version"
    )
    assert (
        client.get(
            f"{url}/analysis-plans/{plan}", params={"version_id": str(another)}
        ).status_code
        == 404
    )

    page = client.get(
        f"{url}/claims", params={"limit": 1, "plan_version_id": str(version)}
    ).json()
    assert [claim["claim_id"] for claim in page["claims"]] == [first]
    assert page["claims"][0]["latest_verification"]["status"] == "passed"
    assert "private" not in str(page)
    cursor = page["next_cursor"]
    assert (
        client.get(f"{url}/claims", params={"limit": 1, "cursor": cursor}).json()[
            "claims"
        ][0]["claim_id"]
        == second
    )
    assert (
        client.get(
            f"{url}/claims", params={"plan_version_id": str(older), "cursor": cursor}
        ).status_code
        == 400
    )
    assert (
        client.get(
            f"/workflows/{another}/claims", params={"cursor": cursor}
        ).status_code
        == 400
    )
    assert (
        client.get(
            f"/workflows/{another}/claims", params={"plan_version_id": str(version)}
        ).status_code
        == 404
    )

    history = client.get(f"{url}/claims/{first}/verifications")
    assert [item["status"] for item in history.json()["verifications"]] == [
        "failed",
        "passed",
    ]
    assert history.json()["verifications"][-1]["recomputed"] == "12"
    assert "private" not in history.text
    assert (
        client.get(f"/workflows/{another}/claims/{first}/verifications").status_code
        == 404
    )
    current = OTHER
    assert client.get(f"{url}/analysis-plans/{plan}").status_code == 404
    assert client.get(f"{url}/claims").status_code == 404
    assert client.get(f"{url}/claims/{first}/verifications").status_code == 404
