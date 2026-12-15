import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import Engine, event
from sqlmodel import Session, SQLModel, create_engine

from app.models import AnalysisResult, AnalysisTask, Dataset, User
from app.storage_audit import audit_storage, main

OWNER = UUID("11111111-1111-1111-1111-111111111111")
OTHER_OWNER = UUID("22222222-2222-2222-2222-222222222222")
STARTED_AT = datetime(2026, 12, 1, 8, 30, tzinfo=UTC)


@pytest.fixture(scope="session")
def db() -> None:
    """Override the repository MySQL fixture for these isolated tests."""


@pytest.fixture
def storage_tmp(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("audit")


@pytest.fixture
def audit_engine() -> Iterator[Engine]:
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def register_collations(connection: sqlite3.Connection, _record: object) -> None:
        for name in ("utf8mb4_0900_as_ci", "utf8mb4_0900_bin"):
            connection.create_collation(
                name, lambda left, right: (left > right) - (left < right)
            )

    SQLModel.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def dataset(storage_id: int) -> Dataset:
    return Dataset(
        id=UUID(int=storage_id),
        user_id=OWNER,
        file_name="test.csv",
        file_size=0,
        file_path=f"outside/ignored-{storage_id}.csv",
        file_metadata={},
    )


def task(storage_id: int, status: str) -> AnalysisTask:
    return AnalysisTask(
        id=UUID(int=storage_id),
        user_id=OWNER,
        dataset_id=UUID(int=1),
        title="Private title",
        instruction="Private instruction",
        analysis_type="overview",
        status=status,
        started_at=STARTED_AT,
    )


def write_file(root: Path, name: str, owner: UUID = OWNER) -> str:
    key = f"{owner}/{name}"
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"file contents")
    return key


def test_audit_identifies_inconsistent_files_without_mutation(
    audit_engine: Engine, storage_tmp: Path
) -> None:
    datasets, reports = storage_tmp / "datasets", storage_tmp / "reports"
    with Session(audit_engine) as session:
        session.add(
            User(id=OWNER, email="user@example.com", hashed_password="placeholder")
        )
        session.add_all([dataset(1), dataset(2), dataset(3)])
        session.add_all(
            [
                task(11, "succeeded"),
                task(12, "succeeded"),
                task(13, "running"),
                task(14, "pending"),
                task(15, "failed"),
            ]
        )
        for task_id in (11, 12):
            session.add(
                AnalysisResult(
                    task_id=UUID(int=task_id),
                    summary="Private summary",
                    result_data={"private": "result"},
                    report_path="../../ignored.md",
                )
            )
        session.commit()
        session.connection().exec_driver_sql("PRAGMA query_only = ON")
        # Auditing must not autoflush a caller's pending changes.
        session.add(dataset(4))

        write_file(datasets, f"{UUID(int=1)}.csv")
        orphan_csv = write_file(datasets, f"{UUID(int=1)}.csv", OTHER_OWNER)
        upload_csv = write_file(datasets, f".{UUID(int=9)}.upload-abcdefgh")
        stage_csv = write_file(datasets, f".{UUID(int=2)}.csv.deleting")
        write_file(datasets, "unmanaged.csv")
        write_file(reports, f"{UUID(int=11)}.md")
        stage_report = write_file(reports, f".{UUID(int=11)}.md.deleting")
        orphan_report = write_file(reports, f"{UUID(int=15)}.md")
        orphan_stage = write_file(reports, f".{UUID(int=16)}.md.deleting")
        upload_report = write_file(reports, f".{UUID(int=13)}.upload-abcdefgh")

        before = {
            path: path.read_bytes() for path in storage_tmp.rglob("*") if path.is_file()
        }
        findings = audit_storage(session, datasets, reports)

        assert findings.datasets.missing_files == [f"{OWNER}/{UUID(int=3)}.csv"]
        assert findings.datasets.orphan_files == [orphan_csv]
        assert findings.datasets.upload_temporary_files == [upload_csv]
        (dataset_stage,) = findings.datasets.deletion_staging_files
        assert (dataset_stage.path, dataset_stage.has_database_reference) == (
            stage_csv,
            True,
        )
        assert not dataset_stage.live_file_present

        assert findings.reports.missing_files == [f"{OWNER}/{UUID(int=12)}.md"]
        assert findings.reports.orphan_files == [orphan_report]
        assert findings.reports.upload_temporary_files == [upload_report]
        regular_stage, unmatched_stage = findings.reports.deletion_staging_files
        assert (regular_stage.path, regular_stage.has_database_reference) == (
            stage_report,
            True,
        )
        assert regular_stage.live_file_present
        assert (unmatched_stage.path, unmatched_stage.has_database_reference) == (
            orphan_stage,
            False,
        )
        assert not unmatched_stage.live_file_present
        (candidate,) = findings.running_tasks
        assert (candidate.owner_id, candidate.task_id, candidate.started_at) == (
            str(OWNER),
            str(UUID(int=13)),
            STARTED_AT.isoformat(),
        )
        assert {
            path: path.read_bytes() for path in storage_tmp.rglob("*") if path.is_file()
        } == before
        assert any(
            isinstance(row, Dataset) and row.id == UUID(int=4) for row in session.new
        )


