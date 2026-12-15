"""Read-only checks for DataAgent's local files and interrupted tasks."""

import argparse
import json
import re
import stat
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select

from app.models import AnalysisResult, AnalysisTask, Dataset

_UUID_PATTERN = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_OWNER_NAME = re.compile(_UUID_PATTERN)


@dataclass(frozen=True)
class DeletionStage:
    path: str
    has_database_reference: bool
    live_file_present: bool


@dataclass(frozen=True)
class FileAudit:
    root_missing: bool
    missing_files: list[str]
    orphan_files: list[str]
    upload_temporary_files: list[str]
    deletion_staging_files: list[DeletionStage]
    unsafe_entries: list[str]

    def has_findings(self) -> bool:
        return any(
            (
                self.root_missing,
                self.missing_files,
                self.orphan_files,
                self.upload_temporary_files,
                self.deletion_staging_files,
                self.unsafe_entries,
            )
        )


@dataclass(frozen=True)
class RunningTask:
    owner_id: str
    task_id: str
    started_at: str | None


@dataclass(frozen=True)
class StorageAudit:
    datasets: FileAudit
    reports: FileAudit
    running_tasks: list[RunningTask]

    def has_findings(self) -> bool:
        return (
            self.datasets.has_findings()
            or self.reports.has_findings()
            or bool(self.running_tasks)
        )


def _entry_type(path: Path) -> int:
    try:
        entry_stat = path.lstat()
    except FileNotFoundError:
        # A concurrent request can publish, move, or unlink a file during a scan.
        return 0
    if getattr(entry_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return stat.S_IFLNK
    return stat.S_IFMT(entry_stat.st_mode)


def _audit_files(root: Path, suffix: str, expected: set[str]) -> FileAudit:
    live_name = _UUID_PATTERN + re.escape(suffix)
    managed_name = re.compile(
        rf"(?P<live>{live_name})|\.(?P<staged>{live_name})\.deleting"
        rf"|\.{_UUID_PATTERN}\.upload-.+"
    )
    root = root.resolve()
    try:
        owners = list(root.iterdir())
        root_missing = False
    except FileNotFoundError:
        owners = []
        root_missing = True

    live: set[str] = set()
    staged: dict[str, str] = {}
    temporary: list[str] = []
    unsafe: list[str] = []
    for owner in owners:
        if not _OWNER_NAME.fullmatch(owner.name):
            continue
        owner_type = _entry_type(owner)
        if owner_type == 0:
            continue
        if owner_type != stat.S_IFDIR:
            unsafe.append(owner.name)
            continue

        for entry in owner.iterdir():
            matched = managed_name.fullmatch(entry.name)
            if matched is None:
                continue
            key = f"{owner.name}/{entry.name}"
            entry_type = _entry_type(entry)
            if entry_type == 0:
                continue
            if entry_type != stat.S_IFREG:
                unsafe.append(key)
            elif matched["live"]:
                live.add(key)
            elif staged_name := matched["staged"]:
                staged[f"{owner.name}/{staged_name}"] = key
            else:
                temporary.append(key)

    return FileAudit(
        root_missing=root_missing,
        # Normal reads can still use a regular deletion-stage file.
        missing_files=sorted(expected - live - staged.keys()),
        orphan_files=sorted(live - expected),
        upload_temporary_files=sorted(temporary),
        deletion_staging_files=[
            DeletionStage(
                path=staged[key],
                has_database_reference=key in expected,
                live_file_present=key in live,
            )
            for key in sorted(staged)
        ],
        unsafe_entries=sorted(unsafe),
    )


def audit_storage(
    session: Session, dataset_root: Path, report_root: Path
) -> StorageAudit:
    """Compare managed paths with database identities without opening the files."""
    with session.no_autoflush:
        datasets = session.exec(select(Dataset.user_id, Dataset.id)).all()
        reports = session.exec(
            select(AnalysisTask.user_id, AnalysisTask.id).join(
                AnalysisResult, col(AnalysisResult.task_id) == col(AnalysisTask.id)
            )
        ).all()
        running = session.exec(
            select(AnalysisTask.user_id, AnalysisTask.id, AnalysisTask.started_at)
            .where(col(AnalysisTask.status) == "running")
            .order_by(col(AnalysisTask.id))
        ).all()

    return StorageAudit(
        datasets=_audit_files(
            dataset_root, ".csv", {f"{owner}/{key}.csv" for owner, key in datasets}
        ),
        reports=_audit_files(
            report_root, ".md", {f"{owner}/{key}.md" for owner, key in reports}
        ),
        running_tasks=[
            RunningTask(str(owner), str(task), started.isoformat() if started else None)
            for owner, task, started in running
        ],
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)

    try:
        from app.core.config import settings
        from app.core.db import engine

        with Session(engine) as session:
            findings = audit_storage(
                session, settings.DATASET_STORAGE_ROOT, settings.REPORT_STORAGE_ROOT
            )
    except (OSError, SQLAlchemyError, ValueError) as error:
        # Exception messages can contain configuration values, paths, or SQL.
        sys.stderr.write(
            f"Storage audit could not complete ({type(error).__name__}).\n"
        )
        return 2

    sys.stdout.write(json.dumps(asdict(findings), indent=2) + "\n")
    return int(findings.has_findings())


if __name__ == "__main__":
    raise SystemExit(main())
