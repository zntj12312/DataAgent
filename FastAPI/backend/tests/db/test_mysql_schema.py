import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlmodel import Session, delete

from app.models import AnalysisResult, AnalysisTask, Dataset, User


def user() -> User:
    return User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="test-hash")


def test_identity_collation(db: Session) -> None:
    db.add_all(
        [
            User(username="Jose", email="jose@example.com", hashed_password="x"),
            User(username="José", email="josé@example.com", hashed_password="x"),
        ]
    )
    db.flush()
    db.add(User(username="JOSE", email="another@example.com", hashed_password="x"))
    with pytest.raises(IntegrityError) as duplicate:
        db.flush()
    assert duplicate.value.orig is not None
    assert duplicate.value.orig.args[0] == 1062
    db.rollback()


def test_mysql_schema_and_transactions(db: Session) -> None:
    engine = db.get_bind()
    assert engine.dialect.name == "mysql"
    assert {"users", "item", "datasets", "tasks", "analysis_results"} <= set(
        inspect(engine).get_table_names()
    )
    owner, other = user(), user()
    db.add_all([owner, other])
    db.flush()
    uploaded = datetime(
        2026, 5, 1, 8, 30, 0, 123456, tzinfo=timezone(timedelta(hours=8))
    )
    dataset = Dataset(
        user_id=owner.id,
        file_name="销售.csv",
        file_path=uuid.uuid4().hex,
        file_size=123,
        file_metadata={"列": ["收入"]},
        created_at=uploaded,
    )
    db.add(dataset)
    db.flush()
    task = AnalysisTask(
        user_id=owner.id,
        dataset_id=dataset.id,
        title="分析",
        instruction="统计收入",
        analysis_type="summary",
    )
    db.add(task)
    db.flush()
    result = AnalysisResult(
        task_id=task.id,
        summary="完成",
        result_data={"收入": 120},
        report_path="reports/example.md",
    )
    db.add(result)
    db.commit()
    db.refresh(dataset)
    db.refresh(result)
    assert dataset.created_at == uploaded.astimezone(UTC)
    assert dataset.file_metadata == {"列": ["收入"]}
    assert isinstance(dataset.id, uuid.UUID)
    assert task.status == "pending"
    assert result.result_data == {"收入": 120}

    invalid_rows = [
        User(
            username=owner.username, email="conflict@example.com", hashed_password="x"
        ),
        User(email=owner.email.upper(), hashed_password="x"),
        AnalysisTask(
            user_id=other.id,
            dataset_id=dataset.id,
            title="x",
            instruction="x",
            analysis_type="x",
        ),
        AnalysisTask(
            user_id=owner.id,
            dataset_id=dataset.id,
            title="x",
            instruction="x",
            analysis_type="x",
            status="unknown",
        ),
        AnalysisResult(
            task_id=task.id,
            summary="duplicate",
            result_data={},
            report_path="duplicate",
        ),
    ]
    # MySQL error numbers for duplicate key, missing parent and failed CHECK.
    for row, errno in zip(invalid_rows, (1062, 1062, 1452, 3819, 1062), strict=True):
        db.add(row)
        with pytest.raises(DBAPIError) as error:
            db.commit()
        assert error.value.orig is not None
        assert error.value.orig.args[0] == errno
        db.rollback()

    task.status = "pending "
    with pytest.raises(DBAPIError) as error:
        db.commit()
    assert error.value.orig is not None
    assert error.value.orig.args[0] == 3819
    db.rollback()

    with pytest.raises(IntegrityError):
        db.exec(delete(Dataset).where(Dataset.id == dataset.id))
    db.rollback()
    result_id = result.id
    db.delete(task)
    db.commit()
    assert db.get(AnalysisResult, result_id) is None
