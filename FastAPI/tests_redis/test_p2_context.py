"""Exercise immutable context compaction through the workflow revision store."""

import sqlite3
from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
from app.models import User
from app.services.context_compactor import compact_workflow_context
from app.services.workflow_context import advance_revision, read_revision
from app.workflow_models import WorkflowContextRevision, WorkflowJob, WorkflowRun
from sqlalchemy import Engine, event
from sqlmodel import Session, SQLModel, create_engine

OWNER = UUID(int=1)
OTHER_OWNER = UUID(int=2)


@pytest.fixture
def context_engine() -> Iterator[Engine]:
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def register_collation(connection: sqlite3.Connection, _record: object) -> None:
        connection.create_collation(
            "utf8mb4_0900_as_ci", lambda left, right: (left > right) - (left < right)
        )
        connection.execute("PRAGMA foreign_keys=ON")

    SQLModel.metadata.create_all(
        engine,
        tables=[
            User.__table__,
            WorkflowRun.__table__,
            WorkflowContextRevision.__table__,
            WorkflowJob.__table__,
        ],
    )
    try:
        yield engine
    finally:
        engine.dispose()


def seed_workflow(session: Session, context: dict[str, Any]) -> WorkflowRun:
    session.add_all(
        [
            User(id=OWNER, email="owner@example.com", hashed_password="fixture"),
            User(id=OTHER_OWNER, email="other@example.com", hashed_password="fixture"),
        ]
    )
    session.flush()
    workflow = WorkflowRun(
        user_id=OWNER,
        goal="Validate compaction",
        request_key="context-compaction",
        request_hash="1" * 64,
        phase="review",
        status="needs_review",
    )
    session.add(workflow)
    session.flush()
    advance_revision(session, workflow, "review", context, expected_revision=0)
    return workflow


def test_compaction_keeps_evidence_and_recovers_archived_payload(
    context_engine: Engine,
) -> None:
    authority = {
        "owner_id": str(OWNER),
        "status": "needs_review",
        "next_action": "confirm_extraction",
        "extraction_version_id": "document-version-1",
        "authorized_document_ids": ["source-1"],
        "plan_ref": {"id": "plan-1", "revision": 2, "sha256": "a" * 64},
        "rule_refs": [{"id": "cleaning-rules", "version": 3}],
        "evidence_refs": [
            {
                "id": "evidence-1",
                "version": 1,
                "sha256": "b" * 64,
                "source_location": {"sheet": "Sheet1", "cell": "C2"},
                "status": "unverified",
            }
        ],
        "unresolved_items": [{"id": "question-1", "status": "open"}],
        "disagreements": [{"evidence_ids": ["evidence-1", "evidence-2"]}],
        "failed_checks": [{"id": "check-1", "status": "failed"}],
        "decision_summary_refs": [{"id": "decision-1", "revision": 4}],
        "transcript": [{"role": "user", "content": "keep active dialogue"}],
        "tool_outputs": [{"id": "current-tool", "result": "keep active output"}],
    }
    expired = {
        "expired_transcript": [{"role": "user", "content": "expired text " * 500}],
        "expired_tool_outputs": [{"id": "old-tool", "result": "old output " * 500}],
    }
    with Session(context_engine) as session:
        workflow = seed_workflow(session, authority | expired)
        job = WorkflowJob(
            user_id=OWNER,
            workflow_id=workflow.id,
            context_revision=1,
            phase="review",
            status="succeeded",
        )
        session.add(job)
        workflow_id, job_id = workflow.id, job.id
        session.commit()

        workflow = session.get(WorkflowRun, workflow_id, with_for_update=True)
        assert workflow is not None
        compacted = compact_workflow_context(session, workflow, expected_revision=1)
        assert compacted is not None
        assert compacted.revision == 2
        session.commit()

    with Session(context_engine) as session:
        workflow = session.get(WorkflowRun, workflow_id)
        assert workflow is not None
        assert (workflow.context_revision, workflow.phase, workflow.status) == (
            2,
            "review",
            "needs_review",
        )
        job = session.get(WorkflowJob, job_id)
        assert job is not None
        assert (job.context_revision, job.phase, job.status) == (
            1,
            "review",
            "succeeded",
        )
        compacted = read_revision(session, OWNER, workflow_id, 2)
        assert compacted is not None
        assert compacted.phase == "review"
        assert {key: compacted.context_json[key] for key in authority} == authority
        assert compacted.context_json["expired_transcript"] is None
        assert compacted.context_json["expired_tool_outputs"] is None
        summary = compacted.context_json["context_compaction"]
        assert summary["strategy_version"] == 1
        assert summary["archived_fields"] == [
            "expired_transcript",
            "expired_tool_outputs",
        ]
        assert set(summary["retained_sections"]) == {
            "plan_ref",
            "rule_refs",
            "evidence_refs",
            "unresolved_items",
            "disagreements",
            "failed_checks",
            "decision_summary_refs",
        }
        archived = read_revision(
            session, OWNER, workflow_id, summary["archived_context_revision"]
        )
        assert archived is not None
        assert archived.context_json == authority | expired
        assert (
            read_revision(session, OTHER_OWNER, workflow_id, archived.revision) is None
        )
        assert (
            read_revision(session, OTHER_OWNER, workflow_id, compacted.revision) is None
        )


def test_legacy_context_does_not_create_another_revision(
    context_engine: Engine,
) -> None:
    legacy_context = {"extraction_version_id": "legacy-version", "record_count": 12}
    with Session(context_engine) as session:
        workflow = seed_workflow(session, legacy_context)
        assert compact_workflow_context(session, workflow, expected_revision=1) is None
        assert workflow.context_revision == 1
        original = read_revision(session, OWNER, workflow.id, 1)
        assert original is not None
        assert original.context_json == legacy_context
        assert read_revision(session, OWNER, workflow.id, 2) is None


def test_repeated_compaction_preserves_both_history_links(
    context_engine: Engine,
) -> None:
    with Session(context_engine) as session:
        workflow = seed_workflow(session, {"expired_transcript": ["first history"]})
        first = compact_workflow_context(session, workflow, expected_revision=1)
        assert first is not None
        with pytest.raises(ValueError, match="workflow_context_conflict"):
            compact_workflow_context(session, workflow, expected_revision=1)
        assert compact_workflow_context(session, workflow, expected_revision=2) is None

        advance_revision(
            session,
            workflow,
            "review",
            {"expired_tool_outputs": ["later history"]},
            expected_revision=2,
        )
        second = compact_workflow_context(session, workflow, expected_revision=3)
        assert second is not None
        assert second.revision == 4
        assert second.context_json["expired_transcript"] is None
        assert second.context_json["expired_tool_outputs"] is None

        second_archive_number = second.context_json["context_compaction"][
            "archived_context_revision"
        ]
        second_archive = read_revision(
            session, OWNER, workflow.id, second_archive_number
        )
        assert second_archive is not None
        assert second_archive.context_json["expired_tool_outputs"] == ["later history"]
        first_archive_number = second_archive.context_json["context_compaction"][
            "archived_context_revision"
        ]
        first_archive = read_revision(session, OWNER, workflow.id, first_archive_number)
        assert first_archive is not None
        assert first_archive.context_json["expired_transcript"] == ["first history"]
