"""Build queries within the scope of a user resolved by the authentication dependency."""

from sqlmodel import col, select
from sqlmodel.sql.expression import SelectOfScalar

from app.models import AnalysisResult, AnalysisTask, Dataset, User


def owned_datasets(current_user: User) -> SelectOfScalar[Dataset]:
    return select(Dataset).where(Dataset.user_id == current_user.id)


def owned_tasks(current_user: User) -> SelectOfScalar[AnalysisTask]:
    return select(AnalysisTask).where(AnalysisTask.user_id == current_user.id)


def owned_results(current_user: User) -> SelectOfScalar[AnalysisResult]:
    return (
        select(AnalysisResult)
        .join(AnalysisTask, col(AnalysisResult.task_id) == col(AnalysisTask.id))
        .where(AnalysisTask.user_id == current_user.id)
    )
