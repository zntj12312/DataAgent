"""Cross-check a smoke run's downloaded files against the live test MySQL rows."""

from hashlib import sha256
import json
from pathlib import Path
import sys
from uuid import UUID

from sqlmodel import Session, select

from app.agents.contracts import ArtifactReceipt
from app.core.db import engine
from app.models import AnalysisResult, AnalysisTask
from app.services.report_storage import read_artifact


def check(state):
    assert (engine.url.database, engine.url.username) == ('dataagent_test', 'dataagent_test')
    cases = json.loads((state / 'integration.json').read_text(encoding='utf-8'))
    proofs = {}
    with Session(engine) as session:
        for kind, evidence in cases.items():
            task = session.get(AnalysisTask, UUID(evidence['task']))
            assert task is not None and task.status == 'succeeded' and task.error_message is None
            assert task.remote_execution['thread_id'] == str(task.id)
            assert task.remote_execution['run_id'] == evidence['run'] and task.remote_execution['status'] == 'validated'
            assert task.remote_execution['idempotency_key'] == 'dataagent-a4-' + task.id.hex
            result = session.exec(select(AnalysisResult).where(AnalysisResult.task_id == task.id)).one()
            assert result.result_data['artifacts'] == evidence['artifacts']
            assert result.result_data['input_sha256'] == evidence['input_sha256']
            assert result.report_path == f'{task.user_id}/{task.id}.md'
            for receipt in map(ArtifactReceipt.model_validate, evidence['artifacts']):
                downloaded = (state / 'smoke-artifacts' / kind / receipt.name).read_bytes()
                assert sha256(downloaded).hexdigest() == receipt.sha256
                assert read_artifact(task.user_id, task.id, receipt) == downloaded
            proofs[kind] = {'task_status': task.status, 'remote_status': task.remote_execution['status'],
                            'result_rows': 1, 'files_matched': len(evidence['artifacts'])}
    (state / 'smoke-db.json').write_text(json.dumps(proofs, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    check(Path(sys.argv[1]))
