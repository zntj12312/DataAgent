from app.workflow_models import ExtractionRecord, WorkflowJob, WorkflowOutbox
from sqlalchemy import ForeignKeyConstraint, UniqueConstraint
from sqlmodel import SQLModel

P1_TABLES = {
    "source_documents",
    "extractions",
    "extraction_versions",
    "extraction_sources",
    "extraction_records",
    "data_versions",
    "workflow_runs",
    "workflow_jobs",
    "workflow_outbox",
    "workflow_context_revisions",
    "workflow_artifacts",
}


def test_p1_tables_and_owned_job_links():
    assert P1_TABLES <= SQLModel.metadata.tables.keys()
    for table, parent in (
        (WorkflowJob.__table__, "workflow_runs"),
        (WorkflowOutbox.__table__, "workflow_jobs"),
    ):
        assert any(
            isinstance(constraint, ForeignKeyConstraint)
            and len(constraint.elements) > 1
            and constraint.referred_table.name == parent
            and "user_id" in constraint.column_keys
            for constraint in table.constraints
        )


def test_extraction_record_preserves_conflicting_source_statements():
    table = ExtractionRecord.__table__
    assert {
        "extraction_version_id",
        "logical_record_id",
        "field_id",
        "extraction_source_id",
        "record_order",
        "review_status",
        "conflict_group_id",
    } <= set(table.columns.keys())
    assert not any(
        isinstance(constraint, UniqueConstraint)
        and set(constraint.columns.keys())
        <= {"extraction_version_id", "logical_record_id", "field_id"}
        for constraint in table.constraints
    )
    assert any(
        index.columns.keys()
        == ["extraction_version_id", "record_order", "logical_record_id", "id"]
        for index in table.indexes
    )
