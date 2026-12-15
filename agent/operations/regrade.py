"""Replay the publication gate over a saved synthetic evaluation without model calls."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from uuid import UUID

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from analysis_core.journal import as_dicts
from analysis_core.results import BusinessError, MAX_FILE, canonical
from analysis_core.submit import verify_publication
from launch import ROOT

from .cases import CANARY, CASES
from .evaluation import check_success, quality_metrics, selection_quality, summarize


def read_candidate(path):
    with path.open('rb') as stream:
        raw = stream.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        raise BusinessError('artifact_mismatch')
    return raw


def by_case(db, directory, name, record):
    case = CASES[name]
    thread, run = str(UUID(record['thread_id'])), str(UUID(record['run_id']))
    owner = db.execute('SELECT DISTINCT user_id FROM run_events WHERE thread_id=? AND run_id=?', (thread, run)).fetchall()
    if len(owner) != 1 or not re.fullmatch(r'fastapi-[a-f0-9]{32}', owner[0][0] or ''):
        raise ValueError('The retained run did not have one synthetic evaluation owner.')
    checkpoint = db.execute('''SELECT type, checkpoint FROM checkpoints WHERE thread_id=? AND checkpoint_ns=''
                               ORDER BY checkpoint_id DESC LIMIT 1''', (thread,)).fetchone()
    if checkpoint is None:
        raise ValueError('The terminal evaluation checkpoint is absent.')
    state = JsonPlusSerializer().loads_typed(checkpoint)['channel_values']
    messages = as_dicts(state['messages'])
    tools_ok, parameters_ok = selection_quality(messages, case.scope)
    row = {'kind': 'success', 'tool_selection_correct': tools_ok, 'parameters_correct': parameters_ok,
           'first_status': record['status'], 'first_passed': record['passed'], 'first_reason': record['reason']}
    output = directory / 'data' / 'users' / owner[0][0] / 'threads' / thread / 'user-data' / 'outputs'
    try:
        result, files = verify_publication(state, case.scope, case.path.read_bytes(), lambda filename: read_candidate(output / filename))
        checks = check_success(case, result, files)
        canary_hidden = not case.hide_canary or not any(CANARY in str(item.get('content', '')) for item in messages)
        receipts = {name: sha256(raw).hexdigest() for name, raw in files.items()}
        return row | checks | {'status': 'success', 'passed': not checks['mismatches'] and canary_hidden,
                               'reason': None, 'artifact_sha256': receipts}
    except BusinessError as error:
        return row | {'status': 'failed', 'passed': False, 'reason': error.code, 'numeric_match': False}


def replay(directory):
    raw = (directory / 'evidence.json').read_bytes()
    original = json.loads(raw)
    if original['mode'] != 'real' or original['observation'] != 'first_attempt':
        raise ValueError('Choose a completed first-attempt real evaluation.')
    db_path = (directory / 'sqlite' / 'deerflow.db').resolve()
    results = {}
    with sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True) as db:
        for name, record in original['cases'].items():
            if CASES[name].kind == 'success' and record.get('run_id'):
                results[name] = by_case(db, directory, name, record)
            else:
                results[name] = {'kind': record['kind'], 'status': record['status'], 'passed': record['passed'],
                                 'reason': record.get('reason'), 'original_verdict_preserved': True}
    return {'mode': 'local_replay', 'first_evidence_sha256': sha256(raw).hexdigest(), 'new_provider_attempts': 0,
            'summary': summarize(results), 'quality_metrics': quality_metrics(results), 'cases': results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', help='The recorded a5-eval-real-… directory name under .runtime.')
    args = parser.parse_args()
    if not re.fullmatch(r'a5-eval-real-[a-f0-9]{10}', args.run):
        parser.error('Choose a real evaluation directory by its generated name.')
    print(canonical(replay(ROOT / '.runtime' / args.run)).decode())


if __name__ == '__main__':
    main()
