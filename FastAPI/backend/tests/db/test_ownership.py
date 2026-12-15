from uuid import uuid4

from sqlmodel import Session

from app.api.ownership import owned_datasets, owned_results, owned_tasks
from app.models import AnalysisResult, AnalysisTask, Dataset, User


def test_ownership_queries_use_the_authenticated_user(db: Session) -> None:
    users = [
        User(email=f"owner-{uuid4().hex}@example.com", hashed_password="unused"),
        User(
            email=f"other-{uuid4().hex}@example.com",
            hashed_password="unused",
            is_superuser=True,
        ),
    ]
    db.add_all(users)
    db.flush()
    datasets = [
        Dataset(
            user_id=user.id,
            file_name="probe.csv",
            file_path=uuid4().hex,
            file_size=1,
            file_metadata={},
        )
        for user in users
    ]
    db.add_all(datasets)
    db.flush()
    tasks = [
        AnalysisTask(
            user_id=row.user_id,
            dataset_id=row.id,
            title="Test",
            instruction="Test",
            analysis_type="test",
        )
        for row in datasets
    ]
    db.add_all(tasks)
    db.flush()
    results = [
        AnalysisResult(
            task_id=row.id, summary="Test", result_data={}, report_path="test.md"
        )
        for row in tasks
    ]
    db.add_all(results)
    db.flush()
    owner, other = users
    dataset, other_dataset = datasets
    task, other_task = tasks
    result, other_result = results
    assert db.exec(owned_datasets(owner)).all() == [dataset]
    assert db.exec(owned_tasks(owner)).all() == [task]
    assert db.exec(owned_results(owner)).all() == [result]
    assert (
        db.exec(owned_datasets(owner).where(Dataset.id == other_dataset.id)).first()
        is None
    )
    assert (
        db.exec(owned_tasks(owner).where(AnalysisTask.id == other_task.id)).first()
        is None
    )
    assert (
        db.exec(
            owned_results(owner).where(AnalysisResult.id == other_result.id)
        ).first()
        is None
    )
    assert db.exec(owned_datasets(other)).all() == [other_dataset]
    assert db.exec(owned_tasks(other)).all() == [other_task]
    assert db.exec(owned_results(other)).all() == [other_result]
    db.rollback()