def test_audit_reports_unsafe_entries_without_traversing_owner_links(
    audit_engine: Engine, storage_tmp: Path
) -> None:
    datasets, reports = storage_tmp / "datasets", storage_tmp / "reports"
    datasets.mkdir()
    outside = storage_tmp / "outside"
    outside.mkdir()
    external_csv = outside / f"{UUID(int=1)}.csv"
    external_csv.write_bytes(b"unrelated")
    owner_link = datasets / str(OWNER)
    try:
        owner_link.symlink_to(outside, target_is_directory=True)
    except OSError as error:
        if getattr(error, "winerror", None) != 1314:
            raise
        pytest.skip("This Windows runner cannot create symlinks")
    file_link = f"{OTHER_OWNER}/{UUID(int=3)}.csv"
    (datasets / str(OTHER_OWNER)).mkdir()
    (datasets / file_link).symlink_to(external_csv)

    with Session(audit_engine) as session:
        findings = audit_storage(session, datasets, reports)

    assert findings.datasets.unsafe_entries == [str(OWNER), file_link]
    assert findings.datasets.orphan_files == []
    assert external_csv.read_bytes() == b"unrelated"


def test_audit_reports_invalid_entry_types_and_missing_roots(
    audit_engine: Engine, storage_tmp: Path
) -> None:
    datasets, reports = storage_tmp / "datasets", storage_tmp / "reports"
    datasets.mkdir()
    (datasets / str(OWNER)).touch()
    unsafe_csv = f"{OTHER_OWNER}/{UUID(int=2)}.csv"
    (datasets / unsafe_csv).mkdir(parents=True)

    with Session(audit_engine) as session:
        findings = audit_storage(session, datasets, reports)

    assert findings.datasets.unsafe_entries == [str(OWNER), unsafe_csv]
    assert findings.datasets.orphan_files == []
    assert findings.reports.root_missing
    assert not reports.exists()


def test_audit_cli_reports_findings_and_safe_failures(
    audit_engine: Engine,
    storage_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app.core import db as database
    from app.core.config import settings

    datasets, reports = storage_tmp / "datasets", storage_tmp / "reports"
    monkeypatch.setattr(database, "engine", audit_engine)
    monkeypatch.setattr(settings, "DATASET_STORAGE_ROOT", datasets)
    monkeypatch.setattr(settings, "REPORT_STORAGE_ROOT", reports)
    datasets.mkdir()
    reports.mkdir()

    assert main([]) == 0
    clean_output = json.loads(capsys.readouterr().out)
    assert clean_output["datasets"]["orphan_files"] == []
    assert clean_output["reports"]["orphan_files"] == []
    assert clean_output["running_tasks"] == []

    csv = write_file(datasets, f"{UUID(int=2)}.csv")
    assert main([]) == 1
    assert json.loads(capsys.readouterr().out)["datasets"]["orphan_files"] == [csv]

    missing_schema = create_engine("sqlite://", hide_parameters=True)
    try:
        monkeypatch.setattr(database, "engine", missing_schema)
        assert main([]) == 2
    finally:
        missing_schema.dispose()
    output = capsys.readouterr()
    assert not output.out
    assert "OperationalError" in output.err
    assert "SELECT" not in output.err
