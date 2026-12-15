"""Seed a legacy MySQL row, upgrade it, then read it through current schemas."""

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table
from sqlmodel import Session

from app.core.config import settings
from app.core.db import engine
from app.models import AnalysisResult, AnalysisTask
from app.schemas.tasks import ResultPublic, TaskPublic
from app.services.report_storage import read_report


def main():
    assert (engine.url.database, engine.url.username) == ('dataagent_test', 'dataagent_test')
    migration = Config('alembic.ini')
    command.upgrade(migration, '0003_identity_collation')
    schema = MetaData()
    owner, dataset, task, result = (uuid4() for _ in range(4))
    now = datetime.now(UTC).replace(tzinfo=None)
    report_path = f'{owner}/{task}.md'
    rows = {
        'users': {'id': owner.hex, 'username': 'a4-old', 'email': 'a4-old@example.com', 'is_active': True,
                  'is_superuser': False, 'password_hash': 'synthetic-unused', 'created_at': now},
        'datasets': {'id': dataset.hex, 'user_id': owner.hex, 'file_name': 'old.csv', 'file_path': f'{owner}/{dataset}.csv',
                     'file_size': 9, 'metadata': {'row_count': 1, 'column_count': 1, 'columns': [{'name': 'amount', 'dtype': 'int64'}]},
                     'created_at': now},
        'tasks': {'id': task.hex, 'user_id': owner.hex, 'dataset_id': dataset.hex, 'title': 'Legacy completed',
                  'instruction': 'Legacy instruction', 'analysis_type': 'summary', 'status': 'succeeded', 'created_at': now},
        'analysis_results': {'id': result.hex, 'task_id': task.hex, 'summary': 'Legacy result', 'report_path': report_path,
                             'result_data': {'analysis_type': 'summary', 'row_count': 1, 'column_count': 1,
                                             'numeric_column_count': 1, 'columns': [], 'anomaly_count': None,
                                             'anomaly_details_truncated': False, 'warnings': [], 'limitations': []}, 'created_at': now},
    }
    with engine.begin() as connection:
        for name, data in rows.items():
            table = Table(name, schema, autoload_with=connection)
            assert 'analysis_options' not in table.columns
            connection.execute(table.insert().values(**data))
    path = Path(settings.REPORT_STORAGE_ROOT) / report_path
    path.parent.mkdir(parents=True)
    path.write_text('# Legacy report\n', encoding='utf-8', newline='\n')
    command.upgrade(migration, 'head')
    command.check(migration)
    with Session(engine) as session:
        old_task = session.get(AnalysisTask, task)
        assert old_task.analysis_options is None and old_task.remote_execution is None
        assert TaskPublic.model_validate(old_task).model_dump().get('analysis_options') is None
        old_result = ResultPublic.model_validate(session.get(AnalysisResult, result))
        assert old_result.result_data.row_count == 1 and old_result.result_data.schema_version is None
        assert read_report(owner, task) == '# Legacy report\n'
    print('Pre-A4 task, result, and Markdown remained readable after MySQL migration.')


if __name__ == '__main__':
    main()
